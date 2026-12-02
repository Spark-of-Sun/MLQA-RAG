"""Generation deployable (blueprint 4.2 port 8003, R-83.2, KD-1): data plane, own role `svc_generation`.

    uvicorn generation.asgi:app --host 0.0.0.0 --port 8003

Besides the shared `/v1/health`, `/v1/ready` and `/internal/v1/context` (`lmqa_auth.service_app`), it serves the
caller organization's model chain (`GenerationService.settings_for`, R-50.1; names only, never keys). Drafting over
HTTP (ledger read under RLS, streamed deltas) arrives with task 7.6. Every internal route needs the gateway's service
credential and a context token for audience `generation`.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, FastAPI

from generation.service import GenerationService
from lmqa_auth.context import ContextClaims
from lmqa_auth.service_app import create_service_app
from lmqa_db import StalePrincipalError, connect_router
from lmqa_models.settings import load_settings

SERVICE = "generation"


def create_app() -> FastAPI:
    settings = load_settings()
    router = connect_router(SERVICE, settings)
    generation = GenerationService(settings)
    app, context = create_service_app(
        SERVICE,
        ready=router.ping,
        on_startup=[router.open],
        on_shutdown=[router.close],
        refused=(StalePrincipalError,),
    )

    @app.get("/internal/v1/models")
    def models(claims: Annotated[ContextClaims, Depends(context)]) -> dict[str, Any]:
        org = generation.settings_for(claims.org_id)
        return {
            "models": org.llm_models,
            "configured": generation.client_for(claims.org_id).configured,
        }

    return app
