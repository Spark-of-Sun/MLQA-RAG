"""`AuditService` over HTTP (task 7.6, `SERVICE_TRANSPORT=http`): the audit deployable's `/internal/v1/audit` routes
(`audit.api`), with the signatures and return values the gateway routes use in-process."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.principal import Principal

BASE = "/internal/v1/audit"


class AuditClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def events(  # noqa: PLR0913 - same signature as AuditService.events
        self,
        p: Principal,
        limit: int = 100,
        before: int | None = None,
        *,
        category: str | None = None,
        action: str | None = None,
        actor: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        q: str | None = None,
    ) -> list[dict[str, Any]]:
        params = {
            "limit": limit,
            "before": before,
            "category": category,
            "action": action,
            "actor": actor,
            "since": since.isoformat() if since is not None else None,
            "until": until.isoformat() if until is not None else None,
            "q": q,
        }  # None values are dropped by ServiceClient.call
        return self._c.call("GET", f"{BASE}/events", p, params=params) or []

    def verify(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", f"{BASE}/verify", p)


class ExportsClient:
    """`audit.exports.ExportService` over HTTP (task 23.6): the audit deployable's `audit.exports_api` routes."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def create(self, p: Principal) -> dict[str, Any]:
        return self._c.call("POST", "/internal/v1/exports", p)

    def get(self, p: Principal, export_id: str) -> dict[str, Any]:
        return self._c.call("GET", f"/internal/v1/exports/{export_id}", p)
