"""Per-request id (R-16.10, R-60.5): one UUID per HTTP request, set on every response as `X-Request-Id`, carried
in verbose error bodies and SSE events, and bound to every log record as `request_id`.

An incoming `X-Request-Id` (from the BFF) is kept only when it parses as a UUID; anything else is replaced, so a
caller cannot inject text into logs or responses.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, MutableMapping
from contextvars import ContextVar
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER = "X-Request-Id"
_HEADER_RAW = HEADER.lower().encode()
_current: ContextVar[str | None] = ContextVar("request_id", default=None)


def current_request_id() -> str | None:
    return _current.get()


def accept(value: str | None) -> str:
    """The incoming id when it is a valid UUID (normalized), otherwise a fresh one."""
    if value and len(value) <= 64:
        try:
            return str(uuid.UUID(value.strip()))
        except ValueError:
            pass
    return str(uuid.uuid4())


def of(state: Any) -> str:
    """The id stored on a request's state by the middleware (a fresh one outside it)."""
    return getattr(state, "request_id", None) or str(uuid.uuid4())


class RequestIdMiddleware:
    """Pure ASGI (streamed responses pass through unbuffered). Stores the id in `scope["state"]`, so handlers that run
    outside this middleware (the catch-all 500 handler) still read it from `request.state.request_id`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = next((v for k, v in scope.get("headers", []) if k.lower() == _HEADER_RAW), None)
        rid = accept(incoming.decode("latin-1") if incoming else None)
        state: MutableMapping[str, Any] = scope.setdefault("state", {})
        state["request_id"] = rid
        # Each ASGI request runs in its own task (own context copy), so the value is not reset afterwards: the
        # server's own "exception in ASGI application" record keeps the id too.
        _current.set(rid)
        raw = rid.encode()

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != _HEADER_RAW
                ]
                headers.append((_HEADER_RAW, raw))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_id)


def _install_log_binding() -> None:
    """Every log record carries `request_id` ("-" outside a request). Idempotent."""
    previous: Callable[..., logging.LogRecord] = logging.getLogRecordFactory()
    if getattr(previous, "_lmqa_request_id", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        record.request_id = _current.get() or "-"
        return record

    factory._lmqa_request_id = True  # type: ignore[attr-defined] # pyright: ignore[reportFunctionMemberAccess]
    logging.setLogRecordFactory(factory)


_install_log_binding()
