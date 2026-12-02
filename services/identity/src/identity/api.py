"""Identity deployable (blueprint 4.2 port 8005, R-83.2, KD-1): control plane, own role `svc_identity`.

    uvicorn identity.asgi:app --host 0.0.0.0 --port 8005

Besides the shared `/v1/health`, `/v1/ready` and `/internal/v1/context` (`lmqa_auth.service_app`), it hosts the real
`IdentityService`, `GovernanceService` and `ScopeAdmin` for the gateway's HTTP clients (`gateway.clients.identity`,
task 7.6, `SERVICE_TRANSPORT=http`). Every internal route needs the gateway's service credential and a context token
for audience `identity`.

Scope comes only from the verified token and the database (R-1.10): the caller is rebuilt from the database by the
token's signed `auth0_sub` claim (`IdentityService.lookup`), its user id must equal the token's `sub` (when set) and,
for a scoped token, its membership must match the token's organization, workspace, role and principal version;
otherwise 401. Request bodies carry request data only (names, codes, the client IP), never a principal or a scope.
The governance actor's `authenticator_id` and `step_up_at` come from the signed claim `actor`; the login email and
name from the signed claims `email` and `name`.

Principal and login
    GET    /internal/v1/principal-version                  {"pv"} for the token's user (stale token: 401)
    POST   /internal/v1/principal/resolve                  resolve(auth0_sub, email, name), with contact fields
    GET    /internal/v1/principal/known-email              {"known": bool}
    GET    /internal/v1/quotas/{scope}/{scope_id}          {"queries_per_minute": int | null}; id must be the token's
    POST   /internal/v1/alerts/role-mismatch               {"role_claim"}: 204, alert row `token_role_mismatch`
Profile
    GET    /internal/v1/profile
    PATCH  /internal/v1/profile                            {name?, job_title?, department?, phone?}
Onboarding
    POST   /internal/v1/onboarding/organization            {name, deployment_type, data_region, idempotency_key}
    POST   /internal/v1/onboarding/join-admin              {ip, code, workspace_name}
    POST   /internal/v1/onboarding/preview-tenant          {ip, code}
    POST   /internal/v1/onboarding/join-tenant             {ip, code}
    DELETE /internal/v1/onboarding/request                 204
Super Admin and admin
    GET    /internal/v1/org/admins
    POST   /internal/v1/org/admins/{membership_id}/{action}        {owner_linked}
    GET    /internal/v1/codes/{kind}                       kind org | admin
    POST   /internal/v1/codes/{kind}
    GET    /internal/v1/workspace/members
    POST   /internal/v1/workspace/members/{membership_id}/{action}
Governance (6.7)
    GET    /internal/v1/governance
    GET    /internal/v1/governance/{request_id}
    POST   /internal/v1/governance                         {kind, target_id, reason_code, workspace_id?}
    POST   /internal/v1/governance/{request_id}/{action}   approve | reject | cancel | veto
Operator plane (19.4): caller `ops` with an ops-root token only, see `identity.ops_api`
    GET    /internal/v1/ops/orgs, /internal/v1/ops/orgs/{org_id}
    POST   /internal/v1/ops/orgs/{org_id}/hold, /internal/v1/ops/orgs/{org_id}/release
    POST   /internal/v1/ops/governance, /internal/v1/ops/governance/{request_id}/{action}
Matters, grants, walls, emergency access, break-glass, reviews (5.4 to 5.8)
    GET    /internal/v1/scope/matters
    POST   /internal/v1/scope/matters                      {label, kind}
    POST   /internal/v1/scope/matters/{matter_id}/grants   {user_id, max_tier, expires_at?}
    DELETE /internal/v1/scope/matters/{matter_id}/grants/{user_id}  204
    POST   /internal/v1/scope/matters/{matter_id}/walls    {user_id, reason_code}
    POST   /internal/v1/scope/emergency                    {matter_id, reason_code, note}
    DELETE /internal/v1/scope/emergency/{exception_id}     204
    POST   /internal/v1/scope/break-glass                  {reason}; step_up_at from the signed `actor` claim
    DELETE /internal/v1/scope/break-glass/{session_id}     204
    GET    /internal/v1/scope/reviews
    POST   /internal/v1/scope/reviews/{task_id}/close      {outcome}: 204

Errors answer `lmqa_auth.rpc.error_body` (`{"detail", "code", "error"}`), which the gateway maps back to the same
`ServiceError`; a key provider, Valkey or database outage answers 503 `Unavailable` (fail closed).
"""

# No `from __future__ import annotations`: route signatures use local aliases (`Ctx`, `Who`) FastAPI must resolve.

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Any

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from identity.account_api import AccountService, account_router
from identity.auth0_mgmt import management_from_env
from identity.co_owner_api import register_co_owner_routes
from identity.code_limits import LimiterUnavailable
from identity.governance import Actor, GovernanceService
from identity.lifecycle import Notifier, co_owner_set_effect, successor_transfer_effect
from identity.lists_api import lists_router
from identity.ops_api import register_ops_routes
from identity.org_api import OrgAdmin, org_router
from identity.quotas_api import quotas_policy_router
from identity.scope_admin import ScopeAdmin
from identity.service import IdentityService
from lmqa_auth.context import ContextClaims
from lmqa_auth.rpc import AUTH0_SUB_CLAIM, UNSCOPED_ROLE, error_body, principal_to_wire
from lmqa_auth.service_app import create_service_app
from lmqa_db import Claims, Database, StalePrincipalError, connect_router, scoped_context
from lmqa_keys import KeyProviderError, field_cipher_from_settings
from lmqa_models.envfile import merged_env
from lmqa_models.errors import NotFound, Unavailable
from lmqa_models.policy import load_policy
from lmqa_models.principal import Principal
from lmqa_models.settings import ConfigError, load_settings

SERVICE = "identity"
ROLE_MISMATCH_RULE = "token_role_mismatch"  # as gateway.token_checks
QUOTA_SCOPES = ("organization", "workspace", "tenant")
CODE_KINDS = ("org", "admin")
ACTOR_CLAIM = "actor"

log = logging.getLogger("identity.api")


# ---------------------------------------------------------------------------------------------------- bodies
class ProfileBody(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    job_title: str | None = Field(default=None, max_length=200)
    department: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=60)


class CreateOrgBody(BaseModel):
    name: str
    deployment_type: str
    data_region: str
    idempotency_key: str = ""


class JoinAdminBody(BaseModel):
    ip: str
    code: str
    workspace_name: str


class CodeBody(BaseModel):
    ip: str
    code: str


class AdminDecisionBody(BaseModel):
    owner_linked: bool = False
    reason_code: str | None = Field(default=None, max_length=60)
    note: str | None = Field(default=None, max_length=1000)


class RoleMismatchBody(BaseModel):
    role_claim: str = Field(max_length=100)


class GovernanceBody(BaseModel):
    kind: str = Field(max_length=40)
    target_id: str
    reason_code: str = Field(max_length=60)
    workspace_id: str | None = None


class MatterBody(BaseModel):
    label: str
    kind: str


class GrantBody(BaseModel):
    user_id: str
    max_tier: int
    expires_at: datetime | None = None


class WallBody(BaseModel):
    user_id: str
    reason_code: str


class EmergencyBody(BaseModel):
    matter_id: str
    reason_code: str
    note: str = ""


class BreakGlassBody(BaseModel):
    reason: str


class ReviewBody(BaseModel):
    outcome: str


# ---------------------------------------------------------------------------------------------------- scope
def _refuse() -> HTTPException:
    return HTTPException(401, "invalid context token")


def caller_from(claims: ContextClaims, lookup: Callable[[str], Principal | None]) -> Principal:
    """The caller rebuilt from the database by the token's `auth0_sub`, consistent with the token (R-1.10)."""
    sub = claims.extra.get(AUTH0_SUB_CLAIM)
    if not isinstance(sub, str) or not sub:
        raise _refuse()
    p = lookup(sub)
    if p is None:
        raise _refuse()
    return check_caller(claims, p)


def check_caller(claims: ContextClaims, p: Principal) -> Principal:
    """401 unless `p` is the token's user and, for a scoped token, holds the token's membership."""
    if claims.sub and claims.sub != p.user_id:
        raise _refuse()
    if claims.role == UNSCOPED_ROLE:
        return p
    m = p.membership
    if m is None or (m.org_id, m.workspace_id, m.role, m.principal_version) != (
        claims.org_id,
        claims.workspace_id,
        claims.role,
        claims.pv,
    ):
        raise _refuse()
    return p


def _parse_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _refuse()
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise _refuse() from None


def actor_proof(claims: ContextClaims) -> tuple[str | None, datetime | None]:
    """`authenticator_id` and `step_up_at` from the signed `actor` claim (the gateway reads them from the verified
    Auth0 token); absent means no step-up proof."""
    data = claims.extra.get(ACTOR_CLAIM) or {}
    if not isinstance(data, Mapping):
        raise _refuse()
    authenticator = data.get("authenticator_id")
    if authenticator is not None and not isinstance(authenticator, str):
        raise _refuse()
    return authenticator, _parse_time(data.get("step_up_at"))


def governance_actor(p: Principal, claims: ContextClaims) -> Actor:
    """As `gateway.production._actor`: roles from the database principal, step-up proof from the token."""
    roles = {p.role} if p.role else set()
    if p.membership and p.membership.role == "super_admin":
        roles.add("super_admin")
    authenticator, step_up_at = actor_proof(claims)
    return Actor(
        id=p.user_id,
        kind="user",
        roles=frozenset(roles),
        authenticator_id=authenticator,
        step_up_at=step_up_at,
    )


def quota_scope_matches(claims: ContextClaims, scope: str, scope_id: str) -> bool:
    expected = {
        "organization": claims.org_id,
        "workspace": claims.workspace_id,
        "tenant": claims.sub,
    }.get(scope)
    return bool(expected) and expected == scope_id


# ---------------------------------------------------------------------------------------------------- app
def create_app() -> FastAPI:  # noqa: C901, PLR0915 - one route table
    settings = load_settings()
    router = connect_router(SERVICE, settings)
    # The identity role only: no lmqa_app pool and no other service's role in this deployable (KD-1).
    db = Database(settings, services=(SERVICE,), app_pool=False)
    keys = field_cipher_from_settings()
    identity = IdentityService(settings, db, keys, management_from_env(merged_env()))
    keys.set_provisioner(identity.ensure_keys)
    policy = load_policy()

    @contextmanager
    def conn_factory() -> Iterator[Any]:
        with db.as_service(SERVICE, Claims(actor="identity:api")) as conn:
            yield conn

    governance = GovernanceService(
        conn_factory,
        policy,
        {
            "wall_lift": ScopeAdmin.lift_wall_effect,
            "private_read_enable": ScopeAdmin.private_read_enable_effect,
            "successor_transfer": successor_transfer_effect,
            "co_owner_set": co_owner_set_effect,
        },
    )
    scope = ScopeAdmin(conn_factory, policy, Notifier.enqueue)

    def ready() -> None:
        router.ping()
        db.service(SERVICE).ping()

    app, context = create_service_app(
        SERVICE,
        ready=ready,
        on_startup=[router.open, db.open],
        on_shutdown=[router.close, db.close],
        refused=(StalePrincipalError,),
    )
    app.state.identity = identity
    register_ops_routes(app, conn=conn_factory, governance=governance, env=merged_env())
    register_co_owner_routes(  # task 23.2
        app,
        context=context,
        identity=identity,
        governance=governance,
        conn=conn_factory,
        policy=policy,
    )

    def _unavailable(message: str) -> JSONResponse:
        return JSONResponse(error_body(Unavailable(message)), status_code=503)

    @app.exception_handler(LimiterUnavailable)
    async def _limiter_down(_: Request, __: LimiterUnavailable) -> JSONResponse:
        log.error("rate limiter unavailable")
        return _unavailable("The code check is unavailable. Try again shortly.")

    @app.exception_handler(KeyProviderError)
    async def _keys_down(_: Request, exc: KeyProviderError) -> JSONResponse:
        log.error("key provider unavailable: %s", type(exc).__name__)
        return _unavailable("The key service is unavailable.")

    @app.exception_handler(psycopg.OperationalError)
    async def _db_down(_: Request, exc: psycopg.OperationalError) -> JSONResponse:
        log.error("database unavailable: %s", type(exc).__name__)
        return _unavailable("Database unavailable.")

    @app.exception_handler(ConfigError)
    async def _config(_: Request, exc: ConfigError) -> JSONResponse:
        return _unavailable(str(exc))

    Ctx = Annotated[ContextClaims, Depends(context)]

    def caller(claims: Ctx) -> Principal:
        return caller_from(claims, identity.lookup)

    Who = Annotated[Principal, Depends(caller)]
    app.include_router(lists_router(conn_factory, caller))  # task 23.4: identity.lists_api
    account = AccountService(conn_factory, management_from_env(merged_env()))
    app.include_router(account_router(caller, account))  # task 23.3: identity.account_api
    app.include_router(org_router(OrgAdmin(identity), caller))  # task 23.1: identity.org_api
    app.include_router(
        quotas_policy_router(conn_factory, caller)
    )  # task 23.6: identity.quotas_api, policy_api

    def org_of(p: Principal) -> str:
        if p.membership is None:
            raise NotFound("Not found")
        return p.membership.org_id

    # ------------------------------------------------------------------ principal and login
    @app.get("/internal/v1/principal-version")
    def principal_version(claims: Ctx) -> dict[str, int]:
        """The caller's current principal version (`app_principal_version()`); a stale token is refused 401."""
        with scoped_context(router, claims) as conn:
            row = conn.execute("select app_principal_version() as pv").fetchone()
        return {"pv": int(row["pv"]) if row and row["pv"] is not None else 0}

    @app.post("/internal/v1/principal/resolve")
    def resolve(claims: Ctx) -> dict[str, Any]:
        sub = claims.extra.get(AUTH0_SUB_CLAIM)
        if not isinstance(sub, str) or not sub:
            raise _refuse()
        email, name = claims.extra.get("email"), claims.extra.get("name")
        p = identity.resolve(
            sub,
            email if isinstance(email, str) else None,
            name if isinstance(name, str) else None,
        )
        return principal_to_wire(check_caller(claims, p), contact=True)

    @app.get("/internal/v1/principal/known-email")
    def known_email(claims: Ctx) -> dict[str, bool]:
        sub = claims.extra.get(AUTH0_SUB_CLAIM)
        if not isinstance(sub, str) or not sub:
            raise _refuse()
        return {"known": identity.known_email(sub)}

    @app.get("/internal/v1/quotas/{quota_scope}/{scope_id}")
    def quota(claims: Ctx, quota_scope: str, scope_id: str) -> dict[str, int | None]:
        if quota_scope not in QUOTA_SCOPES or not quota_scope_matches(
            claims, quota_scope, scope_id
        ):
            raise NotFound("Not found")
        with db.as_service(SERVICE, Claims(actor="identity:quotas")) as conn:
            row = conn.execute(
                "select queries_per_minute from quotas where scope = %s and scope_id = %s",
                [quota_scope, scope_id],
            ).fetchone()
        value = row["queries_per_minute"] if row else None
        return {"queries_per_minute": int(value) if value is not None else None}

    @app.post("/internal/v1/alerts/role-mismatch", status_code=204)
    def role_mismatch(p: Who, body: RoleMismatchBody) -> Response:
        m = p.membership
        # No PHI: IDs and role names only. Deduplicated per user and role pair while the alert is open.
        with db.as_service(SERVICE, Claims(actor="identity:token")) as conn:
            conn.execute(
                "insert into alerts (org_id, workspace_id, rule, severity, summary, dedup_key)"
                " values (%s, %s, %s, 'page', 'token role claim differs from the database role', %s)"
                " on conflict do nothing",
                [
                    m.org_id if m else None,
                    m.workspace_id if m else None,
                    ROLE_MISMATCH_RULE,
                    f"{ROLE_MISMATCH_RULE}:{p.user_id}:{body.role_claim}:{p.role or 'none'}",
                ],
            )
        return Response(status_code=204)

    # ------------------------------------------------------------------ profile
    @app.get("/internal/v1/profile")
    def profile(p: Who) -> dict[str, Any]:
        return identity.profile(p)

    @app.patch("/internal/v1/profile")
    def update_profile(p: Who, body: ProfileBody) -> dict[str, Any]:
        return identity.update_profile(p, body.model_dump(exclude_unset=True))

    # ------------------------------------------------------------------ onboarding
    @app.post("/internal/v1/onboarding/organization")
    def create_organization(p: Who, body: CreateOrgBody) -> dict[str, Any]:
        return identity.create_organization(
            p, body.name, body.deployment_type, body.data_region, body.idempotency_key
        )

    @app.post("/internal/v1/onboarding/join-admin")
    def join_admin(p: Who, body: JoinAdminBody) -> dict[str, Any]:
        return identity.join_admin(p, body.ip, body.code, body.workspace_name)

    @app.post("/internal/v1/onboarding/preview-tenant")
    def preview_tenant(p: Who, body: CodeBody) -> dict[str, Any]:
        return identity.preview_tenant(p, body.ip, body.code)

    @app.post("/internal/v1/onboarding/join-tenant")
    def join_tenant(p: Who, body: CodeBody) -> dict[str, Any]:
        return identity.join_tenant(p, body.ip, body.code)

    @app.delete("/internal/v1/onboarding/request", status_code=204)
    def withdraw(p: Who) -> Response:
        identity.withdraw(p)
        return Response(status_code=204)

    # ------------------------------------------------------------------ Super Admin and admin
    @app.get("/internal/v1/org/admins")
    def list_admins(p: Who) -> list[dict[str, Any]]:
        return identity.list_admins(p)

    @app.post("/internal/v1/org/admins/{membership_id}/{action}")
    def decide_admin(
        p: Who, membership_id: str, action: str, body: AdminDecisionBody | None = None
    ) -> dict[str, Any]:
        body = body or AdminDecisionBody()
        return identity.decide_admin(
            p,
            membership_id,
            action,
            owner_linked=body.owner_linked,
            reason_code=body.reason_code,
            note=body.note,
        )

    @app.get("/internal/v1/codes/{kind}")
    def code_info(p: Who, kind: str) -> dict[str, Any] | None:
        if kind not in CODE_KINDS:
            raise NotFound("Not found")
        return identity.code_info(p, kind)  # type: ignore[arg-type]  # checked above

    @app.post("/internal/v1/codes/{kind}")
    def generate_code(p: Who, kind: str) -> dict[str, Any]:
        if kind not in CODE_KINDS:
            raise NotFound("Not found")
        return identity.generate_code(p, kind)  # type: ignore[arg-type]  # checked above

    @app.get("/internal/v1/workspace/members")
    def list_members(p: Who) -> list[dict[str, Any]]:
        return identity.list_members(p)

    @app.post("/internal/v1/workspace/members/{membership_id}/{action}")
    def decide_member(
        p: Who, membership_id: str, action: str, body: AdminDecisionBody | None = None
    ) -> dict[str, Any]:
        body = body or AdminDecisionBody()
        return identity.decide_member(
            p, membership_id, action, reason_code=body.reason_code, note=body.note
        )

    # ------------------------------------------------------------------ governance (6.7)
    @app.get("/internal/v1/governance")
    def governance_list(p: Who) -> list[dict[str, Any]]:
        org_id = org_of(p)
        assert p.membership is not None
        return governance.list_for_org(org_id, opaque=p.membership.role != "admin")

    @app.get("/internal/v1/governance/{request_id}")
    def governance_get(p: Who, request_id: str) -> dict[str, Any]:
        org_id = org_of(p)
        assert p.membership is not None
        return governance.get(org_id, request_id, opaque=p.membership.role != "admin")

    @app.post("/internal/v1/governance")
    def governance_create(p: Who, claims: Ctx, body: GovernanceBody) -> dict[str, Any]:
        org_id = org_of(p)
        assert p.membership is not None
        return governance.create(
            governance_actor(p, claims),
            org_id=org_id,
            kind=body.kind,
            target_id=body.target_id,
            reason_code=body.reason_code,
            workspace_id=body.workspace_id or p.membership.workspace_id,
        )

    @app.post("/internal/v1/governance/{request_id}/{action}")
    def governance_decide(p: Who, claims: Ctx, request_id: str, action: str) -> dict[str, Any]:
        fn = {
            "approve": governance.approve,
            "reject": governance.reject,
            "cancel": governance.cancel,
            "veto": governance.veto,
        }.get(action)
        if fn is None:
            raise NotFound("Not found")
        return fn(governance_actor(p, claims), request_id)

    # ------------------------------------------------------------------ matters, grants, walls (5.4 to 5.6)
    @app.get("/internal/v1/scope/matters")
    def matters_list(p: Who) -> list[dict[str, Any]]:
        return scope.list_matters(p)

    @app.post("/internal/v1/scope/matters")
    def matters_create(p: Who, body: MatterBody) -> dict[str, Any]:
        return scope.create_matter(p, body.label, body.kind)

    @app.post("/internal/v1/scope/matters/{matter_id}/grants")
    def grants_set(p: Who, matter_id: str, body: GrantBody) -> dict[str, Any]:
        return scope.grant(p, matter_id, body.user_id, body.max_tier, body.expires_at)

    @app.delete("/internal/v1/scope/matters/{matter_id}/grants/{user_id}", status_code=204)
    def grants_revoke(p: Who, matter_id: str, user_id: str) -> Response:
        scope.revoke_grant(p, matter_id, user_id)
        return Response(status_code=204)

    @app.post("/internal/v1/scope/matters/{matter_id}/walls")
    def walls_create(p: Who, matter_id: str, body: WallBody) -> dict[str, Any]:
        return scope.create_wall(p, matter_id, body.user_id, body.reason_code)

    # ------------------------------------------------------------------ emergency, break-glass, reviews (5.7, 5.8)
    @app.post("/internal/v1/scope/emergency")
    def emergency_start(p: Who, body: EmergencyBody) -> dict[str, Any]:
        return scope.request_emergency(p, body.matter_id, body.reason_code, body.note)

    @app.delete("/internal/v1/scope/emergency/{exception_id}", status_code=204)
    def emergency_end(p: Who, exception_id: str) -> Response:
        scope.end_exception(p, exception_id)
        return Response(status_code=204)

    @app.post("/internal/v1/scope/break-glass")
    def break_glass_start(p: Who, claims: Ctx, body: BreakGlassBody) -> dict[str, Any]:
        _, step_up_at = actor_proof(claims)
        return scope.start_break_glass(p, body.reason, step_up_at)

    @app.delete("/internal/v1/scope/break-glass/{session_id}", status_code=204)
    def break_glass_end(p: Who, session_id: str) -> Response:
        scope.end_break_glass(p, session_id)
        return Response(status_code=204)

    @app.get("/internal/v1/scope/reviews")
    def reviews_list(p: Who) -> list[dict[str, Any]]:
        return scope.list_reviews(p)

    @app.post("/internal/v1/scope/reviews/{task_id}/close", status_code=204)
    def reviews_close(p: Who, task_id: str, body: ReviewBody) -> Response:
        scope.close_review(p, task_id, body.outcome)
        return Response(status_code=204)

    return app
