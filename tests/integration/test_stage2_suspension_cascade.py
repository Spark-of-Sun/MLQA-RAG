"""Task 5.11: admin suspension, reactivation and removal cascade to the workspace's tenants (R-17.1 to R-17.3;
DEV-47).

Real PostgreSQL (scratch database, or LMQA_TEST_DATABASE), the configured key provider and Valkey (code limits).
Auth0 is a fake that records calls. The database triggers enforce the `membership.cascade_*` pairs (actor `system`).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from identity.code_limits import CodeAttemptLimiter
from identity.service import CodeInvalid, IdentityService
from lmqa_db import Claims, Database
from lmqa_db.migrate import drop_database, migrate
from lmqa_models.principal import Principal
from lmqa_models.settings import load_settings

pytestmark = [pytest.mark.stage2, pytest.mark.integration]


class FakeAuth0:
    def __init__(self) -> None:
        self.orgs: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []

    def find_organization(self, name: str) -> str | None:
        return self.orgs.get(name)

    def create_organization(self, *, name: str, display_name: str, metadata: dict[str, str]) -> str:
        del display_name, metadata
        self.orgs[name] = f"org_{uuid4().hex[:8]}"
        return self.orgs[name]

    def delete_organization(self, org_id: str) -> None:
        del org_id

    def add_member(self, org_id: str, user_sub: str) -> None:
        self.calls.append(("add_member", org_id, user_sub))

    def assign_role(self, org_id: str, user_sub: str, role: str) -> None:
        self.calls.append(("assign_role", org_id, user_sub, role))

    def set_app_metadata(self, user_sub: str, metadata: dict[str, Any]) -> None:
        self.calls.append(("set_app_metadata", user_sub, *sorted(metadata)))

    def remove_member(self, org_id: str, user_sub: str) -> None:
        self.calls.append(("remove_member", org_id, user_sub))

    def revoke_user_sessions(self, user_sub: str) -> None:
        self.calls.append(("revoke_user_sessions", user_sub))


@pytest.fixture(scope="module")
def db() -> Iterator[Database]:
    cfg = load_settings()
    if not cfg.code_pepper:
        pytest.skip("CODE_PEPPER_V1 is not set")
    existing = os.environ.get("LMQA_TEST_DATABASE")
    name = existing or f"lmqa_scratch_cascade_{os.getpid()}"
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


def person(svc: IdentityService, tag: str) -> Principal:
    t = f"{tag}-{uuid4().hex[:8]}"
    return svc.resolve(f"test|{t}", f"{t}@x.test", tag)


def again(svc: IdentityService, p: Principal) -> Principal:
    return svc.resolve(p.sub, None, None)


def row(db: Database, user_id: str) -> dict[str, Any]:
    with db.as_service("identity", Claims(actor="test")) as c:
        r = c.execute(
            "select m.status, m.state_reason, m.principal_version, w.status as workspace_status, w.frozen_at"
            " from memberships m left join workspaces w on w.id = m.workspace_id"
            " where m.user_id = %s order by m.created_at desc limit 1",
            [user_id],
        ).fetchone()
    assert r is not None
    return dict(r)


def code_states(db: Database, workspace_id: str) -> list[str]:
    with db.as_service("identity", Claims(actor="test")) as c:
        rows = c.execute(
            "select state from join_codes where workspace_id = %s order by created_at",
            [workspace_id],
        ).fetchall()
    return [str(r["state"]) for r in rows]


class World:
    """An organization with one approved admin and tenants in each relevant state."""

    def __init__(self, db: Database) -> None:
        self.auth0 = FakeAuth0()
        self.svc = IdentityService(
            load_settings(),
            db,
            auth0=self.auth0,  # type: ignore[arg-type]
            limiter=CodeAttemptLimiter(prefix=f"code:c{uuid4().hex[:8]}:"),
        )
        svc = self.svc
        sa = person(svc, "sa")
        svc.create_organization(sa, "Cascade Org", "legal", "us-east-1", f"k-{uuid4()}")
        self.sa = again(svc, sa)
        admin = person(svc, "admin")
        svc.join_admin(admin, "10.8.0.1", svc.generate_code(self.sa, "org")["code"], "Desk")
        admin = again(svc, admin)
        assert admin.membership is not None
        self.admin_mid = admin.membership.id
        svc.decide_admin(self.sa, self.admin_mid, "approve")
        self.admin = again(svc, admin)
        assert self.admin.membership is not None and self.admin.membership.workspace_id
        self.ws = self.admin.membership.workspace_id
        self.code = svc.generate_code(self.admin, "admin")["code"]
        self.active = [self._tenant(f"t{i}", "10.8.0.2") for i in range(2)]
        self.by_admin = self._tenant("by-admin", "10.8.0.3")
        svc.decide_member(self.admin, self._mid(self.by_admin), "suspend")
        self.pending = person(svc, "pending")
        svc.join_tenant(self.pending, "10.8.0.4", self.code)

    def _mid(self, p: Principal) -> str:
        m = again(self.svc, p).membership
        assert m is not None
        return m.id

    def _tenant(self, tag: str, ip: str) -> Principal:
        t = person(self.svc, tag)
        self.svc.join_tenant(t, ip, self.code)
        self.svc.decide_member(self.admin, self._mid(t), "approve")
        return again(self.svc, t)


def test_suspending_the_admin_cascades_to_active_tenants_only(db: Database) -> None:
    w = World(db)
    before = {t.user_id: row(db, t.user_id)["principal_version"] for t in w.active}
    out = w.svc.decide_admin(w.sa, w.admin_mid, "suspend")
    assert out["workspace_status"] == "frozen"
    for t in w.active:
        r = row(db, t.user_id)
        assert (r["status"], r["state_reason"]) == ("suspended", "workspace_frozen")
        # the trigger bumped the version and NOTIFYed the revocation (8.6 step 1)
        assert r["principal_version"] > before[t.user_id]
        assert not again(w.svc, t).membership.active  # type: ignore[union-attr]
        assert ("remove_member", w.auth0.calls[0][1], t.sub) in w.auth0.calls
        assert ("revoke_user_sessions", t.sub) in w.auth0.calls
    assert row(db, w.by_admin.user_id)["state_reason"] == "suspended_by_admin"
    assert row(db, w.pending.user_id)["status"] == "pending_approval"
    assert row(db, w.admin.user_id)["frozen_at"] is None  # suspension starts no decision window
    assert code_states(db, w.ws) == ["disabled"]
    with pytest.raises(CodeInvalid):
        w.svc.join_tenant(person(w.svc, "late"), "10.8.0.5", w.code)


def test_reactivating_the_admin_restores_only_cascaded_tenants_and_keeps_the_code_disabled(
    db: Database,
) -> None:
    w = World(db)
    w.svc.decide_admin(w.sa, w.admin_mid, "suspend")
    out = w.svc.decide_admin(w.sa, w.admin_mid, "reactivate")
    assert (out["status"], out["workspace_status"]) == ("active", "active")
    for t in w.active:
        r = row(db, t.user_id)
        assert (r["status"], r["state_reason"]) == ("active", "reactivated")
        assert again(w.svc, t).membership.active  # type: ignore[union-attr]
        # once on approval, once on restore
        assert [c for c in w.auth0.calls if c[0] == "assign_role" and t.sub in c][1][3] == "tenant"
    assert row(db, w.by_admin.user_id)["status"] == "suspended"  # suspended by the admin: kept
    assert code_states(db, w.ws) == ["disabled"]
    with pytest.raises(CodeInvalid):
        w.svc.join_tenant(person(w.svc, "late"), "10.8.0.6", w.code)
    # rotation ends the disabled code
    new = w.svc.generate_code(again(w.svc, w.admin), "admin")["code"]
    assert code_states(db, w.ws) == ["disabled", "active"]
    assert w.svc.join_tenant(person(w.svc, "fresh"), "10.8.0.7", new)["status"] == "pending"


def test_removing_the_admin_cascades_and_starts_the_decision_window(db: Database) -> None:
    w = World(db)
    out = w.svc.decide_admin(w.sa, w.admin_mid, "remove")
    assert (out["status"], out["workspace_status"]) == ("removed", "frozen")
    for t in w.active:
        assert row(db, t.user_id)["state_reason"] == "workspace_frozen"
    assert row(db, w.active[0].user_id)["frozen_at"] is not None  # R-17.3: 30-day window starts


def test_removing_a_suspended_admin_starts_the_window_without_touching_tenants_again(
    db: Database,
) -> None:
    w = World(db)
    w.svc.decide_admin(w.sa, w.admin_mid, "suspend")
    assert row(db, w.active[0].user_id)["frozen_at"] is None
    w.svc.decide_admin(w.sa, w.admin_mid, "remove")
    r = row(db, w.active[0].user_id)
    assert (r["status"], r["state_reason"], r["workspace_status"]) == (
        "suspended",
        "workspace_frozen",
        "frozen",
    )
    assert r["frozen_at"] is not None
