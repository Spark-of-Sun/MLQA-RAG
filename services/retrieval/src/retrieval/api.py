"""Retrieval deployable (blueprint 4.2 port 8002, R-83.2, KD-1): data plane, own role `svc_retrieval`, read-only
Qdrant key.

    uvicorn retrieval.asgi:app --host 0.0.0.0 --port 8002

Serves the shared `/v1/health`, `/v1/ready` (its own database pool) and `/internal/v1/context`
(`lmqa_auth.service_app`). `RetrievalService.retrieve` and `current_chunks` still run inside the gateway: they take
the `lmqa_db.Database` facade and the field cipher, which task 7.6 moves behind this app with the HTTP clients.
"""

from __future__ import annotations

from fastapi import FastAPI

from lmqa_auth.service_app import create_service_app
from lmqa_db import StalePrincipalError, connect_router
from lmqa_models.settings import load_settings

SERVICE = "retrieval"


def create_app() -> FastAPI:
    settings = load_settings()
    router = connect_router(SERVICE, settings)
    app, _ = create_service_app(
        SERVICE,
        ready=router.ping,
        on_startup=[router.open],
        on_shutdown=[router.close],
        refused=(StalePrincipalError,),
    )
    return app
