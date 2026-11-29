"""Gateway rate limits, concurrency caps and idempotency keys in Valkey, shared by every replica (R-64.3, R-70.2;
closes the Gateway part of DEV-27). The pattern follows `identity.code_limits`: each check is one Lua script, so it is
atomic across replicas, and time is the caller's wall clock in ms (tests pass `now_ms`).

* `ValkeyLimits.admit(levels)`: sliding windows checked together. A request is admitted only if every level (for
  example tenant, workspace and organization) has room, and then it is counted at every level. A refused request is
  counted nowhere, so a full workspace does not use up its tenants' budgets.
* `ValkeyLimits.acquire / release`: a counting semaphore of leases (a sorted set of lease tokens scored by expiry).
  A lease that is never released (a crashed replica) expires on its own.
* `IdempotencyStore`: `Idempotency-Key` on state-changing calls, scoped per principal. `begin` reserves the key with
  the request digest (method, path, body); the same key and body later replays the stored response; a different
  request under the same key is refused (422); a replay while the first call is still running is refused (409).
  Responses with status >= 500, streamed responses and calls that raise release the key so the client may retry.
* `IdempotencyMiddleware`: hashes the request body as the app reads it and records the response for `begin`.

Fail closed: if Valkey is unreachable or the gateway ACL user is not configured, every call raises
`LimiterUnavailable` and the Gateway answers 503. Only state-changing requests are limited (queries, uploads) or
carry idempotency keys, so reads never depend on Valkey here.
Keys: `rl:*` and `idem:*`, both in the gateway ACL user's key patterns (`tools/infra_config.py`).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import valkey
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from valkey.exceptions import ValkeyError

from lmqa_models.infra import InfraConfigError, InfraSettings, load_infra_settings

log = logging.getLogger("gateway.limits")

# KEYS: one sorted set per level. ARGV: now ms, window ms, member, limit per key (same order).
# Returns 0 when admitted, else the 1-based index of the first full level.
_ADMIT = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
for i, k in ipairs(KEYS) do
  redis.call('ZREMRANGEBYSCORE', k, '-inf', now - window)
  if redis.call('ZCARD', k) >= tonumber(ARGV[3 + i]) then return i end
end
for _, k in ipairs(KEYS) do
  redis.call('ZADD', k, now, ARGV[3])
  redis.call('PEXPIRE', k, window)
end
return 0
"""

# KEYS: lease set. ARGV: now ms, cap, lease ms, token. Returns 1 when a lease was taken.
_ACQUIRE = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then return 0 end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[4])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 1
"""

# KEYS: idempotency hash. ARGV: digest, pending ms.
_BEGIN = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  redis.call('HSET', KEYS[1], 'd', ARGV[1])
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return {'new'}
end
local v = redis.call('HMGET', KEYS[1], 'd', 's', 'b', 't')
if v[1] ~= ARGV[1] then return {'conflict'} end
if not v[2] then return {'pending'} end
return {'replay', v[2], v[3] or '', v[4] or ''}
"""

# KEYS: idempotency hash. ARGV: digest, status, body, content type, keep ms.
_COMPLETE = """
if redis.call('HGET', KEYS[1], 'd') ~= ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 's', ARGV[2], 'b', ARGV[3], 't', ARGV[4])
redis.call('PEXPIRE', KEYS[1], ARGV[5])
return 1
"""

# KEYS: idempotency hash. ARGV: digest. Deletes a reservation that has no stored response.
_RELEASE = """
if redis.call('HGET', KEYS[1], 'd') ~= ARGV[1] then return 0 end
if redis.call('HEXISTS', KEYS[1], 's') == 1 then return 0 end
return redis.call('DEL', KEYS[1])
"""

_ERRORS = (ValkeyError, InfraConfigError, OSError)


class LimiterUnavailable(RuntimeError):
    """Valkey cannot be reached or is not configured; the caller must refuse the request (fail closed)."""


def _now(now_ms: int | None) -> int:
    return time.time_ns() // 1_000_000 if now_ms is None else now_ms


def gateway_client(infra: InfraSettings | None = None) -> valkey.Valkey:
    infra = infra or load_infra_settings()
    return valkey.Valkey.from_url(  # pyright: ignore[reportUnknownMemberType]  # valkey leaves **kwargs untyped
        infra.valkey_url,
        username="gateway",
        password=infra.valkey_password("gateway"),
        socket_timeout=2,
        socket_connect_timeout=2,
    )


class _Scripts:
    """A lazily connected client and its registered scripts; connection errors surface as `LimiterUnavailable`."""

    def __init__(self, client_factory: Callable[[], valkey.Valkey], sources: Sequence[str]) -> None:
        self._factory = client_factory
        self._sources = sources
        self._scripts: list[Any] | None = None
        self._lock = threading.Lock()

    def run(self, index: int, keys: list[str], args: list[Any]) -> Any:
        try:
            with self._lock:
                if self._scripts is None:
                    client = self._factory()
                    self._scripts = [client.register_script(s) for s in self._sources]
                script = self._scripts[index]
            return script(keys=keys, args=args)
        except _ERRORS as exc:
            raise LimiterUnavailable(type(exc).__name__) from exc


class ValkeyLimits:
    """Keys live under `prefix` (the gateway ACL user may touch `rl:*`; tests use `lmqa-test:*`)."""

    def __init__(
        self, client_factory: Callable[[], valkey.Valkey] = gateway_client, prefix: str = "rl:"
    ) -> None:
        self.prefix = prefix
        self._run = _Scripts(client_factory, (_ADMIT, _ACQUIRE)).run
        self._release_factory = client_factory
        self._client: valkey.Valkey | None = None

    def admit(
        self,
        levels: Sequence[tuple[str, int]],
        window_s: float = 60.0,
        *,
        now_ms: int | None = None,
    ) -> int | None:
        """Count one request against every `(key, limit)` level, or none. Returns None when admitted, else the
        index (0-based) of the first full level. Raises `LimiterUnavailable` when Valkey cannot answer."""
        keys = [self.prefix + k for k, _ in levels]
        args: list[Any] = [_now(now_ms), int(window_s * 1000), uuid.uuid4().hex]
        args += [limit for _, limit in levels]
        full = int(self._run(0, keys, args))
        return None if full == 0 else full - 1

    def acquire(
        self, key: str, cap: int, lease_s: float, *, now_ms: int | None = None
    ) -> str | None:
        """Take one of `cap` leases on `key`; the lease token, or None when all are taken."""
        token = uuid.uuid4().hex
        taken = self._run(1, [self.prefix + key], [_now(now_ms), cap, int(lease_s * 1000), token])
        return token if taken else None

    def release(self, key: str, token: str) -> None:
        """Return a lease early. Best effort: a lease that cannot be returned expires with its lease time."""
        try:
            if self._client is None:
                self._client = self._release_factory()
            self._client.zrem(self.prefix + key, token)
        except _ERRORS as exc:
            log.warning("lease not released (%s); it expires on its own", type(exc).__name__)


# --- idempotency ----------------------------------------------------------------------------------------------

STATE_CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HEADER = b"idempotency-key"
_SCOPE_KEY = "lmqa.idempotency"


@dataclass(frozen=True)
class Begin:
    outcome: Literal["new", "conflict", "pending", "replay"]
    status: int = 0
    body: bytes = b""
    content_type: str = ""


def valid_key(key: str) -> bool:
    return 8 <= len(key) <= 128 and key.isascii() and key.isprintable()


class IdempotencyStore:
    """`idem:<principal>:<sha256(key)>` hashes: digest `d`, and once complete status `s`, body `b`, type `t`."""

    def __init__(
        self,
        client_factory: Callable[[], valkey.Valkey] = gateway_client,
        prefix: str = "idem:",
        *,
        keep_s: int = 24 * 3600,
        pending_s: int = 600,
        max_body: int = 1024 * 1024,
    ) -> None:
        self._prefix = prefix
        self._run = _Scripts(client_factory, (_BEGIN, _COMPLETE, _RELEASE)).run
        self.keep_s = keep_s
        self.pending_s = pending_s
        self.max_body = max_body

    def _key(self, principal: str, key: str) -> str:
        return f"{self._prefix}{principal}:{hashlib.sha256(key.encode()).hexdigest()}"

    def begin(self, principal: str, key: str, digest: str) -> Begin:
        out = [
            p if isinstance(p, bytes) else str(p).encode()
            for p in self._run(0, [self._key(principal, key)], [digest, self.pending_s * 1000])
        ]
        outcome = out[0].decode()
        if outcome == "replay":
            return Begin("replay", int(out[1]), out[2], out[3].decode("latin-1"))
        assert outcome in {"new", "conflict", "pending"}
        return Begin(outcome)  # pyright: ignore[reportArgumentType]  # checked just above

    def complete(  # noqa: PLR0913 - one stored response
        self, principal: str, key: str, digest: str, *, status: int, body: bytes, content_type: str
    ) -> None:
        args = [digest, status, body, content_type, self.keep_s * 1000]
        self._run(1, [self._key(principal, key)], args)

    def release(self, principal: str, key: str, digest: str) -> None:
        self._run(2, [self._key(principal, key)], [digest])


@dataclass
class IdempotencyContext:
    """Per-request state shared by the middleware (body digest, response capture) and the route dependency."""

    key: str
    hasher: Any
    body_done: bool = False
    principal: str | None = None  # set by `reserve` when the key was reserved for this call
    digest: str = ""
    status: int = 0
    content_type: str = ""
    stored: bool = True
    size: int = 0
    chunks: list[bytes] = field(default_factory=list[bytes])
    finished: bool = False


def context_of(scope: Scope) -> IdempotencyContext | None:
    return scope.get("state", {}).get(_SCOPE_KEY)


def request_digest(ctx: IdempotencyContext) -> str:
    return ctx.hasher.hexdigest()


class IdempotentReplay(Exception):
    """Raised by `reserve` to answer with the stored response; the app's handler turns it into that response."""

    def __init__(self, begun: Begin) -> None:
        super().__init__("idempotent_replay")
        self.begun = begun


async def reserve(
    scope: Scope,
    read_body: Callable[[], Awaitable[bytes]],
    store: IdempotencyStore,
    principal: str,
) -> None:
    """Route dependency step, run after the guard: reserve the request's key for `principal`, or raise.

    No header (or a safe method): nothing to do. Malformed key: 400. Same key and request already answered:
    `IdempotentReplay`. Same key, different method, path or body: 422. Same request still running: 409. Valkey
    unavailable: `LimiterUnavailable` (503)."""
    ctx = context_of(scope)
    if ctx is None:
        return
    if not valid_key(ctx.key):
        raise HTTPException(400, "Idempotency-Key must be 8 to 128 printable ASCII characters.")
    if not ctx.body_done:
        # Routes without body parameters: the receive wrapper hashes the body as this reads it.
        await read_body()
    digest = request_digest(ctx)
    begun = await run_in_threadpool(store.begin, principal, ctx.key, digest)
    if begun.outcome == "new":
        ctx.principal, ctx.digest = principal, digest
    elif begun.outcome == "replay":
        raise IdempotentReplay(begun)
    elif begun.outcome == "conflict":
        raise HTTPException(422, "This Idempotency-Key was already used for a different request.")
    else:
        raise HTTPException(409, "A request with this Idempotency-Key is still in progress.")


def replay_response(begun: Begin) -> Response:
    headers = {"Idempotent-Replayed": "true"}
    if begun.status in {204, 304}:  # bodiless statuses
        return Response(status_code=begun.status, headers=headers)
    return Response(
        begun.body, status_code=begun.status, media_type=begun.content_type or None, headers=headers
    )


class IdempotencyMiddleware:
    """Pure ASGI, so streamed responses pass through unbuffered. It does nothing for requests without an
    `Idempotency-Key` header or with a safe method; the reservation itself is made by the route dependency after the
    principal is known (keys are scoped per principal, and an unauthenticated call must never see a replay)."""

    def __init__(self, app: ASGIApp, store: IdempotencyStore) -> None:
        self.app = app
        self.store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        key = None
        if scope["type"] == "http" and scope["method"] in STATE_CHANGING:
            key = next((v.decode("latin-1") for k, v in scope["headers"] if k == _HEADER), None)
        if key is None:
            await self.app(scope, receive, send)
            return
        ctx = IdempotencyContext(
            key=key, hasher=hashlib.sha256(f"{scope['method']}\0{scope['path']}\0".encode())
        )
        scope.setdefault("state", {})[_SCOPE_KEY] = ctx

        async def receive_hashing() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                ctx.hasher.update(message.get("body", b""))
                ctx.body_done = not message.get("more_body", False)
            return message

        async def send_capturing(message: Message) -> None:
            if ctx.principal is not None and not ctx.finished:
                await self._capture(ctx, message)
            await send(message)

        try:
            await self.app(scope, receive_hashing, send_capturing)
        finally:
            if ctx.principal is not None and not ctx.finished:  # raised, or never sent a final body
                ctx.stored = False
                await self._finish(ctx)

    async def _capture(self, ctx: IdempotencyContext, message: Message) -> None:
        if message["type"] == "http.response.start":
            ctx.status = int(message["status"])
            headers = {k.lower(): v for k, v in message.get("headers", [])}
            ctx.content_type = headers.get(b"content-type", b"").decode("latin-1")
            # A failure may succeed on retry; a stream is resumed by `Last-Event-ID`, not replayed.
            ctx.stored = ctx.status < 500 and not ctx.content_type.startswith("text/event-stream")
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            ctx.size += len(body)
            if ctx.stored and ctx.size <= self.store.max_body:
                ctx.chunks.append(body)
            else:
                ctx.stored = False
            if not message.get("more_body", False):
                await self._finish(ctx)

    async def _finish(self, ctx: IdempotencyContext) -> None:
        ctx.finished = True
        assert ctx.principal is not None
        try:
            if ctx.stored:
                await run_in_threadpool(
                    self.store.complete,
                    ctx.principal,
                    ctx.key,
                    ctx.digest,
                    status=ctx.status,
                    body=b"".join(ctx.chunks),
                    content_type=ctx.content_type,
                )
            else:
                await run_in_threadpool(self.store.release, ctx.principal, ctx.key, ctx.digest)
        except LimiterUnavailable as exc:
            # The reservation expires after `pending_s`; until then a retry gets 409 (never a second effect).
            log.warning("idempotency result not recorded (%s)", exc)
