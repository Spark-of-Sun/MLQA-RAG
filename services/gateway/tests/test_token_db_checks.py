"""Gateway token checks against the database (R-20.7, R-22.4, DEV-30, Q-10): `org_id` must match the membership's
Auth0 Organization, and a role claim that differs from the database role is denied and writes an alert row."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from gateway.token_checks import ROLE_MISMATCH_RULE, check_token_against_db
from lmqa_auth.verifier import Unauthorized
from lmqa_models.principal import Membership, Principal

pytestmark = [pytest.mark.unit, pytest.mark.stage2]


@dataclass
class _Result:
    row: dict[str, Any] | None

    def fetchone(self) -> dict[str, Any] | None:
        return self.row


@dataclass
class _Db:
    """An in-memory stand-in for the identity pool: one `organizations` lookup and `alerts` inserts."""

    auth0_orgs: dict[str, str | None]
    alerts: list[list[Any]] = field(default_factory=list)
    services: list[str] = field(default_factory=list)

    @contextmanager
    def as_service(self, name: str, claims: Any) -> Any:
        del claims
        self.services.append(name)
        yield self

    def execute(self, sql: str, params: list[Any]) -> _Result:
        if sql.startswith("select auth0_org_id from organizations"):
            return _Result({"auth0_org_id": self.auth0_orgs.get(params[0])})
        assert sql.startswith("insert into alerts")
        self.alerts.append(params)
        return _Result(None)


@dataclass(frozen=True)
class _Claims:
    org_id: str | None = None
    role_claim: str | None = None


def _principal(role: str | None = "admin", org: str = "o-1") -> Principal:
    m = (
        Membership("m-1", role, "active", org, "Org", "legal", "active", "w-1", "WS", "active")
        if role
        else None
    )
    return Principal("u-1", "auth0|u1", None, None, m)


def test_tokens_without_org_or_role_claims_pass_and_touch_no_table() -> None:
    db = _Db({})
    check_token_against_db(db, _Claims(), _principal())
    check_token_against_db(db, _Claims(), _principal(role=None))
    assert db.services == []


def test_org_id_matching_the_membership_organization_passes() -> None:
    check_token_against_db(_Db({"o-1": "org_A"}), _Claims(org_id="org_A"), _principal())


@pytest.mark.parametrize("auth0_org", ["org_B", None])
def test_org_id_differing_from_the_membership_organization_is_denied(
    auth0_org: str | None,
) -> None:
    with pytest.raises(Unauthorized):
        check_token_against_db(_Db({"o-1": auth0_org}), _Claims(org_id="org_A"), _principal())


def test_org_id_without_a_membership_is_denied() -> None:
    with pytest.raises(Unauthorized):
        check_token_against_db(_Db({}), _Claims(org_id="org_A"), _principal(role=None))


def test_matching_role_claim_passes_without_an_alert() -> None:
    db = _Db({})
    check_token_against_db(db, _Claims(role_claim="admin"), _principal("admin"))
    assert db.alerts == []


def test_role_claim_mismatch_is_denied_and_alerted() -> None:
    db = _Db({})
    with pytest.raises(Unauthorized):
        check_token_against_db(db, _Claims(role_claim="super_admin"), _principal("tenant"))
    assert db.services == ["identity"]
    [(org, workspace, rule, dedup)] = db.alerts
    assert (org, workspace, rule) == ("o-1", "w-1", ROLE_MISMATCH_RULE)
    assert dedup == f"{ROLE_MISMATCH_RULE}:u-1:super_admin:tenant"


def test_role_claim_without_a_membership_is_denied_and_alerted() -> None:
    db = _Db({})
    with pytest.raises(Unauthorized):
        check_token_against_db(db, _Claims(role_claim="admin"), _principal(role=None))
    assert db.alerts[0][:3] == [None, None, ROLE_MISMATCH_RULE]
