"""Hierarchical quotas and noisy-neighbor control (R-64.1, R-64.3, blueprint 13.7, G9.4; closes the Gateway part of
DEV-27).

A question is admitted only if the tenant, its workspace and its organization all have room in their per-minute
windows. The check and the count are one atomic Valkey script across replicas (`ValkeyLimits.admit`), so the admitted
count at each level never exceeds that level's limit, and a refused question is counted at no level.

Limits come from the `quotas` table (`queries_per_minute`, cached for `ttl` seconds) with defaults: the tenant default
is `QUERIES_PER_MINUTE`. The organization is the ceiling: a workspace's effective limit is at most its
organization's, and a tenant's at most its workspace's (R-64.1). Uploads are limited per user. Answer generation is
capped per workspace by a lease semaphore in Valkey (R-64.3).

Fail closed: when Valkey cannot answer, `LimiterUnavailable` propagates and the Gateway answers 503.
`CircuitBreaker` (per-organization, in-process) is unchanged; the provider budget breaker belongs to generation.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from gateway.limits import ValkeyLimits

LEVELS = ("tenant", "workspace", "organization")
DEFAULTS = {"tenant": 20, "workspace": 200, "organization": 1000}  # queries per minute
UPLOADS_PER_MINUTE = 60  # per user, as the MVP in-process limit
GENERATION_CONCURRENCY = 8  # answers generated at once per workspace (assumed; no design value)
GENERATION_LEASE_S = 300.0  # a lease outlives the longest answer; a crashed replica's lease expires


@dataclass
class QuotaDecision:
    allowed: bool
    scope: str | None = None


class QuotaExceeded(Exception):
    """A refusal at `scope`; the Gateway answers 429."""

    def __init__(self, scope: str) -> None:
        super().__init__(scope)
        self.scope = scope


class Quotas:
    def __init__(  # noqa: PLR0913 - every knob is a documented default
        self,
        limits: ValkeyLimits,
        conn_factory: Callable[[], Any],
        *,
        tenant_default: int = DEFAULTS["tenant"],
        ttl: float = 60.0,
        generation_cap: int = GENERATION_CONCURRENCY,
        lease_s: float = GENERATION_LEASE_S,
        lookup: Callable[[str, str, str], int | None] | None = None,
    ) -> None:
        self._limits = limits
        self._conn = conn_factory
        # SERVICE_TRANSPORT=http: `lookup(scope, scope_id, user_id)` reads the configured limit through identity,
        # because the edge gateway has no pool on `quotas` (gateway.transport).
        self._lookup = lookup
        self._defaults = {**DEFAULTS, "tenant": tenant_default}
        self._ttl = ttl
        self._generation_cap = generation_cap
        self._lease_s = lease_s
        self._cache: dict[tuple[str, str], tuple[float, int]] = {}
        self._lock = threading.Lock()

    def _read(self, scope: str, scope_id: str, user_id: str) -> int | None:
        if self._lookup is not None:
            return self._lookup(scope, scope_id, user_id)
        if scope == "tenant_default":
            # The per-tenant limit the Super Admin set on the workspace row (task 23.6, migration 0034).
            column = "tenant_queries_per_minute"
            scope = "workspace"
        else:
            column = "queries_per_minute"
        with self._conn() as conn:
            row = conn.execute(
                f"select {column} as queries_per_minute from quotas where scope = %s and scope_id = %s",  # noqa: S608 - one of two constant columns
                [scope, scope_id],
            ).fetchone()
        return (
            int(row["queries_per_minute"])
            if row and row["queries_per_minute"] is not None
            else None
        )

    def _configured(
        self, scope: str, scope_id: str, user_id: str = "", fallback_id: str = ""
    ) -> int:
        key = (scope, scope_id)
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        configured = self._read(scope, scope_id, user_id or scope_id)
        if configured is None and scope == "tenant" and fallback_id and self._lookup is None:
            try:
                configured = self._read("tenant_default", fallback_id, user_id or scope_id)
            except (
                Exception
            ):  # the column arrives with migration 0034; until then the default applies
                configured = None
        value = configured if configured is not None else self._defaults[scope]
        with self._lock:
            self._cache[key] = (time.monotonic() + self._ttl, value)
        return value

    def effective_limits(self, *, org_id: str, workspace_id: str, user_id: str) -> dict[str, int]:
        """Per-minute limits with the organization as the ceiling (R-64.1). A tenant without its own row gets the
        per-tenant limit of its workspace row (in process; task 23.6), else the default."""
        org = self._configured("organization", org_id, user_id)
        workspace = min(self._configured("workspace", workspace_id, user_id), org)
        tenant = min(self._configured("tenant", user_id, user_id, workspace_id), workspace)
        return {"tenant": tenant, "workspace": workspace, "organization": org}

    def admit_query(
        self, *, org_id: str, workspace_id: str, user_id: str, now_ms: int | None = None
    ) -> QuotaDecision:
        limits = self.effective_limits(org_id=org_id, workspace_id=workspace_id, user_id=user_id)
        ids = {"tenant": user_id, "workspace": workspace_id, "organization": org_id}
        levels = [(f"q:{scope[0]}:{ids[scope]}", limits[scope]) for scope in LEVELS]
        full = self._limits.admit(levels, 60.0, now_ms=now_ms)
        return QuotaDecision(True) if full is None else QuotaDecision(False, LEVELS[full])

    def admit_upload(self, user_id: str, *, now_ms: int | None = None) -> bool:
        return self._limits.admit([(f"up:u:{user_id}", UPLOADS_PER_MINUTE)], now_ms=now_ms) is None

    def _acquire(self, workspace_id: str) -> str:
        token = self._limits.acquire(f"gen:w:{workspace_id}", self._generation_cap, self._lease_s)
        if token is None:
            raise QuotaExceeded("workspace_generation")
        return token

    @contextmanager
    def generation_slot(self, workspace_id: str) -> Iterator[None]:
        """Hold one of the workspace's generation leases while the block runs; `QuotaExceeded` when none is free."""
        token = self._acquire(workspace_id)
        try:
            yield
        finally:
            self._limits.release(f"gen:w:{workspace_id}", token)

    def hold_generation(
        self, workspace_id: str, make_events: Callable[[], Iterator[bytes]]
    ) -> Iterator[bytes]:
        """Take a lease now (so a full workspace is refused before the response starts) and return the events,
        releasing the lease when the stream ends or is closed."""
        token = self._acquire(workspace_id)

        def events() -> Iterator[bytes]:
            try:
                yield from make_events()
            finally:
                self._limits.release(f"gen:w:{workspace_id}", token)

        return events()


class CircuitBreaker:
    def __init__(self, failures: int = 5, cool_down: float = 60.0) -> None:
        self._max = failures
        self._cool = cool_down
        self._state: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        with self._lock:
            count, opened = self._state.get(key, (0, 0.0))
            if count < self._max:
                return True
            if time.monotonic() - opened > self._cool:
                self._state[key] = (self._max - 1, 0.0)  # half-open: one trial
                return True
            return False

    def record(self, key: str, *, ok: bool) -> None:
        with self._lock:
            if ok:
                self._state.pop(key, None)
                return
            count, _ = self._state.get(key, (0, 0.0))
            self._state[key] = (count + 1, time.monotonic())
