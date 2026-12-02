"""Out-of-scope lookups in bursts (R-63.1, blueprint 13.6; task 19.8).

Every 404 the gateway answers to an authenticated caller is counted per principal in a sliding window. When one
principal reaches `ALERT_NOT_FOUND_BURST` 404s within `ALERT_NOT_FOUND_WINDOW_SECONDS`, the gateway raises
`not_found_burst` through `alert_raise` (db/policies/40_alerts.sql), at most once per principal and window. The
principal is named by a keyed hash (a per-process key), never by the token, path or any request text; the 404 body
is unchanged (R-2.2). Counting is per gateway process: with several replicas each counts its own share.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any

from lmqa_audit.alerts import hour_bucket, raise_alert_safely
from lmqa_db import Claims
from lmqa_db.pool import scoped

log = logging.getLogger("gateway.detection")
BURST_SETTING = "ALERT_NOT_FOUND_BURST"
WINDOW_SETTING = "ALERT_NOT_FOUND_WINDOW_SECONDS"
DEFAULT_BURST = 30
DEFAULT_WINDOW = 60
MAX_TRACKED = 10_000  # principals held in memory; the least recently seen is dropped first


def _positive(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name} must be a whole number") from None
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0")
    return value


class NotFoundBursts:
    """Sliding-window 404 counter per principal. `alert(subject)` runs on a background thread once a burst is seen."""

    def __init__(
        self,
        alert: Callable[[str], None],
        *,
        burst: int = DEFAULT_BURST,
        window: float = DEFAULT_WINDOW,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._alert = alert
        self._burst = burst
        self._window = window
        self._clock = clock
        self._key = secrets.token_bytes(32)
        self._seen: OrderedDict[str, deque[float]] = OrderedDict()
        self._alerted: dict[str, float] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, env: Mapping[str, str], alert: Callable[[str], None]) -> NotFoundBursts:
        return cls(
            alert,
            burst=_positive(env, BURST_SETTING, DEFAULT_BURST),
            window=_positive(env, WINDOW_SETTING, DEFAULT_WINDOW),
        )

    def _who(self, principal: str) -> str:
        return hashlib.blake2b(principal.encode(), key=self._key, digest_size=16).hexdigest()

    def record(self, principal: str | None) -> bool:
        """Count one 404 for `principal` (the token subject); True when this one completes a burst."""
        if not principal:
            return False
        who = self._who(principal)
        now = self._clock()
        with self._lock:
            hits = self._seen.pop(who, None) or deque()
            self._seen[who] = hits
            hits.append(now)
            while hits and now - hits[0] > self._window:
                hits.popleft()
            while len(self._seen) > MAX_TRACKED:
                old, _ = self._seen.popitem(last=False)
                self._alerted.pop(old, None)
            if (
                len(hits) < self._burst
                or now - self._alerted.get(who, -self._window) < self._window
            ):
                return False
            self._alerted[who] = now
        log.warning(
            "404 burst: %d out-of-scope lookups within %ss by one principal",
            self._burst,
            self._window,
        )
        threading.Thread(target=self._alert, args=(f"{who}:{hour_bucket()}",), daemon=True).start()
        return True


def db_alert_sink(db: Any) -> Callable[[str], None]:
    """The alert writer for the gateway's pool: the in-process facade (identity role) or the svc_gateway pool."""

    def conn() -> AbstractContextManager[Any]:
        claims = Claims(actor="gateway:detection")
        if hasattr(db, "as_service"):
            return db.as_service("identity", claims)  # type: ignore[no-any-return]
        return scoped(db, claims)

    def sink(subject: str) -> None:
        raise_alert_safely(conn, "not_found_burst", subject=subject)

    return sink
