"""Task 5.3: join code storage, verification, rotation, failure reasons and use counting (R-16 criteria 2, 5, 6, 8, 12).

Real PostgreSQL (scratch database, or LMQA_TEST_DATABASE) and the configured key provider (OpenBao locally). Auth0 is a
minimal fake: the organization is created through the saga only so that a Super Admin and an active org exist.
"""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import valkey

from identity.code_limits import CodeAttemptLimiter
from identity.service import CodeInvalid, IdentityService
from lmqa_db import Claims, Database
from lmqa_db.migrate import drop_database, migrate
from lmqa_models.errors import Conflict
from lmqa_models.principal import Principal
from lmqa_models.settings import Settings, load_settings
from lmqa_security import codes

pytestmark = [pytest.mark.stage2, pytest.mark.integration]


class FakeAuth0:
    def __init__(self) -> None:
        self.orgs: dict[str, str] = {}

    def find_organization(self, name: str) -> str | None:
        return self.orgs.get(name)

    def create_organization(self, *, name: str, display_name: str, metadata: dict[str, str]) -> str:
        del display_name, metadata
        self.orgs[name] = f"org_{uuid4().hex[:8]}"
        return self.orgs[name]

    def delete_organization(self, org_id: str) -> None:
        del org_id

    def add_member(self, org_id: str, user_sub: str) -> None:
        del org_id, user_sub

    def assign_role(self, org_id: str, user_sub: str, role: str) -> None:
        del org_id, user_sub, role


@pytest.fixture(scope="module")
def db() -> Iterator[Database]:
    cfg = load_settings()
    if not cfg.code_pepper:
        pytest.skip("CODE_PEPPER_V1 is not set")
    existing = os.environ.get("LMQA_TEST_DATABASE")
    name = existing or f"lmqa_scratch_codes_{os.getpid()}"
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


def limiter() -> CodeAttemptLimiter:
    """The identity ACL user's limiter under a per-run prefix, so repeated runs do not share counters."""
    return CodeAttemptLimiter(prefix=f"code:t{uuid4().hex[:8]}:")


def service(
    db: Database, settings: Settings | None = None, lim: CodeAttemptLimiter | None = None
) -> IdentityService:
    return IdentityService(
        settings or load_settings(),
        db,
        auth0=FakeAuth0(),  # type: ignore[arg-type]
        limiter=lim or limiter(),
    )


def person(svc: IdentityService, tag: str) -> Principal:
    t = f"{tag}-{uuid4().hex[:8]}"
    return svc.resolve(f"test|{t}", f"{t}@x.test", tag)


def super_admin(svc: IdentityService) -> Principal:
    p = person(svc, "sa")
    svc.create_organization(p, "Codes Org", "legal", "us-east-1", f"k-{uuid4()}")
    return svc.resolve(p.sub, None, None)


def code_row(db: Database, lookup_id: str) -> dict[str, Any]:
    with db.as_service("identity", Claims(actor="test")) as c:
        row = c.execute(
            "select state, uses, revoked_at, pepper_id from join_codes where lookup_id = %s",
            [lookup_id],
        ).fetchone()
    assert row is not None
    return dict(row)


def reasons(db: Database, user_id: str) -> list[str]:
    with db.as_service("identity", Claims(actor="test")) as c:
        rows = c.execute(
            "select true_reason from join_attempts where user_id = %s order by id", [user_id]
        ).fetchall()
    return [r["true_reason"] for r in rows]


def test_a_use_is_counted_once_per_created_membership(db: Database) -> None:
    svc = service(db)
    sa = super_admin(svc)
    new = svc.generate_code(sa, "org")
    assert new["uses"] == 0
    joiner = person(svc, "admin")
    assert svc.join_admin(joiner, "10.0.0.1", new["code"], "Desk A")["status"] == "pending"
    assert code_row(db, new["lookup_id"])["uses"] == 1

    again = svc.resolve(joiner.sub, None, None)  # already has a membership: refused, no use counted
    with pytest.raises(Conflict):
        svc.join_admin(again, "10.0.0.1", new["code"], "Desk B")
    assert code_row(db, new["lookup_id"])["uses"] == 1
    assert reasons(db, joiner.user_id) == ["ok"]


def test_failures_share_one_message_and_record_the_true_reason(db: Database) -> None:
    svc = service(db)
    sa = super_admin(svc)
    new = svc.generate_code(sa, "org")
    plain = new["code"].replace("-", "")
    body = plain[:8] + codes.generate("org").code[8:63]  # same lookup ID, other secret
    wrong = body + codes._luhn_check_char(body)  # pyright: ignore[reportPrivateUsage]
    stranger = codes.generate("org").code
    p = person(svc, "guess")
    messages = set()
    for raw in ("not a code", wrong, stranger):
        with pytest.raises(CodeInvalid) as exc:
            svc.join_admin(p, "10.0.0.2", raw, "Desk")
        messages.add(str(exc.value))
    assert messages == {"Code invalid or expired."}
    assert reasons(db, p.user_id) == ["format", "mismatch", "unknown_lookup_id"]
    assert code_row(db, new["lookup_id"])["uses"] == 0


def test_rotation_retires_the_old_code_and_leaves_its_requests_pending(db: Database) -> None:
    svc = service(db)
    sa = super_admin(svc)
    old = svc.generate_code(sa, "org")
    requester = person(svc, "early")
    svc.join_admin(requester, "10.0.0.3", old["code"], "Desk Early")

    new = svc.generate_code(sa, "org")
    retired = code_row(db, old["lookup_id"])
    assert retired["state"] == "rotated"
    assert retired["revoked_at"] is not None
    assert svc.code_info(sa, "org")["lookup_id"] == new["lookup_id"]  # type: ignore[index]

    late = person(svc, "late")
    with pytest.raises(CodeInvalid):
        svc.join_admin(late, "10.0.0.4", old["code"], "Desk Late")
    assert reasons(db, late.user_id) == ["rotated"]
    with db.as_service("identity", Claims(actor="test")) as c:
        status = c.execute(
            "select status from memberships where user_id = %s", [requester.user_id]
        ).fetchone()
    assert status is not None
    assert status["status"] == "pending_approval"
    assert svc.join_admin(late, "10.0.0.4", new["code"], "Desk Late")["status"] == "pending"


def test_codes_hashed_under_an_older_pepper_still_verify(db: Database) -> None:
    v1 = load_settings()
    svc = service(db, v1)
    sa = super_admin(svc)
    old = svc.generate_code(sa, "org")
    assert code_row(db, old["lookup_id"])["pepper_id"] == v1.code_pepper_id

    v2 = dataclasses.replace(
        v1, code_pepper_id="v99", code_peppers=(*v1.code_peppers, ("v99", "ab" * 32))
    )
    svc2 = service(db, v2)
    assert (
        svc2.join_admin(person(svc2, "v1user"), "10.0.0.5", old["code"], "Desk V1")["status"]
        == "pending"
    )
    sa2 = svc2.resolve(sa.sub, None, None)
    new = svc2.generate_code(sa2, "org")
    assert code_row(db, new["lookup_id"])["pepper_id"] == "v99"
    assert (
        svc2.join_admin(person(svc2, "v2user"), "10.0.0.6", new["code"], "Desk V2")["status"]
        == "pending"
    )


def _wrong(code: str) -> str:
    plain = code.replace("-", "")
    body = plain[:8] + codes.generate("org").code[8:63]  # same lookup ID, other secret
    return body + codes._luhn_check_char(body)  # pyright: ignore[reportPrivateUsage]


def test_user_limit_refuses_even_a_valid_code_with_the_same_message(db: Database) -> None:
    svc = service(db)
    sa = super_admin(svc)
    new = svc.generate_code(sa, "org")
    p = person(svc, "limited")
    for i in range(5):
        with pytest.raises(CodeInvalid):
            svc.join_admin(p, f"10.1.0.{i}", _wrong(new["code"]), "Desk")
    with pytest.raises(CodeInvalid) as exc:
        svc.join_admin(p, "10.1.0.99", new["code"], "Desk")
    assert str(exc.value) == "Code invalid or expired."
    assert reasons(db, p.user_id) == ["mismatch"] * 5 + ["limit_user"]
    assert code_row(db, new["lookup_id"])["uses"] == 0


def test_breaker_refuses_the_lookup_id_for_everyone(db: Database) -> None:
    svc = service(db)
    sa = super_admin(svc)
    new = svc.generate_code(sa, "org")
    # One failure each from 10 users and addresses: no user or IP limit is reached.
    for i in range(10):
        with pytest.raises(CodeInvalid):
            svc.join_admin(person(svc, f"g{i}"), f"10.2.0.{i}", _wrong(new["code"]), "Desk")
    honest = person(svc, "honest")
    with pytest.raises(CodeInvalid):
        svc.join_admin(honest, "10.2.1.1", new["code"], "Desk")
    assert reasons(db, honest.user_id) == ["limit_breaker"]


def test_unreachable_valkey_refuses_attempts(db: Database) -> None:
    def closed_port() -> valkey.Valkey:
        return valkey.Valkey(host="127.0.0.1", port=1, socket_connect_timeout=0.5)

    good = service(db)
    sa = super_admin(good)
    new = good.generate_code(sa, "org")
    down = service(db, lim=CodeAttemptLimiter(closed_port))
    p = person(down, "outage")
    with pytest.raises(CodeInvalid):
        down.join_admin(p, "10.3.0.1", new["code"], "Desk")
    assert reasons(db, p.user_id) == ["limit_unavailable"]
