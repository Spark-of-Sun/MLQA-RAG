"""Auth0 access-token verification.

Only RS256 access tokens for our API audience and issuer are accepted; `alg=none`, HS256 confusion, wrong
audience or issuer, expired or not-yet-valid tokens all raise `Unauthorized`, which the gateway turns into
one uniform 401 (G3.1). Role, workspace and status are never read from the token: they come from the
database on every request, so a suspension applies at the next request.

Two audiences (design 8.2, DEV-10): `main` carries the Auth0 Organization of the login and, once
`AUTH0_ORGANIZATIONS=on`, a `main` token without `org_id` is refused; `onboarding` is for people who have no
organization yet, so an `onboarding` token that carries an `org_id` is always refused. The post-login Action denies
both cases at Auth0 as well.

The token must also come from an allowed client (`azp`, R-22.2). After the principal is resolved, the gateway compares
the token's `org_id` with the membership's Auth0 Organization (`check_membership_org`, R-22.4) and denies and alerts
on a role claim that differs from the database role (`role_claim_mismatch`, R-20.7, Q-10).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import jwt

from lmqa_auth.strength import PASSWORD, normalize
from lmqa_models.settings import Settings

MAIN = "main"
ONBOARDING = "onboarding"


class Unauthorized(Exception):
    """Any token problem. The reason is for logs only."""


@dataclass(frozen=True)
class Claims:
    sub: str
    email: str | None
    name: str | None
    # Authentication facts from the post-login Action (infra/auth0/actions/post-login.js); never authorization.
    org_id: str | None = None
    auth_strength: str = PASSWORD  # one of lmqa_auth.strength.AUTH_STRENGTHS
    amr: tuple[str, ...] = ()
    authenticator: str | None = None
    auth_time: int | None = None
    role_claim: str | None = (
        None  # only compared with the database role; a mismatch is denied and alerted
    )
    # The Auth0 client the token was issued to; checked against the allowed clients.
    azp: str | None = None


def check_azp(azp: object, allowed: frozenset[str]) -> None:
    """R-22.2: `azp` must be an allowed client. No configured client means the check is off (local tests)."""
    if allowed and (not isinstance(azp, str) or azp not in allowed):
        raise Unauthorized("azp")


def check_membership_org(token_org: str | None, membership_org: str | None) -> None:
    """R-22.4: a token's `org_id` must equal the Auth0 Organization of the caller's membership.

    `membership_org` is `organizations.auth0_org_id` of the resolved membership, or None when the caller has no
    membership or the organization has no Auth0 Organization. A token without `org_id` passes here: whether one is
    required is `check_organization`'s rule (AUTH0_ORGANIZATIONS), applied at verification."""
    if token_org is None:
        return
    if membership_org is None or token_org != membership_org:
        raise Unauthorized("organization mismatch")


def role_claim_mismatch(role_claim: str | None, db_role: str | None) -> bool:
    """R-20.6/7 (Q-10): the token's role claim is a routing hint; it is never used to authorize. A claim that
    differs from the database role (including a claim when the database has no membership) is a mismatch."""
    if role_claim is None:
        return False
    return role_claim.strip().lower() != (db_role or "")


def auth_time_of(claims: dict[str, object], ns: str) -> int | None:
    """The verified token's authentication time in seconds: the standard `auth_time`, else `<ns>/auth_time`.

    Auth0 puts `auth_time` in ID tokens only; the post-login Action adds `<ns>/auth_time` to the access token.
    Only an integer counts (a bool or a string does not), so a malformed value means "not fresh"."""
    for name in ("auth_time", f"{ns}/auth_time"):
        value = claims.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def check_organization(audience: str, org_id: object, *, required: bool) -> None:
    """`onboarding` denies an organization; `main` requires one when Organizations are on."""
    has_org = isinstance(org_id, str) and bool(org_id)
    if audience == ONBOARDING and org_id is not None:
        raise Unauthorized("organization on onboarding audience")
    if audience == MAIN and required and not has_org:
        raise Unauthorized("organization required")


class TokenVerifier:
    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._jwks = jwt.PyJWKClient(
            settings.auth0_jwks_url, cache_keys=True, lifespan=3600, timeout=10
        )

    def _audience(self, audience: str) -> str:
        value = {MAIN: self._s.auth0_audience, ONBOARDING: self._s.auth0_audience_onboarding}.get(
            audience
        )
        if not value:
            raise Unauthorized("audience not configured")
        return value

    def verify(self, token: str, audience: str = MAIN) -> Claims:
        expected = self._audience(audience)
        try:
            if jwt.get_unverified_header(token).get("alg") != "RS256":
                raise Unauthorized("alg")
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=expected,
                issuer=self._s.auth0_issuer,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
                leeway=30,
            )
        except Unauthorized:
            raise
        except (jwt.PyJWTError, httpx.HTTPError, ValueError) as exc:
            raise Unauthorized(type(exc).__name__) from exc
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise Unauthorized("sub")
        ns = self._s.auth0_claims_namespace
        email = claims.get(f"{ns}/email") or claims.get("email")
        name = claims.get(f"{ns}/name") or claims.get("name")
        strength = claims.get(f"{ns}/auth_strength")
        amr = claims.get(f"{ns}/amr") or claims.get("amr") or []
        org = claims.get("org_id") or claims.get(f"{ns}/org_id")
        check_organization(audience, org, required=self._s.auth0_organizations)
        azp = claims.get("azp") or claims.get("client_id")
        check_azp(azp, self._s.auth0_allowed_clients)
        auth_time = auth_time_of(claims, ns)
        role = claims.get(f"{ns}/role")
        return Claims(
            sub,
            email if isinstance(email, str) else None,
            name if isinstance(name, str) else None,
            org_id=org if isinstance(org, str) else None,
            auth_strength=normalize(strength),
            amr=tuple(str(a) for a in amr) if isinstance(amr, list) else (),
            authenticator=str(claims.get(f"{ns}/authenticator") or "") or None,
            auth_time=auth_time,
            role_claim=str(role) if role else None,
            azp=azp if isinstance(azp, str) else None,
        )

    def userinfo(self, token: str) -> tuple[str | None, str | None]:
        """Email and name from Auth0 /userinfo (the token carries `openid`). Used once per new user."""
        if not self._s.auth0_domain:
            return None, None
        try:
            resp = httpx.get(
                f"https://{self._s.auth0_domain}/userinfo",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
        except httpx.HTTPError:
            return None, None
        if resp.status_code != 200:
            return None, None
        data = resp.json()
        return data.get("email"), data.get("name") or data.get("nickname")
