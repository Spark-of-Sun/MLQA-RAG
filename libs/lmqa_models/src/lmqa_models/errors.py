"""Service errors and the shared error envelope.

The gateway maps each error to its HTTP status; messages are safe to show to the caller. Every error body is an
`ErrorEnvelope`: always `detail`; with FRONTEND_VERBOSE_ERRORS on (local development, never production) also
`status`, `code`, `endpoint` and `request_id` (R-2.6, R-16.10, R-60.5, R-99).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Stable snake_case codes per HTTP status. A handler may pass a more specific code (for example step_up_required).
CODE_BY_STATUS: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    502: "bad_gateway",
    503: "unavailable",
    504: "gateway_timeout",
}


def code_for_status(status: int) -> str:
    """The stable code for an HTTP status; unknown 4xx -> bad_request, anything else -> internal_error."""
    if status in CODE_BY_STATUS:
        return CODE_BY_STATUS[status]
    return "bad_request" if 400 <= status < 500 else "internal_error"


def endpoint_label(method: str, path: str) -> str:
    """`METHOD /route/path`, without the query string or fragment (never leaks query values)."""
    route = path.split("?", 1)[0].split("#", 1)[0] or "/"
    return f"{method.upper()} {route}"


@dataclass(frozen=True)
class ErrorEnvelope:
    """One error body shape for the gateway, the BFF and SSE `error` events."""

    detail: Any
    status: int = 500
    code: str | None = None
    endpoint: str | None = None
    request_id: str | None = None

    def body(self, verbose: bool) -> dict[str, Any]:
        """The JSON body. Verbose off: exactly `{"detail": ...}` as before; on: the debugging fields too."""
        if not verbose:
            return {"detail": self.detail}
        return {
            "detail": self.detail,
            "status": self.status,
            "code": self.code or code_for_status(self.status),
            "endpoint": self.endpoint,
            "request_id": self.request_id,
        }


class ServiceError(Exception):
    status = 400
    # Stable envelope code; None derives it from `status` (subclasses that set status per instance stay correct).
    code: str | None = None

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    @property
    def error_code(self) -> str:
        return self.code or code_for_status(self.status)


class BadRequest(ServiceError):
    status = 400
    code = "bad_request"


class Forbidden(ServiceError):
    status = 403
    code = "forbidden"


class NotFound(ServiceError):
    status = 404
    code = "not_found"


class Conflict(ServiceError):
    status = 409
    code = "conflict"


class TooLarge(ServiceError):
    status = 413
    code = "too_large"


class TooManyRequests(ServiceError):
    status = 429
    code = "rate_limited"


class Unavailable(ServiceError):
    """A dependency failed and nothing was released (fail closed)."""

    status = 503
    code = "unavailable"
