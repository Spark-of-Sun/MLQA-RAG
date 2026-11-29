"""Task 5.10: onboarding flows on the 6.2 membership machine (R-9, R-11, R-13, R-14; DEV-17).

Real PostgreSQL (scratch database, or LMQA_TEST_DATABASE), the configured key provider and Valkey (code limits).
Auth0 is a fake that records calls; the organization is created through the saga so a Super Admin and an active
organization with an Auth0 Organization ID exist.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from identity.code_limits import CodeAttemptLimiter
from identity.service import IdentityService
from lmqa_db import Claims, Database
from lmqa_db.migrate import drop_database, migrate
from lmqa_models.errors import BadRequest, Conflict, Forbidden, NotFound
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
    name = existing or f"lmqa_scratch_onboarding_{os.getpid()}"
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


def service(db: Database) -> tuple[IdentityService, FakeAuth0]:
    fake = FakeAuth0()
    svc = IdentityService(
        load_settings(),
        db,
        auth0=fake,  # type: ignore[arg-type]
        limiter=CodeAttemptLimiter(prefix=f"code:t{uuid4().hex[:8]}:"),
    )
    return svc, fake


def person(svc: IdentityService, tag: str, domain: str = "x.test") -> Principal:
    t = f"{tag}-{uuid4().hex[:8]}"
    return svc.resolve(f"test|{t}", f"{t}@{domain}", tag)


def again(svc: IdentityService, p: Principal) -> Principal:
    return svc.resolve(p.sub, None, None)


def org_with_admin(
    svc: IdentityService, *, owner_linked: bool = False
) -> tuple[Principal, Principal]:
    sa = person(svc, "sa")
    svc.create_organization(sa, "Onboarding Org", "legal", "us-east-1", f"k-{uuid4()}")
    sa = again(svc, sa)
    code = svc.generate_code(sa, "org")["code"]
    admin = person(svc, "admin")
    svc.join_admin(admin, "10.9.0.1", code, "Desk")
    admin = again(svc, admin)
    assert admin.membership is not None
    svc.decide_admin(sa, admin.membership.id, "approve", owner_linked=owner_linked)
    return sa, again(svc, admin)


def membership(db: Database, user_id: str) -> dict[str, Any]:
    with db.as_service("identity", Claims(actor="test")) as c:
        row = c.execute(
            "select m.status, m.state_reason, m.owner_linked, w.status as workspace_status"
            " from memberships m left join workspaces w on w.id = m.workspace_id"
            " where m.user_id = %s order by m.created_at desc limit 1",
            [user_id],
        ).fetchone()
    assert row is not None
    return dict(row)


def set_join_policy(db: Database, workspace_id: str, policy: str, domains: list[str]) -> None:
    with db.as_service("identity", Claims(actor="test")) as c:
        c.execute(
            "update workspaces set join_policy = %s, allowed_domains = %s where id = %s",
            [policy, domains, workspace_id],
        )


def test_admin_approval_provisions_and_mirrors_to_auth0(db: Database) -> None:
    svc, fake = service(db)
    _, admin = org_with_admin(svc)
    assert admin.membership is not None and admin.membership.active
    row = membership(db, admin.user_id)
    assert (row["status"], row["state_reason"], row["workspace_status"]) == (
        "active",
        "approved",
        "active",
    )
    kinds = [c[0] for c in fake.calls if admin.sub in c]
    assert kinds == ["add_member", "assign_role", "set_app_metadata"]
    assert ("assign_role", fake.calls[1][1], admin.sub, "admin") in fake.calls


def test_remove_an_active_admin_freezes_the_workspace_and_frees_the_person(db: Database) -> None:
    svc, fake = service(db)
    sa, admin = org_with_admin(svc)
    assert admin.membership is not None
    out = svc.decide_admin(sa, admin.membership.id, "remove")
    assert out == {"id": admin.membership.id, "status": "removed", "workspace_status": "frozen"}
    row = membership(db, admin.user_id)
    assert (row["status"], row["state_reason"], row["workspace_status"]) == (
        "removed",
        "removed",
        "frozen",
    )
    assert ("remove_member", fake.calls[0][1], admin.sub) in fake.calls
    assert ("revoke_user_sessions", admin.sub) in fake.calls
    # A removed person has no live membership and may onboard again (R-1 criterion 8).
    assert again(svc, admin).membership is None


def test_remove_covers_a_suspended_tenant_and_its_variant_is_not_public(db: Database) -> None:
    svc, _ = service(db)
    _, admin = org_with_admin(svc)
    code = svc.generate_code(admin, "admin")["code"]
    tenant = person(svc, "tenant")
    assert svc.join_tenant(tenant, "10.9.0.2", code)["status"] == "pending"
    tenant = again(svc, tenant)
    assert tenant.membership is not None
    mid = tenant.membership.id
    svc.decide_member(admin, mid, "approve")
    svc.decide_member(admin, mid, "suspend")
    assert membership(db, tenant.user_id)["state_reason"] == "suspended_by_admin"
    with pytest.raises(NotFound):
        svc.decide_member(admin, mid, "remove_suspended")
    assert svc.decide_member(admin, mid, "remove")["status"] == "removed"
    with pytest.raises(Conflict):
        svc.decide_member(admin, mid, "remove")


def test_join_policy_auto_and_domain_allowlist(db: Database) -> None:
    svc, fake = service(db)
    _, admin = org_with_admin(svc)
    assert admin.membership is not None and admin.membership.workspace_id is not None
    ws = admin.membership.workspace_id
    code = svc.generate_code(admin, "admin")["code"]

    set_join_policy(db, ws, "domain_allowlist", ["Firm.Example"])
    outsider = person(svc, "outsider", "elsewhere.test")
    assert svc.join_tenant(outsider, "10.9.0.3", code)["status"] == "pending"
    insider = person(svc, "insider", "firm.example")
    assert svc.join_tenant(insider, "10.9.0.4", code)["status"] == "active"
    assert again(svc, insider).membership.active  # type: ignore[union-attr]
    assert ("assign_role", fake.calls[1][1], insider.sub, "tenant") in fake.calls

    set_join_policy(db, ws, "auto", [])
    anyone = person(svc, "anyone")
    assert svc.join_tenant(anyone, "10.9.0.5", code)["status"] == "active"
    assert membership(db, anyone.user_id)["state_reason"] == "approved"


def test_owner_linked_admin_is_disclosed_to_tenants(db: Database) -> None:
    svc, _ = service(db)
    _, admin = org_with_admin(svc, owner_linked=True)
    assert membership(db, admin.user_id)["owner_linked"] is True
    code = svc.generate_code(admin, "admin")["code"]
    tenant = person(svc, "tenant")
    svc.join_tenant(tenant, "10.9.0.6", code)
    tenant = again(svc, tenant)
    assert tenant.membership is not None
    svc.decide_member(admin, tenant.membership.id, "approve")
    me = svc.me(again(svc, tenant))
    assert me["membership"]["workspace"]["owner_linked_admin"] is True


def test_owner_linked_approval_needs_the_co_owner_when_one_exists(db: Database) -> None:
    svc, _ = service(db)
    sa, _ = org_with_admin(svc)
    assert sa.membership is not None
    co = person(svc, "co")
    with db.as_service("identity", Claims(actor="test")) as c:
        c.execute(
            "insert into memberships (user_id, org_id, role, status, co_owner)"
            " values (%s, %s, 'super_admin', 'active', true)",
            [co.user_id, sa.membership.org_id],
        )
    co = again(svc, co)
    code = svc.generate_code(sa, "org")["code"]
    second = person(svc, "second")
    svc.join_admin(second, "10.9.0.7", code, "Owner Desk")
    second = again(svc, second)
    assert second.membership is not None
    with pytest.raises(Forbidden):
        svc.decide_admin(sa, second.membership.id, "approve", owner_linked=True)
    with pytest.raises(BadRequest):
        svc.decide_admin(co, second.membership.id, "reject", owner_linked=True)
    svc.decide_admin(co, second.membership.id, "approve", owner_linked=True)
    assert membership(db, second.user_id)["owner_linked"] is True
