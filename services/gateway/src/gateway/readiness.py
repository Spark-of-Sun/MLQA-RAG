"""Readiness checks (R-34, DEV-39).

`GET /v1/health` is liveness only: it checks nothing and says nothing beyond `{"status": "ok"}` (R-75.3).
`GET /v1/ready` runs the checks below and answers 200 `{"status": "ready"}` or 503 `{"status": "unavailable"}`;
the names of failing dependencies go to the log, never to the anonymous response.

The dependencies whose loss must stop request processing (fail closed):

  postgres  the process's pool (R-34.5)
  valkey    limits, quotas, idempotency and revocation pub/sub (R-34.2, R-64, R-70.2)
  keys      the configured key provider, `KMS_PROVIDER` (OpenBao locally); checked only where a field cipher runs
  qdrant    only while feature `qdrant_vectors` is on (R-34.3); the MVP reads vectors from pgvector

Request-time behavior is the same: the gateway and the answer host map `psycopg.OperationalError`, Valkey
connection errors and key provider errors to 503, and retrieval raises `Unavailable` when Qdrant is down.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from lmqa_models.contracts import feature_enabled
from lmqa_models.infra import load_infra_settings

log = logging.getLogger("gateway.readiness")
Check = Callable[[], object]


def failing(checks: Mapping[str, Check]) -> list[str]:
    """Names of the checks that raised. Each failure is logged by name and exception type only."""
    failed: list[str] = []
    for name, check in checks.items():
        try:
            check()
        except Exception as exc:  # any failure is "not ready" (fail closed)
            log.warning("not ready: %s unavailable (%s)", name, type(exc).__name__)
            failed.append(name)
    return failed


def valkey_check() -> Check:
    """PING as the gateway's ACL user, on a lazily created client with 2 s timeouts."""
    from gateway.limits import gateway_client

    client: list[Any] = []

    def check() -> None:
        if not client:
            client.append(gateway_client())
        if not client[0].ping():
            raise ConnectionError("valkey did not answer PING")

    return check


def key_provider_check() -> Check:
    """The configured provider's `ping` (OpenBao `sys/health`); a provider without one is not probed here, and
    its failures still surface per request as 503."""
    provider: list[Any] = []

    def check() -> None:
        if not provider:
            from lmqa_keys import provider_from_settings

            provider.append(provider_from_settings())
        ping = getattr(provider[0], "ping", None)
        if ping is not None:
            ping()

    return check


def qdrant_check() -> Check:
    url = load_infra_settings().qdrant_url.rstrip("/")

    def check() -> None:
        # The health endpoints need no API key; the gateway holds no Qdrant client (import-linter contract).
        httpx.get(f"{url}/readyz", timeout=3.0).raise_for_status()

    return check


def dependency_checks(ping_db: Check, *, keys: bool) -> dict[str, Check]:
    checks: dict[str, Check] = {"postgres": ping_db, "valkey": valkey_check()}
    if keys:
        checks["keys"] = key_provider_check()
    if feature_enabled("qdrant_vectors"):
        checks["qdrant"] = qdrant_check()
    return checks
