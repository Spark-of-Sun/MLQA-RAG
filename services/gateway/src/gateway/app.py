"""Gateway HTTP API. Called by the Next.js BFF, which attaches the user's Auth0 access token server-side.

Every /v1 route is guarded by `contracts/authz-matrix.yaml` (blueprint 5.2, 17.1): a role not listed gets 404 so
the route's existence is not revealed; a listed role whose membership is pending or suspended gets 403
`membership_not_active`. The app refuses to start if the routes, the matrix and contracts/openapi/gateway.json drift
apart (G3.6). Paths follow design §15 (DEV-26).
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import psycopg
import valkey
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.utils import is_body_allowed_for_status_code
from pydantic import AliasChoices, BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from gateway import frozen
from gateway import request_id as rid
from gateway.clients.base import bind_request, load_transport
from gateway.detection import NotFoundBursts, db_alert_sink
from gateway.limits import (
    IdempotencyMiddleware,
    IdempotentReplay,
    LimiterUnavailable,
    replay_response,
    reserve,
)
from gateway.production import StepUpRequired, register_production_routes
from gateway.quotas import QuotaExceeded
from gateway.routes.account import me_fields as account_me_fields
from gateway.routes.co_owner import with_co_owner_prompt
from gateway.transport import HttpServices
from gateway.trust import step_up_challenge, step_up_decision
from lmqa_auth import TokenVerifier, Unauthorized
from lmqa_keys import KeyProviderError
from lmqa_models.catalog import enforce_production
from lmqa_models.contracts import (
    authz_matrix,
    feature_enabled,
    features,
    route_rules,
)
from lmqa_models.envfile import ROOT, merged_env
from lmqa_models.errors import ErrorEnvelope, ServiceError, endpoint_label
from lmqa_models.principal import Principal
from lmqa_models.settings import ConfigError, Settings, load_settings
from lmqa_security.redact import redact_text

log = logging.getLogger("gateway")
MATRIX = authz_matrix()
RULES = route_rules()
NOT_FOUND = (
    "Not Found"  # Starlette's body for a path with no route, so a hidden route looks the same (R-2)
)
# Verbose 5xx only: long quoted values in an exception message may be content (question, chunk or answer text).
_QUOTED = re.compile(r"""(['"]).{40,}?\1""", re.DOTALL)
_MESSAGE_MAX = 300


def _safe_message(exc: BaseException) -> str:
    """An exception message fit for a verbose 5xx body: secrets redacted, long quoted values dropped, truncated."""
    text = _QUOTED.sub("'[…]'", redact_text(str(exc)))
    return text if len(text) <= _MESSAGE_MAX else text[:_MESSAGE_MAX] + "…"


class CreateOrg(BaseModel):
    """R-12.1 / DEV-40: name, deployment type and data region are required; `kind` is the MVP name of
    `deployment_type`. The idempotency key comes from this body or the `Idempotency-Key` header."""

    name: str = Field(max_length=200)
    deployment_type: Literal["legal", "medical", "both"] = Field(
        validation_alias=AliasChoices("deployment_type", "kind")
    )
    data_region: Literal["us-east-1", "us-west-2", "eu-west-1", "eu-central-1"]
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)


class JoinAdmin(BaseModel):
    code: str = Field(max_length=200)
    workspace_name: str = Field(max_length=200)


class CodeBody(BaseModel):
    code: str = Field(max_length=200)


class RowReason(BaseModel):
    """Optional body of the Manage Admins and Manage Tenants row actions and removals (task 23.4, R-81.3): a code from
    the fixed list (`identity.lists_api.MEMBERSHIP_REASONS`) goes to audit metadata; the note only to the sealed
    payload (R-60.5)."""

    reason_code: (
        Literal[
            "identity_verified",
            "policy_violation",
            "security_concern",
            "left_organization",
            "role_change",
            "inactive",
            "duplicate_account",
            "user_request",
            "other",
        ]
        | None
    ) = None
    note: str | None = Field(default=None, max_length=1000)


class AdminDecision(RowReason):
    """Optional body of `POST /v1/org/admins/{id}/approve`: the Super Admin declares the identity owner-linked (R-9)."""

    owner_linked: bool = False


class Ask(BaseModel):
    question: str = Field(max_length=4000)
    conversation_id: UUID | None = None


class UploadStart(BaseModel):
    """Step 1 of the presigned upload (R-41.1): what the browser will PUT. Ingestion picks the content type from the
    file type and binds the URL to it, the size and the SHA-256."""

    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    visibility: str | None = Field(default=None, max_length=20)
    title: str | None = Field(default=None, max_length=200)
    share_with: list[str] | None = Field(default=None, max_length=200)


class Rename(BaseModel):
    title: str = Field(max_length=200)


class ProfileUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    job_title: str | None = Field(default=None, max_length=200)
    department: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=60)


ServicesFactory = Callable[[Settings, TokenVerifier | None], Any]


def edge_services(settings: Settings, verifier: TokenVerifier | None) -> HttpServices:
    """The edge deployable's only transport: `SERVICE_TRANSPORT=http` (task 7.6). The in-process composition, which
    builds every service object in this process, is `gateway_inprocess` (the local and answer-host composition
    root); this package never imports it or any service package (import-linter, R-84)."""
    transport = load_transport()
    if not transport.http:
        raise ConfigError(
            "SERVICE_TRANSPORT=inprocess runs every service in one process: start it with "
            "`python -m gateway_inprocess` (or `uvicorn gateway_inprocess.asgi:app`); the gateway edge needs "
            "SERVICE_TRANSPORT=http"
        )
    return HttpServices(settings, verifier, transport)


def create_app(  # noqa: C901, PLR0915 - one linear flow; splitting it is a DEV-33 follow-up
    settings: Settings | None = None,
    *,
    verifier: TokenVerifier | None = None,
    resume_jobs: bool = True,
    check_openapi: bool = True,
    services: ServicesFactory | None = None,
) -> FastAPI:
    """`check_openapi=False` only for tools/export_openapi.py, which regenerates the document being checked.
    `services` builds the service objects the routes call; the default is the HTTP edge (`edge_services`), and
    `gateway_inprocess.app.create_app` passes the in-process composition."""
    settings = settings or load_settings()
    # R-99 (task 21.5): APP_ENV=production refuses to start below a production policy minimum (names only).
    if settings.app_env == "production":
        enforce_production(app_env=settings.app_env)
    # SERVICE_TRANSPORT (task 7.6): `inprocess` (default) runs every service in this process (gateway_inprocess);
    # `http` calls the split deployables with a Context_Token per call and keeps only the svc_gateway pool
    # (gateway.transport).
    svc: Any = (services or edge_services)(settings, verifier)
    log.info("service transport: %s", svc.transport_name)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        svc.start(resume_jobs=resume_jobs)
        yield
        svc.stop()

    app = FastAPI(
        title="LMQA Gateway",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.app_env == "local" else None,
        redoc_url=None,
    )
    app.state.services = svc

    # ------------------------------------------------------------------ errors
    # Every error body is an ErrorEnvelope (R-2.6, R-16.10, R-60.5). Verbose off: exactly `{"detail": ...}` as before.
    # Verbose on: also status, code, endpoint (method and route template) and request_id; 5xx bodies also name the
    # exception type and its redacted message. 4xx bodies never gain extra fields, so a forbidden or out-of-scope id
    # still answers exactly like a missing one (R-2.2, R-2.7, R-16.8).
    verbose = settings.frontend_verbose_errors
    # R-63.1 (task 19.8): an authenticated caller's 404s are counted; a burst raises `not_found_burst`.
    not_found = NotFoundBursts.from_env(merged_env(), db_alert_sink(svc.db))

    def _error(  # noqa: PLR0913 - the envelope fields plus headers and the exception
        request: Request,
        status: int,
        detail: Any,
        *,
        code: str | None = None,
        exc: BaseException | None = None,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> JSONResponse:
        request_id = rid.of(request.state)
        if status == 404:
            # One 404 for everything (R-2.2, R-2.7): a hidden or disabled route, an out-of-scope ID and a missing
            # resource all answer exactly like a path with no route; per-resource wording would tell them apart.
            detail, code = NOT_FOUND, None
            not_found.record(getattr(getattr(request.state, "claims", None), "sub", None))
        # The path as sent, never the matched route template: a hidden route must look like a path with no route.
        envelope = ErrorEnvelope(
            detail, status, code, endpoint_label(request.method, request.url.path), request_id
        )
        body = {**(extra or {}), **envelope.body(verbose)}
        if verbose and exc is not None and status >= 500:
            body["exception"] = {"type": type(exc).__name__, "message": _safe_message(exc)}
        return JSONResponse(
            body, status_code=status, headers={**(headers or {}), rid.HEADER: request_id}
        )

    @app.exception_handler(StepUpRequired)
    async def _step_up(request: Request, exc: StepUpRequired) -> JSONResponse:
        challenge = step_up_challenge(exc.required, exc.max_age)
        if not verbose:
            return challenge
        # Keep the challenge fields and WWW-Authenticate the frontend relies on; add the envelope fields.
        return _error(
            request,
            challenge.status_code,
            "step_up_required",
            code="step_up_required",
            headers={"WWW-Authenticate": challenge.headers["www-authenticate"]},
            extra=json.loads(bytes(challenge.body)),
        )

    @app.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError) -> JSONResponse:
        if exc.status >= 500:
            log.warning("unavailable: %s", exc.message)
        return _error(request, exc.status, exc.message, code=exc.error_code, exc=exc)

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError) -> JSONResponse:
        return _error(request, 503, str(exc), code="config_error", exc=exc)

    @app.exception_handler(psycopg.OperationalError)
    async def _db_down(request: Request, exc: psycopg.OperationalError) -> JSONResponse:
        log.error("database unavailable: %s", type(exc).__name__)
        return _error(request, 503, "Database unavailable.", code="database_unavailable", exc=exc)

    @app.exception_handler(LimiterUnavailable)
    async def _limiter_down(request: Request, exc: LimiterUnavailable) -> JSONResponse:
        # Fail closed: without Valkey no limit, quota or idempotency decision can be made (R-64, R-70.2).
        log.error("rate limiter unavailable: %s", exc)
        return _error(
            request,
            503,
            "Service temporarily unavailable.",
            code="limiter_unavailable",
            exc=exc,
        )

    @app.exception_handler(valkey.exceptions.ConnectionError)
    @app.exception_handler(valkey.exceptions.TimeoutError)
    async def _valkey_down(request: Request, exc: Exception) -> JSONResponse:
        log.error("valkey unavailable: %s", type(exc).__name__)  # fail closed (R-34.2)
        return _error(
            request, 503, "Service temporarily unavailable.", code="valkey_unavailable", exc=exc
        )

    @app.exception_handler(KeyProviderError)
    async def _keys_down(request: Request, exc: KeyProviderError) -> JSONResponse:
        # The key provider (KMS_PROVIDER, OpenBao locally) failed past the key ring's cache: nothing is decrypted
        # or sealed without it (R-34.4).
        log.error("key provider unavailable: %s", type(exc).__name__)
        return _error(
            request, 503, "Service temporarily unavailable.", code="keys_unavailable", exc=exc
        )

    @app.exception_handler(QuotaExceeded)
    async def _quota(request: Request, exc: QuotaExceeded) -> JSONResponse:
        detail = {
            "tenant": "Too many questions. Try again in a minute.",
            "workspace": "Your workspace reached its question limit. Try again in a minute.",
            "organization": "Your organization reached its question limit. Try again in a minute.",
            "workspace_generation": "Too many answers are being written in your workspace. Try again shortly.",
        }.get(exc.scope, "Too many requests. Try again in a minute.")
        return _error(request, 429, detail, code="rate_limited", headers={"Retry-After": "60"})

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        headers = dict(exc.headers or {})
        if not is_body_allowed_for_status_code(exc.status_code):
            return Response(
                status_code=exc.status_code, headers={**headers, rid.HEADER: rid.of(request.state)}
            )
        return _error(request, exc.status_code, exc.detail, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(request, 422, jsonable_encoder(exc.errors()))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # Starlette's ServerErrorMiddleware calls this, logs nothing itself and re-raises, so the server still
        # records the traceback (redacted by lmqa_security.redact).
        return _error(request, 500, "Internal Server Error", code="internal_error", exc=exc)

    @app.exception_handler(IdempotentReplay)
    async def _replay(_: Request, exc: IdempotentReplay) -> Any:
        return replay_response(exc.begun)

    app.add_middleware(IdempotencyMiddleware, store=svc.idempotency)
    # Outermost of ours, so replays and every other response carry the id too.
    app.add_middleware(rid.RequestIdMiddleware)

    # ------------------------------------------------------------------ the route guard
    def guard(request: Request) -> Principal | None:
        route = request.scope.get("route")
        key = (request.method, getattr(route, "path", ""))
        roles = MATRIX.get(key)
        if roles is None or not feature_enabled(RULES[key].feature):
            # A disabled feature's endpoints do not exist (18): same status and body as a path with no route.
            raise HTTPException(404, NOT_FOUND)
        if "public" in roles:
            return None
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})
        token = header[7:].strip()
        try:
            claims = svc.verifier.verify(token)
        except Unauthorized as exc:
            log.info("token rejected: %s", exc)
            raise HTTPException(
                401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"}
            ) from None
        request.state.claims = claims
        p = svc.resolve_principal(token, claims)
        _check_db_claims(claims, p)
        if "authenticated" in roles:
            return p
        m = p.membership
        if m is None or m.role not in roles:
            raise HTTPException(404, NOT_FOUND)
        if not m.active:
            raise HTTPException(403, "membership_not_active")
        if RULES[key].requires_step_up(request.path_params.get("action")):
            _require_step_up(m.role, claims, f"{key[0]} {key[1]}")
        return p

    def _check_db_claims(claims: Any, p: Principal) -> None:
        """The token's `org_id` and role claim against the database (R-20.7, R-22.4); the same uniform 401."""
        try:
            svc.check_token(claims, p)
        except Unauthorized as exc:
            log.info("token rejected: %s", exc)
            raise HTTPException(
                401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"}
            ) from None

    def _require_step_up(role: str, claims: Any, route: str) -> None:
        """Per-role step-up (R-2.5, R-24) from the verified token's `auth_time` and strength only."""
        now = time.time()
        challenge = step_up_decision(
            role,
            claims.auth_strength,
            claims.auth_time,
            policy=svc.production.step_up,
            now=now,
            max_age=svc.policy.step_up_max_age,
        )
        if challenge is not None:
            # Facts only, never token values beyond the strength name: why the challenge was sent.
            auth_time = (
                "missing" if claims.auth_time is None else f"age={int(now - claims.auth_time)}s"
            )
            log.info(
                "step-up required: route=%s role=%s required=%s token_strength=%s auth_time=%s limit=%ds",
                route,
                role,
                challenge.required,
                claims.auth_strength,
                auth_time,
                challenge.max_age,
            )
            raise StepUpRequired(challenge.max_age, challenge.required)

    def principal(p: Annotated[Principal | None, Depends(guard)]) -> Principal:
        assert p is not None
        return p

    P = Annotated[Principal, Depends(principal)]

    def client_ip(request: Request) -> str:
        host = request.client.host if request.client else "unknown"
        forwarded = request.headers.get("x-forwarded-for", "")
        if host in {"127.0.0.1", "::1"} and forwarded:  # only the local BFF may name the client
            return forwarded.split(",")[0].strip()
        return host

    # Every path operation runs the guard (FastAPI caches it per request, so `P` reuses the result).
    app.router.dependencies.append(Depends(guard))

    async def idempotency(request: Request, p: Annotated[Principal | None, Depends(guard)]) -> None:
        """`Idempotency-Key` on a state-changing call, scoped to the authenticated principal (R-70.2)."""
        if p is not None:
            await reserve(request.scope, request.body, svc.idempotency, p.user_id)

    app.router.dependencies.append(Depends(idempotency))

    async def bind(request: Request, p: Annotated[Principal | None, Depends(guard)]) -> None:
        """Bind the principal and the token's strength for the HTTP clients (gateway.clients.base). Async on
        purpose: it runs in the request's task, so the endpoint's threadpool call and a streamed body see it."""
        claims = getattr(request.state, "claims", None)
        bind_request(p, getattr(claims, "auth_strength", None))

    app.router.dependencies.append(Depends(bind))

    # ------------------------------------------------------------------ health, readiness and me
    @app.get("/v1/health")
    def health() -> dict[str, str]:
        """Liveness only (R-75.3, DEV-39): no dependency is checked and nothing else is said."""
        return {"status": "ok"}

    @app.get("/v1/ready", response_model=None)
    def ready() -> dict[str, str] | JSONResponse:
        """Readiness (R-34): PostgreSQL, Valkey, the key provider and (flag on) Qdrant; see gateway.readiness.
        Which dependency failed goes to the log only."""
        if svc.ready():
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ready"}

    @app.get("/v1/site")
    def site() -> dict[str, bool]:
        # The public website has no signed-in user to read /v1/me from; it reads this flag (frozen, DEV-21).
        return {"public_site": feature_enabled("public_site")}

    @app.get("/v1/me")
    def me(p: P, request: Request) -> dict[str, Any]:
        # Enabled feature flags let the UI hide screens whose routes answer 404 (convenience, not control).
        # Task 23.3: auth_strength, has_backup_authenticator and capabilities (gateway.routes.account).
        # Task 23.2: capabilities.designate_co_owner for the Super Admin (gateway.routes.co_owner, R-15.5).
        return with_co_owner_prompt(
            svc,
            p,
            {
                **svc.identity.me(p),
                **account_me_fields(svc, p, request),
                "features": sorted(n for n, on in features().items() if on),
            },
        )

    @app.get("/v1/profile")
    def profile(p: P) -> dict[str, Any]:
        return svc.identity.profile(p)

    @app.patch("/v1/profile")
    def update_profile(p: P, body: ProfileUpdate) -> dict[str, Any]:
        return svc.identity.update_profile(p, body.model_dump(exclude_unset=True))

    # ------------------------------------------------------------------ onboarding (blueprint 7)
    @app.post("/v1/onboarding/organization", status_code=201)
    def create_org(p: P, body: CreateOrg, request: Request) -> dict[str, Any]:
        key = body.idempotency_key or request.headers.get("idempotency-key") or ""
        return svc.identity.create_organization(
            p, body.name, body.deployment_type, body.data_region, key
        )

    @app.post("/v1/onboarding/join-admin", status_code=201)
    def join_admin(p: P, body: JoinAdmin, request: Request) -> dict[str, Any]:
        return svc.identity.join_admin(p, client_ip(request), body.code, body.workspace_name)

    @app.post("/v1/onboarding/join-tenant/preview")
    def preview_tenant(p: P, body: CodeBody, request: Request) -> dict[str, Any]:
        return svc.identity.preview_tenant(p, client_ip(request), body.code)

    @app.post("/v1/onboarding/join-tenant", status_code=201)
    def join_tenant(p: P, body: CodeBody, request: Request) -> dict[str, Any]:
        return svc.identity.join_tenant(p, client_ip(request), body.code)

    @app.delete("/v1/onboarding/request", status_code=204)
    def withdraw(p: P) -> None:
        svc.identity.withdraw(p)

    # ------------------------------------------------------------------ Super Admin
    @app.get("/v1/org/admins")
    def list_admins(p: P) -> list[dict[str, Any]]:
        return frozen.admin_rows(svc.identity.list_admins(p))

    @app.post("/v1/org/admins/{membership_id}/{action}")
    def decide_admin(
        p: P, membership_id: UUID, action: str, body: AdminDecision | None = None
    ) -> dict[str, Any]:
        if action == "remove":  # §15.4: removal is DELETE /v1/org/admins/{id} (step-up)
            raise HTTPException(404, NOT_FOUND)
        b = body or AdminDecision()
        return svc.identity.decide_admin(
            p,
            str(membership_id),
            action,
            owner_linked=b.owner_linked,
            reason_code=b.reason_code,
            note=b.note,
        )

    @app.delete("/v1/org/admins/{membership_id}")
    def remove_admin(p: P, membership_id: UUID, body: RowReason | None = None) -> dict[str, Any]:
        b = body or RowReason()
        return svc.identity.decide_admin(
            p, str(membership_id), "remove", reason_code=b.reason_code, note=b.note
        )

    @app.get("/v1/org/code")
    def org_code(p: P) -> dict[str, Any] | None:
        return svc.identity.code_info(p, "org")

    # §15.4 names generate and rotate separately; both revoke any live code and return a new one, shown once.
    @app.post("/v1/org/code", status_code=201)
    def generate_org_code(p: P) -> dict[str, Any]:
        return svc.identity.generate_code(p, "org")

    @app.post("/v1/org/code/rotate", status_code=201)
    def rotate_org_code(p: P) -> dict[str, Any]:
        return svc.identity.generate_code(p, "org")

    # ------------------------------------------------------------------ Admin
    @app.get("/v1/workspace/tenants")
    def list_members(p: P) -> list[dict[str, Any]]:
        return frozen.member_rows(svc.identity.list_members(p))

    @app.post("/v1/workspace/tenants/{membership_id}/{action}")
    def decide_member(
        p: P, membership_id: UUID, action: str, body: RowReason | None = None
    ) -> dict[str, Any]:
        if action == "remove":  # §15.6: removal is DELETE /v1/workspace/tenants/{id} (step-up)
            raise HTTPException(404, NOT_FOUND)
        b = body or RowReason()
        return svc.identity.decide_member(
            p, str(membership_id), action, reason_code=b.reason_code, note=b.note
        )

    @app.delete("/v1/workspace/tenants/{membership_id}")
    def remove_member(p: P, membership_id: UUID, body: RowReason | None = None) -> dict[str, Any]:
        b = body or RowReason()
        return svc.identity.decide_member(
            p, str(membership_id), "remove", reason_code=b.reason_code, note=b.note
        )

    @app.get("/v1/workspace/code")
    def admin_code(p: P) -> dict[str, Any] | None:
        return svc.identity.code_info(p, "admin")

    @app.post("/v1/workspace/code", status_code=201)
    def generate_admin_code(p: P) -> dict[str, Any]:
        return svc.identity.generate_code(p, "admin")

    @app.post("/v1/workspace/code/rotate", status_code=201)
    def rotate_admin_code(p: P) -> dict[str, Any]:
        return svc.identity.generate_code(p, "admin")

    # ------------------------------------------------------------------ documents
    @app.get("/v1/documents")
    def list_documents(p: P) -> list[dict[str, Any]]:
        return svc.documents.list(p)

    @app.post("/v1/documents", status_code=201)
    def upload(
        p: P,
        file: Annotated[UploadFile, File()],
        visibility: Annotated[str | None, Form()] = None,
        title: Annotated[str | None, Form(max_length=200)] = None,
        share_with: Annotated[list[str] | None, Form()] = None,
    ) -> dict[str, Any]:
        if feature_enabled("object_store"):
            # Uploads are presigned and owned by ingestion (R-41.11, DEV-22): the one-step route no longer exists.
            raise HTTPException(404, NOT_FOUND)
        if not svc.quotas.admit_upload(p.user_id):
            raise HTTPException(429, "Too many uploads. Try again in a minute.")
        data = file.file.read(settings.upload_max_mb * 1024 * 1024 + 1)
        return svc.documents.upload(
            p, file.filename or "upload", data, visibility, title, share_with
        )

    @app.post("/v1/documents/uploads", status_code=201)
    def start_upload(p: P, body: UploadStart) -> dict[str, Any]:
        # The gateway authorizes and routes; ingestion validates, creates the row and presigns (R-41.11, DEV-22).
        if not svc.quotas.admit_upload(p.user_id):
            raise HTTPException(429, "Too many uploads. Try again in a minute.")
        return svc.documents.start_upload(
            p, body.filename, body.size, body.sha256, body.visibility, body.title, body.share_with
        )

    @app.post("/v1/documents/{doc_id}/complete")
    def complete_upload(p: P, doc_id: UUID) -> dict[str, Any]:
        return svc.documents.complete_upload(p, str(doc_id))

    @app.get("/v1/documents/{doc_id}")
    def get_document(p: P, doc_id: UUID) -> dict[str, Any]:
        return svc.documents.get(p, str(doc_id))

    @app.delete("/v1/documents/{doc_id}", status_code=204)
    def delete_document(p: P, doc_id: UUID) -> None:
        svc.documents.delete(p, str(doc_id))

    # ------------------------------------------------------------------ questions and chats
    @app.post("/v1/query")
    def ask(p: P, body: Ask) -> dict[str, Any]:
        m = p.membership
        assert m is not None and m.workspace_id is not None  # matrix: admin and tenant only
        if feature_enabled("sentence_streaming"):
            # Stage 7 delivery (KD-7, R-48.1, R-48.2): answers are sentence-gated on /v1/query/stream, and a
            # `regenerate` workspace's buffered answers go through the same gate there. No whole-answer path remains.
            raise HTTPException(409, "Answers are delivered on /v1/query/stream.")
        decision = svc.quotas.admit_query(
            org_id=m.org_id, workspace_id=m.workspace_id, user_id=p.user_id
        )
        if not decision.allowed:
            raise QuotaExceeded(decision.scope or "tenant")
        conversation = str(body.conversation_id) if body.conversation_id else None
        with svc.quotas.generation_slot(m.workspace_id):
            return svc.queries.ask(p, body.question, conversation)

    @app.get("/v1/query/{query_id}")
    def get_query(p: P, query_id: UUID) -> dict[str, Any]:
        result = svc.queries.get(p, str(query_id))
        if result is None:
            raise HTTPException(404, NOT_FOUND)
        return result

    @app.get("/v1/conversations")
    def list_conversations(
        p: P, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> list[dict[str, Any]]:
        return svc.conversations.list(p, limit)

    @app.get("/v1/conversations/{conversation_id}")
    def get_conversation(p: P, conversation_id: UUID) -> dict[str, Any]:
        return svc.conversations.get(p, str(conversation_id))

    @app.patch("/v1/conversations/{conversation_id}")
    def rename_conversation(p: P, conversation_id: UUID, body: Rename) -> dict[str, Any]:
        return svc.conversations.rename(p, str(conversation_id), body.title)

    @app.delete("/v1/conversations/{conversation_id}", status_code=204)
    def delete_conversation(p: P, conversation_id: UUID) -> None:
        svc.conversations.delete(p, str(conversation_id))

    # ------------------------------------------------------------------ audit
    # §15.4 / §15.6 / §15.7: one route per audience. The audit service scopes content by the caller's role; the
    # matrix lets each role reach only its own route, so the content of each route is that of its audience.
    def audit_filters(  # noqa: PLR0913, PLR0917 - the query parameters of the audit routes
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        before: Annotated[int | None, Query(ge=1)] = None,
        category: Annotated[str | None, Query(max_length=40)] = None,
        action: Annotated[str | None, Query(max_length=80)] = None,
        actor: Annotated[str | None, Query(max_length=40)] = None,
        since: Annotated[datetime | None, Query()] = None,
        until: Annotated[datetime | None, Query()] = None,
        q: Annotated[str | None, Query(max_length=100)] = None,
    ) -> dict[str, Any]:
        return {
            "limit": limit,
            "before": before,
            "category": category,
            "action": action,
            "actor": actor,
            "since": since,
            "until": until,
            "q": q,
        }

    AuditFilters = Annotated[dict[str, Any], Depends(audit_filters)]

    def _audit(p: Principal, f: dict[str, Any]) -> list[dict[str, Any]]:
        f = dict(f)
        return svc.audit.events(p, f.pop("limit"), f.pop("before"), **f)

    @app.get("/v1/org/audit")
    def org_audit(p: P, f: AuditFilters) -> list[dict[str, Any]]:
        return _audit(p, f)

    @app.get("/v1/workspace/audit")
    def workspace_audit(p: P, f: AuditFilters) -> list[dict[str, Any]]:
        return _audit(p, f)

    @app.get("/v1/audit/me")
    def my_audit(p: P, f: AuditFilters) -> list[dict[str, Any]]:
        # A tenant's scope is already their own trail; an admin's is the workspace, so it is narrowed to their acts.
        if p.membership is not None and p.membership.role == "admin":
            f = {**f, "actor": "me"}
        return _audit(p, f)

    @app.get("/v1/audit/verify")
    def audit_verify(p: P) -> dict[str, Any]:
        return svc.audit.verify(p)

    register_production_routes(app, svc, P)
    _check_matrix_drift(app, check_openapi=check_openapi)
    return app


def _check_matrix_drift(app: FastAPI, *, check_openapi: bool = True) -> None:
    """Refuse to start when the routes in code, contracts/authz-matrix.yaml and contracts/openapi/gateway.json
    disagree (R-2.3, G3.6). The CI build check (R-2.4) is the export --check in tools/export_openapi.py."""
    in_code = {
        (method, r.path)
        for r in app.routes
        if isinstance(r, APIRoute) and r.path.startswith("/v1")
        for method in r.methods
    }
    in_matrix = set(MATRIX)
    if in_code != in_matrix:
        missing = sorted(in_code - in_matrix)
        extra = sorted(in_matrix - in_code)
        raise RuntimeError(
            f"authz-matrix drift: routes without a matrix entry {missing}; matrix entries without a route {extra}"
        )
    in_openapi = _openapi_routes() if check_openapi else None
    if in_openapi is not None and in_code != in_openapi:
        missing = sorted(in_code - in_openapi)
        extra = sorted(in_openapi - in_code)
        raise RuntimeError(
            f"openapi drift: routes missing from {OPENAPI.name} {missing}; documented routes without code {extra}"
            " (run make contracts)"
        )


OPENAPI = ROOT / "contracts" / "openapi" / "gateway.json"
_HTTP_METHODS = {"get", "put", "post", "delete", "patch", "head", "options", "trace"}


def _openapi_routes() -> set[tuple[str, str]] | None:
    """(METHOD, path) pairs of the committed gateway OpenAPI document; None when the file is absent (an image that
    ships without contracts/openapi still checks the matrix)."""
    if not OPENAPI.is_file():
        return None
    paths = json.loads(OPENAPI.read_text(encoding="utf-8")).get("paths", {})
    return {
        (method.upper(), path)
        for path, ops in paths.items()
        if path.startswith("/v1")
        for method in ops
        if method in _HTTP_METHODS
    }
