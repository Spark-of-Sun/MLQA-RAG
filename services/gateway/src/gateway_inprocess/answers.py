"""The answer-flow host: the gateway's query orchestration on the data plane (task 7.6, R-1.10, R-28; DEV-01, DEV-12).

With `SERVICE_TRANSPORT=http` the edge gateway holds only the `svc_gateway` pool (`principal_v` and `audit_append`)
and no content pool. The answer flow (`QueryFlow`, `Conversations`, `SentenceStream`) needs the content pools,
retrieval, generation, the validator and the field cipher, and it orchestrates across services, so it cannot live in
the generation package or the gateway edge (import-linter independence, R-84). This process builds the in-process
`gateway_inprocess.app.Services` (without publishing the trust bundle: the edge gateway owns it) and serves it behind
the internal service shell (`lmqa_auth.service_app`, audience `answers`, port 8008):

    uvicorn gateway_inprocess.answers_asgi:app --host 127.0.0.1 --port 8008

Endpoints (all but `/v1/health`, `/v1/ready` and `/v1/info` need the gateway's service credential and a context
token; the principal comes only from that token and the database, R-1.10):

    POST   /internal/v1/queries                       {question, conversation_id?}  -> QueryFlow.ask
    GET    /internal/v1/queries/{query_id}                                          -> QueryFlow.get (404 if none)
    POST   /internal/v1/queries/admit                 {question}                    -> SentenceStream.admit, 204
    POST   /internal/v1/queries/stream                {question}                    -> admit, then SSE (run)
    GET    /internal/v1/queries/{query_id}/events?after=N                            -> SSE (resume buffer, 404)
    GET    /internal/v1/conversations?limit=                                        -> Conversations.list
    GET    /internal/v1/conversations/{id}                                          -> Conversations.get
    PATCH  /internal/v1/conversations/{id}            {title}                       -> Conversations.rename
    DELETE /internal/v1/conversations/{id}                                          -> Conversations.delete, 204
    GET    /v1/info                                   public, non-secret names only (answer model, reranker)

Quotas and generation leases stay at the edge gateway (Valkey); this host does not resume ingestion jobs (the
ingestion service does). Revocation messages cut this host's streams: its own `RevocationConsumer` (Valkey
pub/sub, PostgreSQL LISTEN and the 10 s status poll, task 7.13). `/v1/ready` checks PostgreSQL, Valkey, the key
provider and, with `qdrant_vectors` on, Qdrant.

Errors cross the wire as `{"detail", "code", "error"}` (`lmqa_auth.rpc.error_body`), so the gateway's client maps
them back to the same `lmqa_models.errors` class, status and message.
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import logging
from typing import Annotated, Any
from uuid import UUID

import psycopg
import valkey
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from gateway.quotas import QuotaExceeded
from gateway_inprocess.app import Services
from gateway_inprocess.remaining import register_retrieval_routes
from lmqa_auth.context import ContextClaims
from lmqa_auth.rpc import error_body, principal_from_context, require_current
from lmqa_auth.service_app import create_service_app
from lmqa_db import StalePrincipalError
from lmqa_keys import KeyProviderError
from lmqa_models import errors
from lmqa_models.principal import Principal
from lmqa_models.settings import ConfigError, load_settings

log = logging.getLogger("gateway.answers")
SERVICE = "answers"
REFUSED = "invalid context token"

# HTTP statuses the service code may raise as an HTTPException -> the ServiceError class the gateway maps back.
_ERROR_BY_STATUS: dict[int, type[errors.ServiceError]] = {
    cls.status: cls
    for cls in (
        errors.BadRequest,
        errors.Forbidden,
        errors.NotFound,
        errors.Conflict,
        errors.TooLarge,
        errors.TooManyRequests,
        errors.Unavailable,
    )
}
_SSE_HEADERS = {
    "Cache-Control": "no-store, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


class AskBody(BaseModel):
    question: str = Field(max_length=4000)
    conversation_id: UUID | None = None


class QuestionBody(BaseModel):
    question: str = Field(max_length=4000)


class RenameBody(BaseModel):
    title: str = Field(max_length=200)


def _envelope(cls: type[errors.ServiceError], detail: str) -> JSONResponse:
    return JSONResponse(error_body(cls(detail)), status_code=cls.status)


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        # The context dependency's 401 stays as it is (the gateway reads it as a refused internal call).
        cls = _ERROR_BY_STATUS.get(exc.status_code)
        if exc.status_code == 401 or cls is None:
            return await http_exception_handler(request, exc)
        return _envelope(cls, str(exc.detail))

    @app.exception_handler(QuotaExceeded)
    async def _quota(_: Request, exc: QuotaExceeded) -> JSONResponse:
        return _envelope(
            errors.TooManyRequests, f"Too many requests ({exc.scope}). Try again in a minute."
        )

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, __: RequestValidationError) -> JSONResponse:
        # The gateway validates the same bodies first; the field details stay out of the internal answer.
        return _envelope(errors.BadRequest, "Invalid request.")

    @app.exception_handler(ConfigError)
    async def _config(_: Request, exc: ConfigError) -> JSONResponse:
        return _envelope(errors.Unavailable, str(exc))

    @app.exception_handler(psycopg.OperationalError)
    async def _db_down(_: Request, exc: psycopg.OperationalError) -> JSONResponse:
        log.error("database unavailable: %s", type(exc).__name__)
        return _envelope(errors.Unavailable, "Database unavailable.")

    @app.exception_handler(KeyProviderError)
    @app.exception_handler(valkey.exceptions.ConnectionError)
    @app.exception_handler(valkey.exceptions.TimeoutError)
    async def _dependency_down(_: Request, exc: Exception) -> JSONResponse:
        # Fail closed (R-34.2, R-34.4): the key provider or Valkey is unreachable.
        log.error("dependency unavailable: %s", type(exc).__name__)
        return _envelope(errors.Unavailable, "Service temporarily unavailable.")


def create_app() -> FastAPI:  # noqa: C901, PLR0915 - one linear wiring of the routes
    settings = load_settings()
    svc = Services(settings, None, publish_trust_bundle=False)

    def startup() -> None:
        svc.db.open()
        svc.production.start()  # revocation consumer: a revoked principal's stream is cut here
        svc.retrieval.warm()  # preloads only the local models the settings select
        if not svc.generation.configured:
            log.warning(
                "no answer model is configured (%s): questions will fail",
                ", ".join(svc.generation.client.missing()),
            )
        if not settings.gemini_api_key:
            log.warning(
                "GEMINI_API_KEY is not set: search (Gemini embeddings) will fail until it is"
            )

    def shutdown() -> None:
        svc.ingestor.shutdown()
        svc.db.close()

    def ready() -> None:
        """PostgreSQL, Valkey, the key provider and (flag on) Qdrant (gateway.readiness, R-34)."""
        if failed := svc.ready():
            raise ConnectionError(f"not ready: {', '.join(failed)}")

    app, context = create_service_app(
        SERVICE,
        ready=ready,
        on_startup=[startup],
        on_shutdown=[shutdown],
        refused=(StalePrincipalError,),
    )
    app.state.services = svc
    _register_error_handlers(app)

    def current_pv(user_id: str) -> int | None:
        with svc.db.scoped(user_id) as scope:
            row = scope.execute("select app_principal_version() as pv").fetchone()
        return None if row is None or row["pv"] is None else int(row["pv"])

    def principal(claims: Annotated[ContextClaims, Depends(context)]) -> Principal:
        """Scope only from the verified token and the database (R-1.10): an active membership with a workspace."""
        p = require_current(principal_from_context(claims), current_pv)
        m = p.membership
        if m is None or not m.active or not m.workspace_id:
            raise HTTPException(401, REFUSED)
        return p

    P = Annotated[Principal, Depends(principal)]
    Claims = Annotated[ContextClaims, Depends(context)]
    register_retrieval_routes(app, svc, P)  # task 23.6: citations and the grants preview

    # ------------------------------------------------------------------ public
    @app.get("/v1/info")
    def info() -> dict[str, Any]:
        """Non-secret names only, for the gateway's `/v1/health` in http mode."""
        configured = svc.generation.configured
        return {
            "llm_configured": configured,
            "model": svc.generation.client.model,
            "reranker": svc.retrieval.reranker.model if svc.retrieval.reranker else None,
            "missing": [] if configured else list(svc.generation.client.missing()),
        }

    # ------------------------------------------------------------------ whole-answer questions
    @app.post("/internal/v1/queries")
    def ask(p: P, body: AskBody) -> dict[str, Any]:
        conversation = str(body.conversation_id) if body.conversation_id else None
        return svc.queries.ask(p, body.question, conversation)

    @app.post("/internal/v1/queries/admit", status_code=204)
    def admit(p: P, body: QuestionBody) -> None:
        svc.production.stream.admit(p, body.question)

    @app.post("/internal/v1/queries/stream")
    def stream(p: P, claims: Claims, body: QuestionBody) -> StreamingResponse:
        # Admitted again here (400, 403, delivery policy) so a refusal is a status before the response starts.
        admitted = svc.production.stream.admit(p, body.question)
        return StreamingResponse(
            svc.production.stream.run(p, admitted, claims.request_id),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    @app.get("/internal/v1/queries/{query_id}/events")
    def resume(p: P, query_id: UUID, after: Annotated[int, Query(ge=0)] = 0) -> StreamingResponse:
        return StreamingResponse(
            svc.production.stream.resume(p, str(query_id), after),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    @app.get("/internal/v1/queries/{query_id}")
    def get_query(p: P, query_id: UUID) -> dict[str, Any]:
        result = svc.queries.get(p, str(query_id))
        if result is None:
            raise errors.NotFound("Not found")
        return result

    # ------------------------------------------------------------------ conversations
    @app.get("/internal/v1/conversations")
    def list_conversations(
        p: P, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> list[dict[str, Any]]:
        return svc.conversations.list(p, limit)

    @app.get("/internal/v1/conversations/{conversation_id}")
    def get_conversation(p: P, conversation_id: UUID) -> dict[str, Any]:
        return svc.conversations.get(p, str(conversation_id))

    @app.patch("/internal/v1/conversations/{conversation_id}")
    def rename_conversation(p: P, conversation_id: UUID, body: RenameBody) -> dict[str, Any]:
        return svc.conversations.rename(p, str(conversation_id), body.title)

    @app.delete("/internal/v1/conversations/{conversation_id}", status_code=204)
    def delete_conversation(p: P, conversation_id: UUID) -> None:
        svc.conversations.delete(p, str(conversation_id))

    return app
