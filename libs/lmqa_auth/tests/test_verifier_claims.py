"""Unit tests for the `azp`, organization and role-claim checks (R-20.7, R-22.2, R-22.4, DEV-30, Q-10)."""

from __future__ import annotations

import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from lmqa_auth.verifier import (
    TokenVerifier,
    Unauthorized,
    check_azp,
    check_membership_org,
    role_claim_mismatch,
)
from lmqa_models.settings import Settings, allowed_clients

pytestmark = [pytest.mark.unit, pytest.mark.stage2]

BFF, HARNESS = "bff-client", "harness-client"
ISS, AUD, NS = "https://tenant.example/", "https://api.example", "https://claims.example"


def test_azp_must_be_an_allowed_client() -> None:
    allowed = frozenset({BFF, HARNESS})
    check_azp(BFF, allowed)
    check_azp(HARNESS, allowed)
    for bad in ("other-client", None, "", 3):
        with pytest.raises(Unauthorized):
            check_azp(bad, allowed)


def test_azp_is_not_checked_when_no_client_is_configured() -> None:
    check_azp(None, frozenset())
    check_azp("anything", frozenset())


def test_allowed_clients_come_from_the_bff_harness_and_extra_list_and_skip_placeholders() -> None:
    env = {
        "AUTH0_CLIENT_ID_BFF": BFF,
        "AUTH0_CLIENT_ID_HARNESS": "<AUTH0_HARNESS_CLIENT_ID>",
        "AUTH0_ALLOWED_CLIENTS": " a , b ,",
    }
    assert allowed_clients(env) == frozenset({BFF, "a", "b"})
    assert allowed_clients({}) == frozenset()


def test_token_org_must_equal_the_membership_org() -> None:
    # No org claim: the AUTH0_ORGANIZATIONS rule decides at verification.
    check_membership_org(None, None)
    check_membership_org(None, "org_1")
    check_membership_org("org_1", "org_1")
    for membership_org in ("org_2", None):
        with pytest.raises(Unauthorized):
            check_membership_org("org_1", membership_org)


def test_role_claim_is_only_compared_never_trusted() -> None:
    assert not role_claim_mismatch(None, "tenant")
    assert not role_claim_mismatch(None, None)
    assert not role_claim_mismatch("admin", "admin")
    assert not role_claim_mismatch(" Admin ", "admin")
    assert role_claim_mismatch("super_admin", "tenant")
    assert role_claim_mismatch("admin", None)  # a claim without a database membership


# --- verify() with a real RS256 token ---------------------------------------------------------------------------

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Jwks:
    """The JWKS lookup returns the test key's public half (the network fetch is PyJWKClient's own code)."""

    class _K:
        key = _KEY.public_key()

    def get_signing_key_from_jwt(self, _token: str) -> Any:
        return self._K()


def _verifier(**overrides: Any) -> TokenVerifier:
    s = Settings(
        auth0_domain="tenant.example",
        auth0_audience=AUD,
        auth0_claims_namespace=NS,
        auth0_allowed_clients=frozenset({BFF, HARNESS}),
    ).with_overrides(**overrides)
    v = TokenVerifier(s)
    v._jwks = _Jwks()  # type: ignore[assignment]
    return v


def _token(**claims: Any) -> str:
    now = int(time.time())
    body = {"iss": ISS, "aud": AUD, "sub": "auth0|u1", "iat": now, "exp": now + 600, **claims}
    return jwt.encode(body, _KEY, algorithm="RS256")


def test_verify_accepts_an_allowed_azp_and_returns_it_with_the_org_and_role_claim() -> None:
    c = _verifier().verify(_token(azp=BFF, org_id="org_1", **{f"{NS}/role": "admin"}))
    assert (c.azp, c.org_id, c.role_claim) == (BFF, "org_1", "admin")


@pytest.mark.parametrize("claims", [{"azp": "other-client"}, {}])
def test_verify_rejects_a_token_from_another_client_or_without_azp(claims: dict[str, Any]) -> None:
    with pytest.raises(Unauthorized):
        _verifier().verify(_token(**claims))


def test_verify_without_org_id_passes_while_organizations_are_off_and_fails_when_on() -> None:
    assert _verifier().verify(_token(azp=BFF)).org_id is None
    with pytest.raises(Unauthorized):
        _verifier(auth0_organizations=True).verify(_token(azp=BFF))


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"auth_time": 100}, 100),
        ({f"{NS}/auth_time": 200}, 200),  # Auth0 access tokens: only the Action's namespaced claim
        ({"auth_time": 100, f"{NS}/auth_time": 200}, 100),  # the standard claim wins
        ({"auth_time": "100", f"{NS}/auth_time": 200}, 200),
        ({f"{NS}/auth_time": "200"}, None),
        ({f"{NS}/auth_time": True}, None),
        ({"https://other.example/auth_time": 300}, None),  # another namespace is ignored
        ({}, None),
    ],
)
def test_verify_reads_auth_time_then_the_namespaced_claim(
    claims: dict[str, Any], expected: int | None
) -> None:
    assert _verifier().verify(_token(azp=BFF, **claims)).auth_time == expected
