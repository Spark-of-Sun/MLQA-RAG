"""Account routes (task 23.3; §15.2, §15.3; R-10.7, R-13.5, R-20.4, R-21.4, R-23, R-71, R-81.5).

The service is `prod.account`: `gateway_inprocess.account.Account` in process, or
`gateway.clients.account.AccountClient` with `SERVICE_TRANSPORT=http`. Every route is in contracts/authz-matrix.yaml
(block "Task 23.3"):

    GET  /v1/me/authenticators     authenticated; count and types only (feature auth0_organizations)
    GET  /v1/onboarding/status     authenticated; membership, organization and workspace state (auth0_organizations)
    POST /v1/me/sessions/revoke    every member role; not in §15 (feature server_side_sessions)

`me_fields` adds `auth_strength`, `has_backup_authenticator` and `capabilities` to `GET /v1/me` (gateway.app).
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import logging
from typing import Any

from fastapi import FastAPI, Request

from lmqa_auth.strength import normalize
from lmqa_models.principal import Principal

log = logging.getLogger("gateway.account")


def me_fields(svc: Any, p: Principal, request: Request) -> dict[str, Any]:
    """`auth_strength` from the verified token (R-21.2), and identity's `has_backup_authenticator` and capabilities
    (R-10.7, R-21.4). `GET /v1/me` backs every page, so an unreadable count answers null (unknown), not an error."""
    claims = getattr(request.state, "claims", None)
    strength = getattr(claims, "auth_strength", None)
    out: dict[str, Any] = {
        "auth_strength": normalize(strength) if strength else None,
        "has_backup_authenticator": None,
    }
    try:
        out.update(svc.production.account.me_extra(p))
    except Exception as exc:  # fail soft on a read-only convenience field, logged
        log.warning("authenticator status unavailable for /v1/me: %s", type(exc).__name__)
    return out


def register_account_routes(app: FastAPI, svc: Any, P: Any) -> None:
    prod: Any = svc.production

    @app.get("/v1/me/authenticators")
    def my_authenticators(p: P) -> dict[str, Any]:
        # Count and types synced read-only from Auth0 by the identity worker; never an ID, name or key (R-71.2).
        return prod.account.authenticators(p)

    @app.get("/v1/onboarding/status")
    def onboarding_status(p: P) -> dict[str, Any]:
        # Polled by the awaiting-approval page (R-13.5): states only, no names, IDs or other data.
        return prod.account.onboarding_status(p)

    @app.post("/v1/me/sessions/revoke")
    def revoke_my_sessions(p: P) -> dict[str, Any]:
        # "Sign out everywhere" (R-20.4, R-23): principal_version bump and NOTIFY (cached principals drop, open
        # streams are cut), then the Auth0 sessions and refresh tokens end. The BFF deletes its own sessions.
        return prod.account.revoke_sessions(p)
