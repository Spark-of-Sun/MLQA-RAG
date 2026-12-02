"""Gateway trust components (blueprint 8.5, 8.6, 9, 15, G3.2 to G3.10).

* `PrincipalCache` + `RevocationConsumer`: principals are resolved from `principal_v`; the in-process copy lives at
  most 5 s (R-23.2). A revocation message (Valkey `revocation:principal`, and the PostgreSQL `lmqa_revocation`
  NOTIFY on a direct connection as fallback) drops the entry and cuts the user's open streams at once. Every open
  stream's principal version is also polled every `STREAM_POLL_INTERVAL` s, so a stream is cut within 15 s even
  with both channels down (R-23.6). SLO: p99 <= 2 s with pub/sub healthy, <= 5 s without (R-23.5).
* Rate limits, quotas and idempotency keys live in `gateway.limits` (Valkey, fail closed; task 7.10).
* `step_up_decision` + `step_up_challenge`: per-role step-up (R-2.5, R-24) from the verified token's `auth_time`
  and auth strength, and the RFC 9470 response when authentication is too old or too weak.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psycopg
import valkey
from fastapi.responses import JSONResponse

from lmqa_auth.strength import (
    AUTH_STRENGTHS,
    PASSKEY,
    PHISHING_RESISTANT,
    RANK,
    at_least,
    normalize,
)
from lmqa_models.contracts import StepUpPolicy
from lmqa_models.settings import ConfigError

log = logging.getLogger("gateway.trust")
REVOCATION_CHANNEL = "revocation:principal"
SIGNER_REVOCATION_CHANNEL = "revocation:signer"
# NOTIFY from the principal_version_bump trigger (db/policies/11_access.sql)
PG_REVOCATION_CHANNEL = "lmqa_revocation"
PRINCIPAL_TTL = 5.0  # the in-process copy (R-23.2); the shared Valkey entry expires within 30 s
STREAM_POLL_INTERVAL = 10.0  # poll + one database round trip stays under the 15 s fallback (R-23.6)


# --- principals and revocation --------------------------------------------------------------------------------


@dataclass
class _Entry:
    value: Any
    expires: float
    pv: int | None


class PrincipalCache:
    def __init__(self, ttl: float = PRINCIPAL_TTL) -> None:
        self._ttl = ttl
        self._items: dict[str, _Entry] = {}
        self._lock = threading.Lock()
        self._stream_cancels: dict[str, set[Callable[[], None]]] = defaultdict(set)

    def get(self, sub: str) -> Any | None:
        with self._lock:
            entry = self._items.get(sub)
            if entry and entry.expires > time.monotonic():
                return entry.value
            self._items.pop(sub, None)
            return None

    def put(self, sub: str, value: Any, pv: int | None = None) -> None:
        with self._lock:
            self._items[sub] = _Entry(value, time.monotonic() + self._ttl, pv)

    def register_stream(self, user_id: str, cancel: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._stream_cancels[user_id].add(cancel)

        def done() -> None:
            with self._lock:
                self._stream_cancels[user_id].discard(cancel)

        return done

    def stream_users(self) -> list[str]:
        """Users with at least one open stream (the status poll's work list)."""
        with self._lock:
            return [u for u, cancels in self._stream_cancels.items() if cancels]

    def revoke(self, user_id: str) -> int:
        """Drop cached principals of `user_id` (keyed by sub, so scan values) and cancel its open streams."""
        with self._lock:
            for sub in [
                s for s, e in self._items.items() if getattr(e.value, "user_id", None) == user_id
            ]:
                del self._items[sub]
            cancels = list(self._stream_cancels.pop(user_id, set()))
        for cancel in cancels:
            cancel()
        return len(cancels)


class RevocationConsumer:
    """Subscribes to Valkey and LISTENs on PostgreSQL (each channel covers the other's outage), and polls the
    principal version of every user with an open stream (the fallback when both channels are down, R-23.6)."""

    def __init__(  # noqa: PLR0913 - each input is one revocation path
        self,
        cache: PrincipalCache,
        *,
        valkey_factory: Callable[[], valkey.Valkey] | None,
        pg_connect: Callable[[], psycopg.Connection[Any]] | None = None,
        on_signer_revoked: Callable[[str], None] | None = None,
        current_pv: Callable[[str], int | None] | None = None,
        poll_interval: float = STREAM_POLL_INTERVAL,
    ) -> None:
        self._cache = cache
        self._valkey = valkey_factory
        self._pg_connect = pg_connect
        self._on_signer = on_signer_revoked
        self._current_pv = current_pv
        self._poll_interval = poll_interval
        # user_id -> principal_version when the user's first open stream registered
        self._baseline: dict[str, int | None] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.received = 0

    def handle(self, message: str) -> None:
        user_id = message.split(":", 1)[0]
        self.received += 1
        with self._lock:
            self._baseline.pop(user_id, None)
        n = self._cache.revoke(user_id)
        log.info("revocation applied (streams cut: %d)", n)

    def register_stream(self, user_id: str, cancel: Callable[[], None]) -> Callable[[], None]:
        """`PrincipalCache.register_stream`, recording the user's principal version for the status poll. A
        database failure here cancels the stream at once (R-34.5: no request runs without PostgreSQL)."""
        done = self._cache.register_stream(user_id, cancel)
        if self._current_pv is None:
            return done
        try:
            pv = self._current_pv(user_id)
        except Exception:
            log.warning("principal version unreadable at stream start: stream cut (fail closed)")
            cancel()
            return done
        with self._lock:
            self._baseline.setdefault(user_id, pv)
        return done

    def poll_once(self) -> int:
        """Cut the streams of every user whose principal version changed (or is unreadable) since they opened."""
        if self._current_pv is None:
            return 0
        cut = 0
        live = set(self._cache.stream_users())
        with self._lock:
            for gone in set(self._baseline) - live:
                del self._baseline[gone]
            baseline = {u: self._baseline.get(u) for u in live}
        for user_id, pv in baseline.items():
            try:
                changed = self._current_pv(user_id) != pv
            except Exception:  # fail closed: a principal that cannot be checked is not served
                changed = True
            if changed:
                with self._lock:
                    self._baseline.pop(user_id, None)
                cut += self._cache.revoke(user_id)
        if cut:
            log.info("revocation applied by status poll (streams cut: %d)", cut)
        return cut

    def start(self) -> None:
        if self._valkey:
            threading.Thread(target=self._run_valkey, name="revocation-valkey", daemon=True).start()
        if self._pg_connect:
            threading.Thread(target=self._run_pg, name="revocation-pg", daemon=True).start()
        if self._current_pv:
            threading.Thread(target=self._run_poll, name="revocation-poll", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run_poll(self) -> None:
        while not self._stop.wait(self._poll_interval):
            try:
                self.poll_once()
            except Exception:
                log.exception("revocation status poll failed")

    def _run_valkey(self) -> None:
        assert self._valkey is not None
        while not self._stop.is_set():
            try:
                client = self._valkey()
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(REVOCATION_CHANNEL, SIGNER_REVOCATION_CHANNEL)
                while not self._stop.is_set():
                    msg = pubsub.get_message(timeout=1.0)
                    if not msg:
                        continue
                    data = (
                        msg["data"].decode() if isinstance(msg["data"], bytes) else str(msg["data"])
                    )
                    channel = (
                        msg["channel"].decode()
                        if isinstance(msg["channel"], bytes)
                        else str(msg["channel"])
                    )
                    if channel == SIGNER_REVOCATION_CHANNEL and self._on_signer:
                        self._on_signer(data)
                    else:
                        self.handle(data)
            except valkey.exceptions.ConnectionError, valkey.exceptions.TimeoutError, OSError:
                time.sleep(1.0)  # the PostgreSQL listener keeps working meanwhile

    def _run_pg(self) -> None:
        """LISTEN on a direct (autocommit) connection: the transaction pooler cannot hold a LISTEN."""
        assert self._pg_connect is not None
        while not self._stop.is_set():
            try:
                with self._pg_connect() as conn:
                    conn.execute("LISTEN lmqa_revocation")  # PG_REVOCATION_CHANNEL
                    while not self._stop.is_set():
                        for note in conn.notifies(timeout=1.0):
                            self.handle(note.payload)
            except psycopg.Error, OSError:
                time.sleep(1.0)  # Valkey and the status poll keep working meanwhile


# --- step-up (RFC 9470) ---------------------------------------------------------------------------------------


# An `auth_time` this far in the future is treated as forged or broken, never as fresh.
STEP_UP_CLOCK_SKEW = 60


@dataclass(frozen=True)
class StepUpChallenge:
    required: str  # an lmqa_auth.strength name
    max_age: int  # seconds


def effective_step_up_policy(
    contract: StepUpPolicy, override: str, *, app_env: str
) -> StepUpPolicy:
    """The contract's step-up policy with the testing-only `POLICY_STEP_UP_STRENGTH` applied.

    An empty override returns `contract` unchanged. Otherwise the override replaces the strength of every role the
    contract lists; `max_age` is kept, so only the factor changes. An unknown name is refused in every environment.
    With APP_ENV=production (the same switch that ignores FEATURE_* overrides) an override weaker than any role's
    contract strength is refused, so the gateway does not start (fail closed)."""
    if not override:
        return contract
    if override not in RANK:
        msg = f"POLICY_STEP_UP_STRENGTH must be one of {', '.join(AUTH_STRENGTHS)} or empty"
        raise ConfigError(msg)
    weaker = sorted(role for role, s in contract.strength.items() if not at_least(override, s))
    if weaker and app_env == "production":
        msg = (
            f"POLICY_STEP_UP_STRENGTH={override} is weaker than the step-up strength required for "
            f"{', '.join(weaker)}; it is a testing-only override and is refused when APP_ENV=production"
        )
        raise ConfigError(msg)
    if weaker:
        log.warning(
            "POLICY_STEP_UP_STRENGTH=%s lowers step-up for %s (testing only; refused in production)",
            override,
            ", ".join(weaker),
        )
    return StepUpPolicy(contract.max_age, dict.fromkeys(contract.strength, override))


def step_up_decision(  # noqa: PLR0913 - every input is part of the decision (design Property 7)
    role: str,
    strength: str,
    auth_time: int | None,
    *,
    policy: StepUpPolicy,
    now: float,
    max_age: int | None = None,
) -> StepUpChallenge | None:
    """None when the request may run; otherwise the challenge to send. Inputs come from the verified token only.

    The role's strength comes from `policy` (an unlisted role needs the strongest, `passkey`). The authentication
    must be at most `min(policy.max_age, max_age)` seconds old; `max_age` lets `Policy.step_up_max_age` only
    tighten the contract's 300 s."""
    required = policy.strength.get(role, PASSKEY)
    limit = min(policy.max_age, max_age) if max_age else policy.max_age
    age = None if auth_time is None else now - auth_time
    fresh = age is not None and -STEP_UP_CLOCK_SKEW <= age <= limit
    if fresh and at_least(normalize(strength), required):
        return None
    return StepUpChallenge(required, limit)


def step_up_challenge(required: str, max_age: int) -> JSONResponse:
    acr = "urn:lmqa:acr:passkey" if required in PHISHING_RESISTANT else "urn:lmqa:acr:mfa"
    header = (
        f'Bearer error="insufficient_user_authentication", '
        f'error_description="A stronger or more recent authentication is required", '
        f'acr_values="{acr}", max_age={max_age}'
    )
    return JSONResponse(
        {
            "detail": "step_up_required",
            "error": "insufficient_user_authentication",
            "required_strength": required,
            "acr_values": acr,
            "max_age": max_age,
        },
        status_code=401,
        headers={"WWW-Authenticate": header},
    )
