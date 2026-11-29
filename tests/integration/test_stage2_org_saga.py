"""Task 5.2: organization creation through the provisioning saga (R-12 criteria 1 to 5; DEV-16, DEV-40).

Real PostgreSQL (scratch database, or LMQA_TEST_DATABASE) and the configured key provider (OpenBao locally). Auth0's
Management API is a recording fake: the real tenant is never called here.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from identity.auth0_mgmt import Auth0Error
from identity.saga import OrganizationSaga
from identity.service import IdentityService
from lmqa_db import Claims, Database
from lmqa_db.migrate import drop_database, migrate
from lmqa_models.errors import Conflict, Unavailable
from lmqa_models.principal import Principal
from lmqa_models.settings import load_settings

pytestmark = [pytest.mark.stage2, pytest.mark.integration]


class FakeAuth0:
    """Records calls; `fail` maps a method name to the error it raises."""

    def __init__(self, fail: dict[str, Auth0Error] | None = None) -> None:
        self.orgs: dict[str, str] = {}
        self.members: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.fail = fail or {}

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail:
            raise self.fail[method]

    def find_organization(self, name: str) -> str | None:
        return self.orgs.get(name)

    def create_organization(self, *, name: str, display_name: str, metadata: dict[str, str]) -> str:
        del display_name, metadata
        self._maybe_fail("create_organization")
        self.orgs[name] = f"org_{len(self.orgs) + 1}"
        return self.orgs[name]

    def delete_organization(self, org_id: str) -> None:
        self.deleted.append(org_id)
        self.orgs = {k: v for k, v in self.orgs.items() if v != org_id}

    def add_member(self, org_id: str, user_sub: str) -> None:
        self._maybe_fail("add_member")
        self.members.append((org_id, user_sub))

    def assign_role(self, org_id: str, user_sub: str, role: str) -> None:
        del org_id, user_sub, role


@pytest.fixture(scope="module")
def db() -> Iterator[Database]:
    cfg = load_settings()
    existing = os.environ.get("LMQA_TEST_DATABASE")
    name = existing or f"lmqa_scratch_saga_{os.getpid()}"
    if not existing:
        try:
            migrate(cfg, name)
        except psycopg.OperationalError as exc:  # pragma: no cover - no Postgres running
            pytest.skip(f"PostgreSQL unavailable: {exc}")
    database = Database(cfg, database=name, services=("identity",))
    database.open()
    yield database
    database.close()
    if not existing:
        drop_database(cfg, name)


def service(db: Database, auth0: FakeAuth0 | None, **saga: Any) -> IdentityService:
    svc = IdentityService(load_settings(), db, auth0=auth0)  # type: ignore[arg-type]
    if saga:
        svc._saga = OrganizationSaga(svc._saga_conn, svc.keys.ring.provider, auth0, **saga)  # type: ignore[arg-type]
    return svc


def person(svc: IdentityService) -> Principal:
    tag = uuid4().hex[:8]
    return svc.resolve(f"test|sa-{tag}", f"sa-{tag}@x.test", "SA")


def org_row(db: Database, org_id: str) -> dict[str, Any]:
    with db.as_service("identity", Claims(actor="test")) as c:
        org = c.execute(
            "select status, kind, region, auth0_org_id from organizations where id = %s", [org_id]
        ).fetchone()
        keys = c.execute("select state from org_keys where org_id = %s", [org_id]).fetchall()
        members = c.execute(
            "select role, status from memberships where org_id = %s", [org_id]
        ).fetchall()
    assert org is not None
    return {**org, "keys": [k["state"] for k in keys], "members": [dict(m) for m in members]}


def test_saga_activates_the_organization_and_a_replay_creates_nothing(db: Database) -> None:
    auth0 = FakeAuth0()
    svc = service(db, auth0)
    p = person(svc)
    key = f"k-{uuid4()}"
    first = svc.create_organization(p, "Hale & Partners", "medical", "eu-west-1", key)
    assert first["status"] == "active"
    assert first["provisioning"] == "completed"
    row = org_row(db, first["organization_id"])
    assert (row["status"], row["kind"], row["region"]) == ("active", "medical", "eu-west-1")
    assert row["auth0_org_id"] == "org_1"
    assert row["keys"] == ["enabled"]
    assert row["members"] == [{"role": "super_admin", "status": "active"}]
    assert auth0.members == [("org_1", p.sub)]

    again = svc.create_organization(
        svc.resolve(p.sub, None, None), "Other", "legal", "us-east-1", key
    )
    assert again == first
    assert len(auth0.orgs) == 1
    with pytest.raises(Conflict):
        svc.create_organization(
            svc.resolve(p.sub, None, None), "Other", "legal", "us-east-1", f"k-{uuid4()}"
        )


def test_permanent_failure_compensates_and_leaves_the_org_pending(db: Database) -> None:
    auth0 = FakeAuth0(fail={"add_member": Auth0Error("user not found", 404)})
    svc = service(db, auth0)
    p = person(svc)
    with pytest.raises(Unavailable):
        svc.create_organization(p, "Broken Org", "legal", "us-east-1", f"k-{uuid4()}")
    with db.as_service("identity", Claims(actor="test")) as c:
        saga = c.execute(
            "select org_id, state, attempts, auth0_org_id from provisioning_sagas where user_id = %s",
            [p.user_id],
        ).fetchone()
    assert saga is not None
    assert (saga["state"], saga["attempts"], saga["auth0_org_id"]) == ("compensated", 1, None)
    row = org_row(db, str(saga["org_id"]))
    assert row["status"] == "pending"
    assert row["auth0_org_id"] is None
    assert row["keys"] == ["pending_deletion"]
    assert row["members"] == []
    assert auth0.deleted == ["org_1"]
    assert auth0.orgs == {}


def test_retryable_failure_waits_then_compensates_on_the_last_attempt(db: Database) -> None:
    auth0 = FakeAuth0(fail={"create_organization": Auth0Error("unavailable", 503)})
    svc = service(db, auth0, max_attempts=2, backoff_base=0.0)
    p = person(svc)
    first = svc.create_organization(p, "Flaky Org", "both", "us-west-2", f"k-{uuid4()}")
    assert (first["status"], first["provisioning"]) == ("pending", "running")
    assert org_row(db, first["organization_id"])["keys"] == ["enabled"]

    assert first["saga_id"] in svc.saga.due()
    result = svc.saga.resume(first["saga_id"])
    assert (result.state, result.attempts) == ("compensated", 2)
    row = org_row(db, first["organization_id"])
    assert (row["status"], row["keys"], row["members"]) == ("pending", ["pending_deletion"], [])
    assert first["saga_id"] not in svc.saga.due()
