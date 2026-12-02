"""Per-role step-up (R-2.5, R-24, DEV-29): the matrix declares which routes step up and the strength per role; the
Gateway decision uses only the verified token's `auth_time` and strength and answers with an RFC 9470 challenge."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml

from gateway.production import _actor  # pyright: ignore[reportPrivateUsage]
from gateway.trust import (
    StepUpChallenge,
    effective_step_up_policy,
    step_up_challenge,
    step_up_decision,
)
from lmqa_models.contracts import StepUpPolicy, route_rules, step_up_policy
from lmqa_models.envfile import ROOT
from lmqa_models.policy import load_policy
from lmqa_models.principal import Principal
from lmqa_models.settings import ConfigError

if TYPE_CHECKING:
    from fastapi import Request

pytestmark = [pytest.mark.unit, pytest.mark.stage2]

NOW = 1_800_000_000.0
POLICY = StepUpPolicy(
    300, {"super_admin": "webauthn_mfa", "admin": "webauthn_mfa", "tenant": "otp_mfa"}
)


# --- the decision -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("strength", ["passkey", "webauthn_mfa"])
@pytest.mark.parametrize("role", ["super_admin", "admin"])
def test_privileged_roles_pass_with_a_fresh_phishing_resistant_login(
    role: str, strength: str
) -> None:
    assert step_up_decision(role, strength, int(NOW) - 300, policy=POLICY, now=NOW) is None


@pytest.mark.parametrize("strength", ["otp_mfa", "password", "unknown"])
def test_privileged_roles_are_challenged_when_the_factor_is_too_weak(strength: str) -> None:
    got = step_up_decision("admin", strength, int(NOW), policy=POLICY, now=NOW)
    assert got == StepUpChallenge("webauthn_mfa", 300)


def test_tenant_needs_mfa_but_not_a_phishing_resistant_factor() -> None:
    assert step_up_decision("tenant", "otp_mfa", int(NOW), policy=POLICY, now=NOW) is None
    assert step_up_decision(
        "tenant", "password", int(NOW), policy=POLICY, now=NOW
    ) == StepUpChallenge("otp_mfa", 300)


@pytest.mark.parametrize("auth_time", [None, int(NOW) - 301, int(NOW) + 61])
def test_missing_stale_or_future_auth_time_is_challenged(auth_time: int | None) -> None:
    got = step_up_decision("super_admin", "passkey", auth_time, policy=POLICY, now=NOW)
    assert got == StepUpChallenge("webauthn_mfa", 300)


def test_policy_max_age_can_only_tighten_the_contract() -> None:
    assert step_up_decision(
        "admin", "passkey", int(NOW) - 120, policy=POLICY, now=NOW, max_age=60
    ) == (StepUpChallenge("webauthn_mfa", 60))
    assert step_up_decision(
        "admin", "passkey", int(NOW) - 301, policy=POLICY, now=NOW, max_age=900
    ) == (StepUpChallenge("webauthn_mfa", 300))


def test_an_unlisted_role_needs_the_strongest_factor() -> None:
    assert step_up_decision("authenticated", "otp_mfa", int(NOW), policy=POLICY, now=NOW) == (
        StepUpChallenge("passkey", 300)
    )


# --- POLICY_STEP_UP_STRENGTH (testing-only override) ----------------------------------------------------------


def test_unset_override_keeps_the_contract() -> None:
    assert effective_step_up_policy(POLICY, "", app_env="production") is POLICY
    assert load_policy({}).step_up_strength == ""


def test_override_lowers_the_factor_but_keeps_freshness() -> None:
    relaxed = effective_step_up_policy(
        POLICY,
        load_policy({"POLICY_STEP_UP_STRENGTH": " Password "}).step_up_strength,
        app_env="local",
    )
    assert relaxed == StepUpPolicy(300, dict.fromkeys(POLICY.strength, "password"))
    fresh, stale = int(NOW) - 10, int(NOW) - 301
    assert step_up_decision("super_admin", "password", fresh, policy=relaxed, now=NOW) is None
    assert step_up_decision(
        "super_admin", "password", stale, policy=relaxed, now=NOW
    ) == StepUpChallenge("password", 300)
    assert step_up_decision(
        "super_admin", "password", None, policy=relaxed, now=NOW
    ) == StepUpChallenge("password", 300)


def test_production_refuses_a_weaker_or_unknown_override() -> None:
    with pytest.raises(ConfigError, match="APP_ENV=production"):
        effective_step_up_policy(POLICY, "otp_mfa", app_env="production")
    with pytest.raises(ConfigError, match="must be one of"):
        effective_step_up_policy(POLICY, "pasword", app_env="local")
    # Raising every role to passkey lowers nothing, so production accepts it.
    assert effective_step_up_policy(POLICY, "passkey", app_env="production").strength == (
        dict.fromkeys(POLICY.strength, "passkey")
    )


@pytest.mark.parametrize(("override", "expected"), [("", False), ("password", True)])
def test_governance_step_up_at_honours_the_override_for_a_password_login(
    override: str, *, expected: bool
) -> None:
    claims = SimpleNamespace(auth_time=int(NOW), auth_strength="password", authenticator=None)
    request = cast("Request", SimpleNamespace(state=SimpleNamespace(claims=claims)))
    actor = _actor(Principal("u1", "auth0|u1", None, None, None), request, override)
    assert (actor.step_up_at is not None) is expected


# --- the challenge the BFF acts on ------------------------------------------------------------------------------


def test_challenge_is_rfc9470_with_required_strength_and_max_age() -> None:
    resp = step_up_challenge("webauthn_mfa", 300)
    assert resp.status_code == 401
    header = resp.headers["www-authenticate"]
    assert 'error="insufficient_user_authentication"' in header
    assert 'acr_values="urn:lmqa:acr:passkey"' in header
    assert "max_age=300" in header
    body = json.loads(bytes(resp.body))
    assert body["required_strength"] == "webauthn_mfa"
    assert body["max_age"] == 300
    assert body["error"] == "insufficient_user_authentication"
    assert (
        json.loads(bytes(step_up_challenge("otp_mfa", 60).body))["acr_values"] == "urn:lmqa:acr:mfa"
    )


# --- the matrix -------------------------------------------------------------------------------------------------


def test_matrix_policy_is_300_seconds_and_phishing_resistant_for_privileged_roles() -> None:
    policy = step_up_policy()
    assert policy.max_age == 300
    assert policy.strength["super_admin"] in {"passkey", "webauthn_mfa"}
    assert policy.strength["admin"] in {"passkey", "webauthn_mfa"}


@pytest.mark.parametrize(
    ("method", "path", "action"),
    [
        ("POST", "/v1/org/code", None),
        ("POST", "/v1/org/code/rotate", None),
        ("POST", "/v1/workspace/code", None),
        ("POST", "/v1/workspace/code/rotate", None),
        ("POST", "/v1/org/admins/{membership_id}/{action}", "approve"),
        ("POST", "/v1/org/admins/{membership_id}/{action}", "suspend"),
        ("POST", "/v1/org/admins/{membership_id}/{action}", "reactivate"),
        ("DELETE", "/v1/org/admins/{membership_id}", None),
        ("POST", "/v1/workspace/tenants/{membership_id}/{action}", "suspend"),
        ("DELETE", "/v1/workspace/tenants/{membership_id}", None),
        ("POST", "/v1/governance-requests", None),
        ("POST", "/v1/governance-requests/{request_id}/{action}", "approve"),
        ("POST", "/v1/workspace/break-glass", None),
    ],
)
def test_dev29_routes_require_step_up(method: str, path: str, action: str | None) -> None:
    assert route_rules()[(method, path)].requires_step_up(action)


def test_rejecting_a_request_and_reads_do_not_step_up() -> None:
    rules = route_rules()
    assert not rules[("POST", "/v1/org/admins/{membership_id}/{action}")].requires_step_up("reject")
    assert not rules[("POST", "/v1/workspace/tenants/{membership_id}/{action}")].requires_step_up(
        "approve"
    )
    assert not any(rule.requires_step_up() for (m, _), rule in rules.items() if m == "GET")


def test_step_up_actions_exist_in_the_state_machines() -> None:
    machines = yaml.safe_load(
        (ROOT / "contracts" / "state-machines.yaml").read_text(encoding="utf-8")
    )["machines"]
    by_path = {
        "/v1/org/admins/{membership_id}/{action}": "admin_membership",
        "/v1/workspace/tenants/{membership_id}/{action}": "tenant_membership",
        # Task 23.6: operator access requests are ops.operator_access_grants rows (`access_session`).
        "/v1/workspace/operator-access-requests/{request_id}/{action}": "access_session",
        "/v1/org/operator-access-requests/{request_id}/{action}": "access_session",
    }
    for (_, path), rule in route_rules().items():
        if rule.step_up_actions:
            assert "{action}" in path
            assert rule.step_up_actions <= set(machines[by_path[path]]["transitions"])
