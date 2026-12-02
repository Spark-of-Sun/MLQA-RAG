"""Remaining §15 routes: quotas, workspace policy, operator access approvals, citations, exports and the grants
preview (task 23.6; §15.4, §15.6, §15.7; R-4.1, R-5.2, R-6.5, R-7.1, R-17.9, R-43.3, R-43.4, R-62.4, R-64, R-67,
R-72.1, R-81.1, R-81.4).

Every route is in contracts/authz-matrix.yaml (block "Task 23.6"); the guard applies the roles, the flag (404 while
off), step-up and `Idempotency-Key`. No route takes an organization or workspace: scope comes from the caller.

    PUT    /v1/org/admins/{membership_id}/quotas                    super_admin, step-up
    GET    /v1/org/quotas                                           super_admin; not in §15
    GET    /v1/workspace/policy                                     admin
    PATCH  /v1/workspace/policy                                     admin, step-up
    GET    /v1/workspace/operator-access-requests                   admin (operator_plane)
    POST   /v1/workspace/operator-access-requests/{id}/{action}     admin; approve steps up (operator_plane)
    GET    /v1/org/operator-access-requests                         super_admin; not in §15 (operator_plane)
    POST   /v1/org/operator-access-requests/{id}/{action}           super_admin; approve steps up; not in §15
    GET    /v1/citations/{request_id}/{alias}                       admin, tenant; visibility re-checked under RLS
    POST   /v1/exports                                              admin, tenant, step-up; the caller's own data
    GET    /v1/exports/{export_id}                                  admin, tenant; not in §15
    POST   /v1/workspace/tenants/{user_id}/grants/preview           admin; not in §15 (matters_walls_tiers)

Services (`svc.production` in process, `gateway_inprocess.remaining`; HTTP clients with `SERVICE_TRANSPORT=http`):
`quotas_policy` (identity: `identity.quotas_api`, `identity.policy_api`), `customer_jit` (ops: `ops.jit`),
`citations` and `grants_preview` (retrieval, on the answer host over HTTP), `exports` (audit: `audit.exports`).
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from gateway.clients.audit import ExportsClient
from gateway.clients.identity import QuotasPolicyClient
from gateway.clients.ops import ops_client
from gateway.clients.retrieval import RetrievalClient
from lmqa_models.errors import NotFound

OPERATOR_ACTIONS = frozenset({"approve", "deny", "revoke"})
LIMIT = Field(default=None, gt=0, le=10**15)


class WorkspaceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries_per_minute: int | None = LIMIT
    queries_per_day: int | None = LIMIT
    uploads_per_day: int | None = LIMIT
    storage_bytes: int | None = LIMIT
    llm_tokens_per_day: int | None = LIMIT


class TenantLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries_per_minute: int | None = LIMIT
    queries_per_day: int | None = LIMIT
    uploads_per_day: int | None = LIMIT
    llm_tokens_per_day: int | None = LIMIT


class QuotasBody(BaseModel):
    """Only the limits sent change; `null` clears one (no limit of its own; the ceiling still applies)."""

    model_config = ConfigDict(extra="forbid")

    workspace: WorkspaceLimits | None = None
    tenant: TenantLimits | None = None


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    join_policy: Literal["manual", "domain_allowlist", "auto"] | None = None
    allowed_domains: list[str] | None = Field(default=None, max_length=50)
    emergency_access: bool | None = None


class ProposedGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: uuid.UUID
    max_tier: int | None = Field(ge=1, le=4)
    expires_at: datetime | None = None


class PreviewBody(BaseModel):
    """The proposed grants; `max_tier: null` previews removing that grant. With `include_existing` the tenant's
    current unexpired grants on other matters count too."""

    model_config = ConfigDict(extra="forbid")

    grants: list[ProposedGrant] = Field(default_factory=list, max_length=200)
    include_existing: bool = True


def register_remaining_routes(app: FastAPI, svc: Any, P: Any) -> None:  # noqa: C901 - one route table
    prod: Any = svc.production
    quotas_policy: Any = getattr(prod, "quotas_policy", None) or QuotasPolicyClient(
        svc.client("identity")
    )
    exports: Any = getattr(prod, "exports", None) or ExportsClient(svc.client("audit"))
    retrieval: Any = getattr(prod, "citations", None) or RetrievalClient(svc.client("answers"))
    preview: Any = getattr(prod, "grants_preview", None) or retrieval
    jit: dict[str, Any] = {}

    def customer_jit() -> Any:
        """Built on first use: the ops deployable is reached only while `operator_plane` is on."""
        if "c" not in jit:
            jit["c"] = getattr(prod, "customer_jit", None) or ops_client(svc)
        return jit["c"]

    # --- quotas (§15.4; R-64) --------------------------------------------------------------------------------
    @app.put("/v1/org/admins/{membership_id}/quotas")
    def admin_quotas(p: P, membership_id: uuid.UUID, body: QuotasBody) -> dict[str, Any]:
        workspace = body.workspace.model_dump(exclude_unset=True) if body.workspace else None
        tenant = body.tenant.model_dump(exclude_unset=True) if body.tenant else None
        return quotas_policy.set_admin_quotas(p, str(membership_id), workspace, tenant)

    @app.get("/v1/org/quotas")
    def org_quotas(p: P) -> dict[str, Any]:
        return quotas_policy.org_quotas(p)

    # --- workspace policy (§15.6; R-7.1, R-14.5) -------------------------------------------------------------
    @app.get("/v1/workspace/policy")
    def workspace_policy(p: P) -> dict[str, Any]:
        return quotas_policy.get_policy(p)

    @app.patch("/v1/workspace/policy")
    def workspace_policy_update(p: P, body: PolicyBody) -> dict[str, Any]:
        return quotas_policy.update_policy(p, body.model_dump(exclude_unset=True))

    # --- operator access approvals, customer side (§15.6; R-67.2, R-67.3, R-67.6) ----------------------------
    def decide(p: Any, request_id: uuid.UUID, action: str) -> dict[str, Any]:
        if action not in OPERATOR_ACTIONS:
            raise NotFound("Not found")
        return customer_jit().decide(p, str(request_id), action)

    @app.get("/v1/workspace/operator-access-requests")
    def workspace_operator_requests(p: P) -> list[dict[str, Any]]:
        return customer_jit().list(p)

    @app.post("/v1/workspace/operator-access-requests/{request_id}/{action}")
    def workspace_operator_decide(p: P, request_id: uuid.UUID, action: str) -> dict[str, Any]:
        return decide(p, request_id, action)

    @app.get("/v1/org/operator-access-requests")
    def org_operator_requests(p: P) -> list[dict[str, Any]]:
        return customer_jit().list(p)

    @app.post("/v1/org/operator-access-requests/{request_id}/{action}")
    def org_operator_decide(p: P, request_id: uuid.UUID, action: str) -> dict[str, Any]:
        return decide(p, request_id, action)

    # --- citations (§15.7; R-43.3, R-43.4) -------------------------------------------------------------------
    @app.get("/v1/citations/{request_id}/{alias}")
    def citation(p: P, request_id: uuid.UUID, alias: str) -> dict[str, Any]:
        if len(alias) > 20:
            raise NotFound("Not found")
        return retrieval.citation(p, str(request_id), alias)

    # --- exports (§15.7; R-62.4) -----------------------------------------------------------------------------
    @app.post("/v1/exports", status_code=202)
    def export_create(p: P) -> dict[str, Any]:
        return exports.create(p)

    @app.get("/v1/exports/{export_id}")
    def export_get(p: P, export_id: uuid.UUID) -> dict[str, Any]:
        return exports.get(p, str(export_id))

    # --- grants preview (§15.6; R-4.1, R-81.4) ---------------------------------------------------------------
    @app.post("/v1/workspace/tenants/{user_id}/grants/preview")
    def grants_preview(p: P, user_id: uuid.UUID, body: PreviewBody) -> dict[str, Any]:
        grants = [
            {"matter_id": str(g.matter_id), "max_tier": g.max_tier, "expires_at": g.expires_at}
            for g in body.grants
        ]
        return preview.grants_preview(
            p, str(user_id), grants, include_existing=body.include_existing
        )
