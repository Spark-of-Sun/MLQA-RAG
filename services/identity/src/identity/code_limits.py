"""Join-code attempt limits and the per-lookup-ID circuit breaker, shared by every replica through Valkey (R-16.7,
KD-11; closes the identity part of DEV-27).

Q-33 defaults (assumed; not stated in the design): an attempt is refused while its user has 5 failures in the last
15 minutes, its IP address has 20 failures in the last hour, or its lookup ID's breaker is open. The breaker opens
after 10 failures on one lookup ID from any user or IP address within 15 minutes and closes 15 minutes after opening.
All values are fields of `Limits`.

Each window is a sorted set of failure timestamps (ms). One Lua script checks all three conditions and another records
a failure (and opens the breaker), so each step is atomic across replicas. Time is the caller's wall clock in ms
(replicas are NTP-synced; milliseconds of skew are immaterial against 15-minute windows; the identity ACL user may
not run TIME); tests pass `now_ms` to replay timed sequences. IP addresses arrive already keyed-hashed by the caller,
so Valkey never holds a plaintext address; the secret part of a code never reaches this module.

Fail closed: if Valkey is unreachable or the identity ACL user is not configured, `refusal` raises
`LimiterUnavailable` and the caller refuses the attempt. Recording a failure while Valkey is down is skipped with a
warning; the next check then fails closed.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

import valkey
from valkey.exceptions import ValkeyError

from lmqa_models.infra import InfraConfigError, InfraSettings, load_infra_settings

log = logging.getLogger(__name__)

Refusal = Literal["user", "ip", "breaker"]

# KEYS: user zset, ip zset, [breaker]. ARGV: now ms, user window ms, user limit, ip window ms, ip limit.
_CHECK = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - tonumber(ARGV[2]))
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then return 'user' end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - tonumber(ARGV[4]))
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[5]) then return 'ip' end
if #KEYS >= 3 then
  local open_until = tonumber(redis.call('GET', KEYS[3]) or '0')
  if open_until > now then return 'breaker' end
end
return false
"""

# KEYS: user zset, ip zset, [lookup zset, breaker]. ARGV: now_ms, member, user window ms, ip window ms,
# breaker window ms, breaker threshold, breaker open ms. Returns 1 when this failure opened the breaker.
_FAIL = """
local now = tonumber(ARGV[1])
local m = ARGV[2]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - tonumber(ARGV[3]))
redis.call('ZADD', KEYS[1], now, m)
redis.call('PEXPIRE', KEYS[1], ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - tonumber(ARGV[4]))
redis.call('ZADD', KEYS[2], now, m)
redis.call('PEXPIRE', KEYS[2], ARGV[4])
if #KEYS >= 4 then
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now - tonumber(ARGV[5]))
  redis.call('ZADD', KEYS[3], now, m)
  redis.call('PEXPIRE', KEYS[3], ARGV[5])
  if redis.call('ZCARD', KEYS[3]) >= tonumber(ARGV[6]) then
    redis.call('SET', KEYS[4], now + tonumber(ARGV[7]), 'PX', ARGV[7])
    redis.call('DEL', KEYS[3])
    return 1
  end
end
return 0
"""


class LimiterUnavailable(RuntimeError):
    """Valkey cannot be reached or is not configured; the caller must refuse the attempt (fail closed)."""


@dataclass(frozen=True)
class Limits:
    user_failures: int = 5
    user_window_s: int = 15 * 60
    ip_failures: int = 20
    ip_window_s: int = 60 * 60
    breaker_failures: int = 10
    breaker_window_s: int = 15 * 60
    breaker_open_s: int = 15 * 60


def _now(now_ms: int | None) -> int:
    return time.time_ns() // 1_000_000 if now_ms is None else now_ms


def _client_from_infra(infra: InfraSettings | None = None) -> valkey.Valkey:
    infra = infra or load_infra_settings()
    return valkey.Valkey.from_url(  # pyright: ignore[reportUnknownMemberType]  # valkey leaves **kwargs untyped
        infra.valkey_url,
        username="identity",
        password=infra.valkey_password("identity"),
        socket_timeout=2,
        socket_connect_timeout=2,
    )


class CodeAttemptLimiter:
    """Keys live under `prefix` (the identity ACL user may touch `code:*` only)."""

    def __init__(
        self,
        client_factory: Callable[[], valkey.Valkey] = _client_from_infra,
        limits: Limits | None = None,
        prefix: str = "code:",
    ) -> None:
        self.limits = limits or Limits()
        self._prefix = prefix
        self._factory = client_factory
        self._client: valkey.Valkey | None = None
        self._scripts: tuple[Any, Any] | None = None
        self._lock = threading.Lock()

    def _ready(self) -> tuple[Any, Any]:
        with self._lock:
            if self._scripts is None:
                client = self._factory()
                self._client = client
                self._scripts = (client.register_script(_CHECK), client.register_script(_FAIL))
            return self._scripts

    def _keys(self, user: str, ip_key: str) -> list[str]:
        return [f"{self._prefix}u:{user}", f"{self._prefix}i:{ip_key}"]

    def refusal(
        self, user: str, ip_key: str, lookup_id: str | None, *, now_ms: int | None = None
    ) -> Refusal | None:
        """Which limit refuses this attempt, or None. Raises `LimiterUnavailable` when Valkey cannot answer."""
        lim = self.limits
        keys = self._keys(user, ip_key)
        if lookup_id:
            keys.append(f"{self._prefix}b:{lookup_id}")
        args = [
            _now(now_ms),
            lim.user_window_s * 1000,
            lim.user_failures,
            lim.ip_window_s * 1000,
            lim.ip_failures,
        ]
        try:
            check, _ = self._ready()
            out = check(keys=keys, args=args)
        except (ValkeyError, InfraConfigError, OSError) as exc:
            raise LimiterUnavailable(type(exc).__name__) from exc
        if out is None:
            return None
        text = out.decode() if isinstance(out, bytes) else str(out)
        return cast("Refusal", text)

    def record_failure(
        self, user: str, ip_key: str, lookup_id: str | None, *, now_ms: int | None = None
    ) -> bool:
        """Count one failed attempt against the user, the IP address and the lookup ID. True when this failure
        opened the lookup ID's breaker. A Valkey outage is logged, not raised: the next `refusal` fails closed."""
        lim = self.limits
        keys = self._keys(user, ip_key)
        if lookup_id:
            keys += [f"{self._prefix}l:{lookup_id}", f"{self._prefix}b:{lookup_id}"]
        args = [
            _now(now_ms),
            uuid.uuid4().hex,
            lim.user_window_s * 1000,
            lim.ip_window_s * 1000,
            lim.breaker_window_s * 1000,
            lim.breaker_failures,
            lim.breaker_open_s * 1000,
        ]
        try:
            _, fail = self._ready()
            opened = fail(keys=keys, args=args)
        except (ValkeyError, InfraConfigError, OSError) as exc:
            log.warning(
                "code-attempt failure not recorded: limiter unavailable (%s)", type(exc).__name__
            )
            return False
        if opened:
            log.warning("code circuit breaker opened for lookup ID %s", lookup_id)
        return bool(opened)
