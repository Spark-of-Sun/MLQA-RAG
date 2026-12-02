"""Ops API (blueprint 4.2 port 8006, 14, 15.8; R-66, R-67, R-68, R-76; task 19.4).

    uvicorn ops.asgi:app --host 127.0.0.1 --port 8006        (`make ops`)

Exposed only on the operator ingress (`ops.<product-domain>`), never through the customer gateway or frontend.

Identity provider (R-66.1). Operators sign in to their own Auth0 tenant (`platform-<env>`, `OPS_AUTH0_DOMAIN`,
`OPS_AUDIENCE`, claims under `OPS_CLAIMS_NAMESPACE`), never the customer tenant: ops refuses to start when
`OPS_AUTH0_DOMAIN` equals `AUTH0_DOMAIN`. Every call needs a passkey-strength token and, unless
`OPS_REQUIRE_DEVICE_CERT=off` with `APP_ENV=local`, a device certificate: the ingress terminates mTLS, strips any
client-sent copy of `OPS_DEVICE_CERT_HEADER` (default `X-Client-Cert-Sha256`) and sets it to the certificate's SHA-256
fingerprint, which must be bound to the operator's account (`ops.operator_accounts.device_cert_sha256`).

Roles (R-66.2) come from `ops.operator_accounts`, not from token claims: `operator_sre`, `operator_support`,
`security_officer`, `key_custodian` and `operator_admin`. An account must be active, background-checked, trained and
reviewed within the last `OPS_REVIEW_MAX_DAYS` days (default 100; R-66.4).

Identity is reached only through its internal HTTP API (`ops.identity_client`, `identity.ops_api`), never imported.

Routes (R-76; all answer 404 while the `operator_plane` flag is off):

    POST /ops/v1/access-requests                       request JIT access {org_id, plane, reason, ticket, ...}
    GET  /ops/v1/access-requests                       ?state=
    POST /ops/v1/access-requests/{id}/approve|deny     infrastructure: a different security_officer or operator_sre
    POST /ops/v1/access-requests/{id}/activate         the requester starts an approved session (state machine)
    POST /ops/v1/access-requests/{id}/revoke
    GET  /ops/v1/orgs                                  metadata without names
    GET  /ops/v1/orgs/{id}                             needs an active control-plane grant (Super Admin approved)
    POST /ops/v1/orgs/{id}/freeze                      security_officer, instant
    POST /ops/v1/orgs/{id}/release                     a security_officer asks, a second operator completes
    POST /ops/v1/recoveries                            owner recovery (governance `owner_recovery`)
    POST /ops/v1/recoveries/{id}/approve
    POST /ops/v1/keyguard/requests                     key_custodian; identity.governance decides who may start
    POST /ops/v1/keyguard/requests/{id}/approve        key_custodian; at least two active custodians must exist
    GET  /ops/v1/audit                                 security_officer: operator grants and holds

Customer side (task 23.6; the customer gateway only, with its service credential and a context token for audience
`ops`; `gateway.clients.ops`):

    GET  /internal/v1/customer/access-requests                          the caller's plane: control or content
    POST /internal/v1/customer/access-requests/{id}/approve|deny|revoke
Prohibitions (R-68.1): there is no route that reads content, signs a customer context token (ops tokens come from
the ops trust root and verify only on identity's ops routes), hands out a database superuser or migration-owner
credential, disables the audit path, releases a hold or destroys keys alone, or lets an operator decide their own
request.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from lmqa_auth.context import ContextClaims, Signer
from lmqa_auth.internal import context_dependency
from lmqa_auth.service_app import BundleVerifier, service_credentials, trust_bundle_path
from lmqa_db import Claims, Database
from lmqa_models.contracts import feature_enabled
from lmqa_models.envfile import merged_env
from lmqa_models.errors import Conflict, Forbidden, NotFound, ServiceError
from lmqa_models.infra import load_infra_settings
from lmqa_models.policy import load_policy
from lmqa_models.settings import ConfigError, load_settings
from ops.identity_client import IdentityClient, OperatorContext, ops_trust_root, publish_ops_bundle
from ops.jit import JitAccess, Operator

log = logging.getLogger("ops.app")

FEATURE = "operator_plane"
PASSKEY_STRENGTHS = frozenset({"passkey", "passkey_mfa"})
KEYGUARD_KINDS = (
    "workspace_unseal",
    "workspace_destroy",
    "org_delete",
    "org_key_destroy",
    "platform_destroy",
)
MIN_KEY_CUSTODIANS = 2  # R-66.3
EXPIRY_INTERVAL_S = 60


class AccessRequest(BaseModel):
    org_id: UUID
    plane: str = Field(pattern="^(infrastructure|control|content)$")
    reason: str = Field(min_length=10, max_length=2000)
    ticket: str = Field(min_length=3, max_length=100)
    workspace_id: UUID | None = None
    hours: float | None = Field(default=None, gt=0, le=24)


class FreezeBody(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)


class RecoveryBody(BaseModel):
    org_id: UUID
    target_id: UUID
    reason_code: str = Field(min_length=2, max_length=60)


class KeyGuardBody(BaseModel):
    org_id: UUID
    kind: str = Field(pattern="^(" + "|".join(KEYGUARD_KINDS) + ")$")
    target_id: UUID
    reason_code: str = Field(min_length=2, max_length=60)
    workspace_id: UUID | None = None


def _on(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"on", "true", "1", "yes"}


def create_app() -> FastAPI:  # noqa: C901, PLR0915 - one route table
    settings = load_settings()
    env = merged_env()
    production = settings.app_env == "production"
    # Ops holds only its own role (svc_ops, KD-1): every statement goes through as_service("ops").
    db = Database(settings, services=("ops",), app_pool=False)
    policy = load_policy()

    domain = env.get("OPS_AUTH0_DOMAIN", "").strip()
    audience = env.get("OPS_AUDIENCE", "").strip()
    namespace = (env.get("OPS_CLAIMS_NAMESPACE") or "https://ops.onekami.site").strip().rstrip("/")
    if domain and domain == env.get("AUTH0_DOMAIN", "").strip():
        raise ConfigError("OPS_AUTH0_DOMAIN must be the operator tenant, never the customer tenant")
    require_cert = _on(env.get("OPS_REQUIRE_DEVICE_CERT"), True) or settings.app_env != "local"
    cert_header = (env.get("OPS_DEVICE_CERT_HEADER") or "X-Client-Cert-Sha256").strip()
    review_days = int(env.get("OPS_REVIEW_MAX_DAYS") or 100)
    jwks = jwt.PyJWKClient(f"https://{domain}/.well-known/jwks.json") if domain else None

    root = ops_trust_root(
        env, kms_provider=load_infra_settings().kms_provider, production=production
    )
    publish_ops_bundle(root, env)
    identity = IdentityClient(Signer(root, "ops"), env)

    @contextmanager
    def conn() -> Iterator[Any]:
        with db.as_service("ops", Claims(actor="ops")) as c:
            yield c

    jit = JitAccess(conn, policy)
    stop = threading.Event()

    def expiry_loop() -> None:
        """R-67.5: an expired session ends on its own (state `expired`, written to the customer's audit)."""
        while not stop.wait(EXPIRY_INTERVAL_S):
            try:
                jit.expire_due()
            except Exception as exc:  # keep the loop; the next tick retries
                log.warning("grant expiry failed: %s", type(exc).__name__)

    def start() -> None:
        db.open()
        threading.Thread(target=expiry_loop, name="ops-grant-expiry", daemon=True).start()

    def shutdown() -> None:
        stop.set()
        identity.close()
        db.close()

    app = FastAPI(
        title="LMQA Ops",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        on_startup=[start],
        on_shutdown=[shutdown],
    )

    @app.middleware("http")
    async def _flag(request: Request, call_next: Any) -> Any:
        if request.url.path != "/v1/health" and not feature_enabled(FEATURE):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return await call_next(request)

    @app.get("/v1/health")
    def health() -> dict[str, str]:
        """Liveness only (R-34); no dependency is checked."""
        return {"status": "ok", "service": "ops"}

    @app.exception_handler(ServiceError)
    async def _err(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    def operator(request: Request) -> Operator:
        header = request.headers.get("authorization", "")
        if not jwks or not audience or not header.lower().startswith("bearer "):
            raise HTTPException(401, "Unauthorized")
        try:
            token = header[7:]
            claims = jwt.decode(
                token,
                jwks.get_signing_key_from_jwt(token).key,
                algorithms=["RS256"],
                audience=audience,
                issuer=f"https://{domain}/",
            )
        except jwt.PyJWTError, ValueError:
            raise HTTPException(401, "Unauthorized") from None
        if claims.get(f"{namespace}/auth_strength") not in PASSKEY_STRENGTHS:
            raise HTTPException(401, "passkey required")
        fingerprint = request.headers.get(cert_header, "").strip().lower().replace(":", "")
        if require_cert and not fingerprint:
            raise HTTPException(401, "device certificate required")
        with conn() as c:
            row = c.execute(
                "select id, roles, device_cert_sha256, background_check_at, training_at, reviewed_at"
                " from ops.operator_accounts where idp_subject = %s and state = 'active' and removed_at is null",
                [claims["sub"]],
            ).fetchone()
        if not row:
            raise HTTPException(403, "not an operator")
        if require_cert and fingerprint not in {f.lower() for f in row["device_cert_sha256"] or []}:
            raise HTTPException(403, "device certificate not registered")
        if not row["background_check_at"] or not row["training_at"]:
            raise HTTPException(403, "operator account is not cleared")
        if not row["reviewed_at"] or datetime.now(UTC).date() - row["reviewed_at"] > timedelta(
            days=review_days
        ):
            raise HTTPException(403, "operator account review is overdue")
        auth_time = claims.get("auth_time")
        step_up_at = (
            datetime.fromtimestamp(int(auth_time), UTC) if isinstance(auth_time, int) else None
        )
        authenticator = claims.get(f"{namespace}/authenticator")
        return Operator(
            str(row["id"]),
            frozenset(row["roles"]),
            authenticator if isinstance(authenticator, str) else None,
            step_up_at,
        )

    Op = Annotated[Operator, Depends(operator)]

    def ctx(op: Operator) -> OperatorContext:
        return OperatorContext(op.id, op.roles, op.authenticator_id, op.step_up_at)

    def need(op: Operator, *roles: str) -> None:
        if not op.roles & set(roles):
            raise Forbidden(f"needs {' or '.join(roles)}")

    # ------------------------------------------------------------------ JIT access (R-67)
    @app.post("/ops/v1/access-requests")
    def request_access(op: Op, body: AccessRequest) -> dict[str, Any]:
        return jit.request(
            op,
            org_id=str(body.org_id),
            plane=body.plane,
            reason=body.reason,
            ticket=body.ticket,
            workspace_id=str(body.workspace_id) if body.workspace_id else None,
            hours=body.hours,
        )

    @app.get("/ops/v1/access-requests")
    def list_access(op: Op, state: str | None = None) -> list[dict[str, Any]]:
        return jit.list(state=state)

    @app.post("/ops/v1/access-requests/{grant_id}/approve")
    def approve_access(op: Op, grant_id: UUID) -> dict[str, Any]:
        return jit.approve_as_operator(op, str(grant_id))

    @app.post("/ops/v1/access-requests/{grant_id}/deny")
    def deny_access(op: Op, grant_id: UUID) -> dict[str, Any]:
        return jit.deny(op, str(grant_id))

    @app.post("/ops/v1/access-requests/{grant_id}/activate")
    def activate_access(op: Op, grant_id: UUID) -> dict[str, Any]:
        return jit.activate(op, str(grant_id))

    @app.post("/ops/v1/access-requests/{grant_id}/revoke")
    def revoke_access(op: Op, grant_id: UUID) -> dict[str, str]:
        jit.revoke(str(grant_id), op.id)
        return {"status": "revoked"}

    # ------------------------------------------------------------------ the customer's decisions (task 23.6)
    # Called only by the customer gateway (`gateway.clients.ops`) with its service credential and a context token
    # for audience `ops`; the customer comes from the verified token (organization, workspace, role, user), never
    # from the request. Plane, organization and workspace are checked in `JitAccess.decide_as_customer`.
    customer = context_dependency(
        BundleVerifier("ops", trust_bundle_path(env)), service_credentials(env)
    )
    Customer = Annotated[ContextClaims, Depends(customer)]

    @app.get("/internal/v1/customer/access-requests")
    def customer_list(c: Customer) -> list[dict[str, Any]]:
        return jit.list_for_customer(org_id=c.org_id, role=c.role, workspace_id=c.workspace_id)

    @app.post("/internal/v1/customer/access-requests/{grant_id}/{action}")
    def customer_decide(c: Customer, grant_id: UUID, action: str) -> dict[str, Any]:
        return jit.decide_as_customer(
            str(grant_id),
            action,
            customer_user_id=c.sub,
            customer_role=c.role,
            customer_org_id=c.org_id,
            customer_workspace_id=c.workspace_id,
        )

    # ------------------------------------------------------------------ organizations and holds (R-76)
    @app.get("/ops/v1/orgs")
    def list_orgs(op: Op) -> list[dict[str, Any]]:
        return identity.orgs(ctx(op))

    @app.get("/ops/v1/orgs/{org_id}")
    def get_org(op: Op, org_id: UUID) -> dict[str, Any]:
        grant = jit.active_grant(op.id, str(org_id), "control")
        if grant is None:
            raise Forbidden(
                "control-plane metadata needs an active grant approved by the Super Admin"
            )
        return identity.org(ctx(op), str(org_id), grant_id=str(grant["id"]))

    @app.post("/ops/v1/orgs/{org_id}/freeze")
    def freeze_org(op: Op, org_id: UUID, body: FreezeBody) -> dict[str, Any]:
        need(op, "security_officer")
        with conn() as c:
            if c.execute(
                "select 1 from ops.security_holds where org_id = %s and released_at is null",
                [org_id],
            ).fetchone():
                raise Conflict("the organization is already held")
            hold = c.execute(
                "insert into ops.security_holds (org_id, reason, created_by) values (%s, %s, %s) returning id",
                [org_id, body.reason, op.id],
            ).fetchone()
            frozen = identity.hold(ctx(op), str(org_id))
            c.execute(
                "update ops.security_holds set workspace_ids = %s::uuid[] where id = %s",
                [frozen.get("workspace_ids", []), hold["id"]],
            )
        return {"hold_id": str(hold["id"]), **frozen}

    @app.post("/ops/v1/orgs/{org_id}/release")
    def release_org(op: Op, org_id: UUID) -> dict[str, Any]:
        with conn() as c:
            hold = c.execute(
                "select * from ops.security_holds where org_id = %s and released_at is null for update",
                [org_id],
            ).fetchone()
            if not hold:
                raise NotFound("no open hold")
            if hold["release_requested_by"] is None:
                need(op, "security_officer")
                c.execute(
                    "update ops.security_holds set release_requested_by = %s, release_requested_at = now()"
                    " where id = %s",
                    [op.id, hold["id"]],
                )
                return {"hold_id": str(hold["id"]), "status": "release_requested"}
            if str(hold["release_requested_by"]) == op.id:
                raise Forbidden("a second operator must complete the release")
            released = identity.release(
                ctx(op),
                str(org_id),
                workspace_ids=[str(w) for w in hold["workspace_ids"] or []],
                requested_by=str(hold["release_requested_by"]),
            )
            c.execute(
                "update ops.security_holds set released_at = now(), released_by = %s where id = %s",
                [op.id, hold["id"]],
            )
        return {"hold_id": str(hold["id"]), **released}

    # ------------------------------------------------------------------ recoveries and KeyGuard (R-76)
    @app.post("/ops/v1/recoveries")
    def start_recovery(op: Op, body: RecoveryBody) -> dict[str, Any]:
        need(op, "operator_support")
        return identity.governance_create(
            ctx(op),
            org_id=str(body.org_id),
            kind="owner_recovery",
            target_id=str(body.target_id),
            reason_code=body.reason_code,
        )

    @app.post("/ops/v1/recoveries/{request_id}/approve")
    def approve_recovery(op: Op, request_id: UUID) -> dict[str, Any]:
        need(op, "security_officer", "operator_support")
        return identity.governance_decide(ctx(op), str(request_id), "approve")

    def custodians_ready() -> None:
        with conn() as c:
            n = c.execute(
                "select count(*) as n from ops.operator_accounts where state = 'active' and removed_at is null"
                " and 'key_custodian' = any(roles) and not ('security_officer' = any(roles))"
            ).fetchone()["n"]
        if n < MIN_KEY_CUSTODIANS:
            raise Forbidden("KeyGuard needs at least two active key custodians")

    @app.post("/ops/v1/keyguard/requests")
    def keyguard_request(op: Op, body: KeyGuardBody) -> dict[str, Any]:
        need(op, "key_custodian")
        custodians_ready()
        return identity.governance_create(
            ctx(op),
            org_id=str(body.org_id),
            kind=body.kind,
            target_id=str(body.target_id),
            reason_code=body.reason_code,
            workspace_id=str(body.workspace_id) if body.workspace_id else None,
        )

    @app.post("/ops/v1/keyguard/requests/{request_id}/{action}")
    def keyguard_decide(op: Op, request_id: UUID, action: str) -> dict[str, Any]:
        if action not in {"approve", "reject"}:
            raise NotFound("Not found")
        need(op, "key_custodian", "security_officer")
        if action == "approve":
            custodians_ready()
        return identity.governance_decide(ctx(op), str(request_id), action)

    # ------------------------------------------------------------------ operator audit (R-67.6, R-76)
    @app.get("/ops/v1/audit")
    def operator_audit(op: Op, limit: int = 200) -> dict[str, Any]:
        need(op, "security_officer")
        limit = max(1, min(limit, 1000))
        with conn() as c:
            holds = c.execute(
                "select id, org_id, created_by, created_at, release_requested_by, release_requested_at,"
                " released_by, released_at, cardinality(workspace_ids) as workspaces"
                " from ops.security_holds order by created_at desc limit %s",
                [limit],
            ).fetchall()
        return {"grants": jit.list(limit=limit), "holds": [dict(h) for h in holds]}

    return app
