"""The audit deployable's export routes (task 23.6, `SERVICE_TRANSPORT=http`; `gateway.clients.audit.ExportsClient`).
The logic is `audit.exports.ExportService`; the caller comes only from the verified context token (R-1.10).

    POST /internal/v1/exports
    GET  /internal/v1/exports/{export_id}
"""

# No `from __future__ import annotations`: route signatures use the caller's alias `P`, which FastAPI must resolve.

from typing import Any

from fastapi import FastAPI

from audit.exports import ExportService


def register_export_routes(app: FastAPI, exports: ExportService, P: Any) -> None:
    @app.post("/internal/v1/exports", status_code=202)
    def export_create(p: P) -> dict[str, Any]:
        return exports.create(p)

    @app.get("/internal/v1/exports/{export_id}")
    def export_get(p: P, export_id: str) -> dict[str, Any]:
        return exports.get(p, export_id)
