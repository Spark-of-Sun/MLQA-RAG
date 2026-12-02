"""Task 5.10 unit rules: the join-policy guard (R-14.5) and the `remove` route step (6.2, DEV-17)."""

from __future__ import annotations

import pytest

from identity.service import join_policy_allows, route_step
from lmqa_models.contracts import Machine, route_rules

pytestmark = [pytest.mark.stage2, pytest.mark.unit]


@pytest.mark.parametrize(
    ("policy", "domains", "email", "allowed"),
    [
        ("manual", ["firm.example"], "a@firm.example", False),
        ("auto", [], None, True),
        ("domain_allowlist", ["Firm.Example"], "a@FIRM.example", True),
        ("domain_allowlist", ["firm.example"], "a@sub.firm.example", False),
        ("domain_allowlist", ["firm.example"], "a@evil.test", False),
        ("domain_allowlist", ["firm.example"], "a@b@firm.example", False),
        ("domain_allowlist", [], "a@firm.example", False),
        ("domain_allowlist", ["firm.example"], None, False),
        (None, None, "a@firm.example", False),
    ],
)
def test_join_policy_allows(
    policy: str | None, domains: list[str] | None, email: str | None, allowed: bool
) -> None:
    assert join_policy_allows(policy, domains, email) is allowed


@pytest.mark.parametrize("route", ["admin_membership", "tenant_membership"])
def test_remove_takes_the_variant_for_a_suspended_row(route: str) -> None:
    active = route_step(route, "remove", "active")
    suspended = route_step(route, "remove", "suspended")
    assert active is not None and suspended is not None
    assert (active.action, active.from_status, active.to_status) == ("remove", "active", "removed")
    assert (suspended.action, suspended.from_status) == ("remove_suspended", "suspended")
    assert route_step(route, "remove_suspended", "suspended") is None
    assert route_step(route, "promote", "active") is None


@pytest.mark.parametrize("route", ["admin_membership", "tenant_membership"])
def test_route_states_are_the_6_2_membership_states(route: str) -> None:
    assert Machine.load(route).states == Machine.load("membership").states
    assert "pending" not in Machine.load(route).states


def test_remove_steps_up_on_both_routes() -> None:
    # §15.4, §15.6: removal is DELETE on the membership, with step-up.
    rules = route_rules()
    assert rules[("DELETE", "/v1/org/admins/{membership_id}")].requires_step_up()
    assert rules[("DELETE", "/v1/workspace/tenants/{membership_id}")].requires_step_up()


def test_sso_connection_is_enabled_with_automatic_membership_off() -> None:
    """R-26.1: a customer identity provider never adds users to the organization on login."""
    import json

    import httpx

    from identity.auth0_mgmt import Auth0Config, Auth0Management

    sent: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 600, "scope": ""})
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(201, json={})

    client = httpx.Client(base_url="https://tenant.test", transport=httpx.MockTransport(handler))
    mgmt = Auth0Management(Auth0Config("tenant.test", "id", "secret"), client=client)
    mgmt.enable_sso_connection("org_1", "con_saml")
    assert sent == [
        (
            "POST",
            "/api/v2/organizations/org_1/enabled_connections",
            {"connection_id": "con_saml", "assign_membership_on_login": False},
        )
    ]
