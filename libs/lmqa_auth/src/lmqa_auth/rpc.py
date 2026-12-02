"""The wire format between the gateway's HTTP clients and the split services (task 7.6, R-1.10, R-28; DEV-12).

Every internal call carries, besides the caller's service credential:

  X-Context-Token   one audience, 60 s, minted by the gateway from the caller's `principal_v` row (R-28.1)
  X-Request-Id      the gateway request id (R-16.10, R-60.5), so verbose errors keep one id end to end

The resolved principal travels inside the signed token (extra claim `principal`), never in the request body; the
receiving service rebuilds it with `principal_from_context` and checks it against the standard claims and the
database (`require_current`), so scope comes only from the verified token and the database (R-1.10). Identity, which
owns the user rows, rebuilds it from the database by the token's `auth0_sub` instead.

Service errors cross the wire as `{"detail", "code", "error"}` and `service_error_from` turns them back into the same
`lmqa_models.errors.ServiceError` subclass, so the gateway's error envelope is unchanged.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import HTTPException

from lmqa_auth.context import ContextClaims
from lmqa_models import errors
from lmqa_models.principal import Membership, Principal

CONTEXT_HEADER = "X-Context-Token"
SERVICE_NAME_HEADER = "X-Service-Name"
SERVICE_CREDENTIAL_HEADER = "X-Service-Credential"
REQUEST_ID_HEADER = "X-Request-Id"

# Extra context-token claims (never one of lmqa_auth.context._RESERVED).
PRINCIPAL_CLAIM = "principal"
AUTH0_SUB_CLAIM = "auth0_sub"
UNSCOPED_ROLE = "none"  # a caller without a live membership (first login, onboarding)

_KNOWN: dict[str, type[errors.ServiceError]] = {
    cls.__name__: cls
    for cls in (
        errors.BadRequest,
        errors.Forbidden,
        errors.NotFound,
        errors.Conflict,
        errors.TooLarge,
        errors.TooManyRequests,
        errors.Unavailable,
    )
}
_BY_STATUS: dict[int, type[errors.ServiceError]] = {cls.status: cls for cls in _KNOWN.values()}


class RemoteServiceError(errors.ServiceError):
    """A service-specific `ServiceError` subclass (for example `identity.service.CodeInvalid`) seen over HTTP:
    same status, code and message."""

    def __init__(self, message: str, status: int, code: str | None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def principal_to_wire(p: Principal, *, contact: bool = False) -> dict[str, Any]:
    """JSON-safe principal. Email and name (personal data) only with `contact`."""
    return {
        "user_id": p.user_id,
        "sub": p.sub,
        "email": p.email if contact else None,
        "name": p.name if contact else None,
        "membership": dataclasses.asdict(p.membership) if p.membership else None,
    }


def principal_from_wire(data: Mapping[str, Any]) -> Principal:
    m = data.get("membership")
    fields = {f.name for f in dataclasses.fields(Membership)}
    membership = Membership(**{k: v for k, v in m.items() if k in fields}) if m else None
    return Principal(
        str(data["user_id"]),
        str(data.get("sub") or ""),
        data.get("email"),
        data.get("name"),
        membership,
    )


def _refuse() -> HTTPException:
    return HTTPException(401, "invalid context token")


def principal_from_context(claims: ContextClaims) -> Principal:
    """The principal carried in a verified token, consistent with the token's own standard claims."""
    data = claims.extra.get(PRINCIPAL_CLAIM)
    if not isinstance(data, Mapping):
        raise _refuse()
    try:
        p = principal_from_wire(data)
    except KeyError, TypeError, ValueError:
        raise _refuse() from None
    if p.user_id != claims.sub:
        raise _refuse()
    m = p.membership
    if m is None:
        if claims.role != UNSCOPED_ROLE:
            raise _refuse()
        return p
    if (m.org_id, m.workspace_id, m.role, m.principal_version) != (
        claims.org_id,
        claims.workspace_id,
        claims.role,
        claims.pv,
    ):
        raise _refuse()
    return p


def require_current(p: Principal, current_pv: Callable[[str], int | None]) -> Principal:
    """Refuse (401) a principal whose membership changed since the token was minted: `current_pv(user_id)` is the
    database's `app_principal_version()` for the user (None without a live membership)."""
    expected = p.membership.principal_version if p.membership else None
    actual = current_pv(p.user_id)
    if (actual or 0) != (expected or 0):
        raise _refuse()
    return p


def error_body(exc: errors.ServiceError) -> dict[str, Any]:
    return {"detail": exc.message, "code": exc.error_code, "error": type(exc).__name__}


def service_error_from(status: int, body: Any, *, service: str) -> errors.ServiceError:
    """The `ServiceError` a service answered with. Non-envelope failures (a 401 for a refused context token, a 5xx
    from a crash) become `Unavailable`, so the gateway fails closed with a 503."""
    detail = body.get("detail") if isinstance(body, Mapping) else None
    name = body.get("error") if isinstance(body, Mapping) else None
    code = body.get("code") if isinstance(body, Mapping) else None
    if not isinstance(detail, str) or not name:
        if status == 401:
            return errors.Unavailable(f"The {service} service refused the internal call.")
        return errors.Unavailable(f"The {service} service is unavailable.")
    cls = _KNOWN.get(str(name))
    if cls is not None and cls.status == status:
        return cls(detail)
    base = _BY_STATUS.get(status)
    if base is not None and code in (None, base.code):
        return base(detail)
    return RemoteServiceError(detail, status, code if isinstance(code, str) else None)
