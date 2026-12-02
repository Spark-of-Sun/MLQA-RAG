"""Hierarchical quotas set by the Super Admin (task 23.6; §15.4; R-64.1, R-64.2, R-72.1).

`QuotaAdmin` is the logic, called in process by `gateway_inprocess.remaining` and over HTTP through the internal
routes below (`gateway.clients.identity.RemainingIdentityClient`). Every query is bound to the caller's own
organization; an admin membership outside it answers the same 404 as a missing one (R-70.1).

* The organization ceiling is the `quotas` row of scope `organization` (set by the plan, never by the customer). A
  dimension with no value there has no ceiling, except `queries_per_minute`, whose ceiling is the Gateway default
  (`gateway.quotas.DEFAULTS`) when unset.
* `PUT /v1/org/admins/{id}/quotas` writes the admin's workspace row (scope `workspace`): the workspace limits, and the
  per-tenant limits of that workspace in the `tenant_*` columns (migration 0034). A limit above the organization
  ceiling, or a tenant limit above the workspace limit, is rejected and nothing is written (R-64.2).
* `GET /v1/org/quotas` (not in §15): the ceiling and each workspace's limits and usage. Document and question counts
  follow the frozen `usage_counts` feature, as in Manage Admins; never a tenant identity.

Audit metadata carries the membership and workspace IDs and the names of the fields that changed (R-60.5).

    GET  /internal/v1/quotas/org
    PUT  /internal/v1/quotas/org/admins/{membership_id}     {workspace: {...}, tenant: {...}}
"""

# No `from __future__ import annotations`: route signatures use the local alias `Who`, which FastAPI must resolve.

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

import lmqa_audit
from identity.service import jsonable
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import BadRequest, NotFound
from lmqa_models.principal import Principal

ConnFactory = Callable[[], AbstractContextManager[Any]]

WORKSPACE_FIELDS = (
    "queries_per_minute",
    "queries_per_day",
    "uploads_per_day",
    "storage_bytes",
    "llm_tokens_per_day",
)
TENANT_FIELDS = ("queries_per_minute", "queries_per_day", "uploads_per_day", "llm_tokens_per_day")
# The Gateway's per-minute default for an organization without a configured value (gateway.quotas.DEFAULTS).
DEFAULT_CEILING = {"queries_per_minute": 1000}
MAX_LIMIT = 10**15


def _require_super_admin(p: Principal) -> str:
    m = p.membership
    if m is None or m.role != "super_admin" or not m.active:
        raise NotFound("Not found")
    return m.org_id


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise NotFound("Not found") from None


def _clean(
    limits: dict[str, Any] | None, allowed: tuple[str, ...], label: str
) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for name, value in (limits or {}).items():
        if name not in allowed:
            raise BadRequest(f"Unknown {label} limit: {name}.")
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= MAX_LIMIT
        ):
            raise BadRequest(f"The {label} limit {name} must be a positive whole number.")
        out[name] = value
    return out


class QuotaAdmin:
    def __init__(self, conn: ConnFactory) -> None:
        self._conn = conn

    @staticmethod
    def _ceiling(conn: Any, org_id: str) -> dict[str, int | None]:
        row = conn.execute(
            "select queries_per_minute, queries_per_day, uploads_per_day, storage_bytes, llm_tokens_per_day"
            " from quotas where scope = 'organization' and scope_id = %s",
            [org_id],
        ).fetchone()
        values = dict(row) if row else {}
        return {
            f: (int(values[f]) if values.get(f) is not None else DEFAULT_CEILING.get(f))
            for f in WORKSPACE_FIELDS
        }

    def org_quotas(self, p: Principal) -> dict[str, Any]:
        org_id = _require_super_admin(p)
        hidden = set() if feature_enabled("usage_counts") else {"documents", "queries"}
        with self._conn() as conn:
            ceiling = self._ceiling(conn, org_id)
            rows = conn.execute(
                "select w.id as workspace_id, w.name as workspace_name, w.status as workspace_status,"
                " a.id as membership_id, q.queries_per_minute, q.queries_per_day, q.uploads_per_day,"
                " q.storage_bytes, q.llm_tokens_per_day, q.tenant_queries_per_minute, q.tenant_queries_per_day,"
                " q.tenant_uploads_per_day, q.tenant_llm_tokens_per_day, q.updated_at,"
                " coalesce(u.tenants, 0) as tenants, coalesce(u.documents, 0) as documents,"
                " coalesce(u.queries, 0) as queries, coalesce(u.tokens_in, 0) + coalesce(u.tokens_out, 0) as tokens,"
                " u.refreshed_at"
                " from workspaces w"
                " left join memberships a on a.workspace_id = w.id and a.role = 'admin'"
                "   and a.status in ('pending_approval', 'active', 'suspended')"
                " left join quotas q on q.scope = 'workspace' and q.scope_id = w.id"
                " left join workspace_usage u on u.workspace_id = w.id"
                " where w.org_id = %s order by w.created_at",
                [org_id],
            ).fetchall()
        workspaces = []
        for r in rows:
            r = jsonable(r)
            workspaces.append(
                {
                    "workspace_id": r["workspace_id"],
                    "workspace_name": r["workspace_name"],
                    "workspace_status": r["workspace_status"],
                    "membership_id": r["membership_id"],
                    "limits": {f: r[f] for f in WORKSPACE_FIELDS},
                    "tenant_limits": {f: r[f"tenant_{f}"] for f in TENANT_FIELDS},
                    "updated_at": r["updated_at"],
                    "usage": {
                        k: r[k]
                        for k in ("tenants", "documents", "queries", "tokens", "refreshed_at")
                        if k not in hidden
                    },
                }
            )
        return {"ceiling": ceiling, "workspaces": workspaces}

    def set_admin_quotas(
        self,
        p: Principal,
        membership_id: str,
        workspace: dict[str, Any] | None,
        tenant: dict[str, Any] | None,
    ) -> dict[str, Any]:
        org_id = _require_super_admin(p)
        mid = _uuid(membership_id)
        ws_limits = _clean(workspace, WORKSPACE_FIELDS, "workspace")
        tenant_limits = _clean(tenant, TENANT_FIELDS, "member")
        if not ws_limits and not tenant_limits:
            raise BadRequest("Send at least one limit.")
        with self._conn() as conn:
            target = conn.execute(
                "select m.workspace_id from memberships m join workspaces w on w.id = m.workspace_id"
                " where m.id = %s and m.org_id = %s and m.role = 'admin'",
                [mid, org_id],
            ).fetchone()
            if target is None:
                raise NotFound("Not found")
            ws_id = str(target["workspace_id"])
            ceiling = self._ceiling(conn, org_id)
            current = conn.execute(
                "select * from quotas where scope = 'workspace' and scope_id = %s for update",
                [ws_id],
            ).fetchone()
            merged = {f: (current[f] if current else None) for f in WORKSPACE_FIELDS}
            merged.update(ws_limits)
            for name, value in merged.items():
                cap = ceiling[name]
                if value is not None and cap is not None and value > cap:
                    raise BadRequest(
                        f"The workspace limit {name} ({value}) is above the organization ceiling ({cap})."
                    )
            merged_tenant = {
                f: (current[f"tenant_{f}"] if current else None) for f in TENANT_FIELDS
            }
            merged_tenant.update(tenant_limits)
            for name, value in merged_tenant.items():
                caps = [c for c in (ceiling[name], merged[name]) if c is not None]
                if value is not None and caps and value > min(caps):
                    raise BadRequest(
                        f"The member limit {name} ({value}) is above the workspace limit or the organization"
                        f" ceiling ({min(caps)})."
                    )
            columns = [*WORKSPACE_FIELDS, *(f"tenant_{f}" for f in TENANT_FIELDS)]
            values = [
                *(merged[f] for f in WORKSPACE_FIELDS),
                *(merged_tenant[f] for f in TENANT_FIELDS),
            ]
            names = ", ".join(columns)
            conn.execute(
                f"insert into quotas (scope, scope_id, org_id, {names}, updated_at)"  # noqa: S608 - fixed column names
                f" values ('workspace', %s, %s, {', '.join(['%s'] * len(columns))}, now())"
                " on conflict (scope, scope_id) do update set "
                + ", ".join(f"{c} = excluded.{c}" for c in columns)
                + ", updated_at = now()",
                [ws_id, org_id, *values],
            )
            lmqa_audit.append(
                conn,
                org_id=org_id,
                workspace_id=ws_id,
                actor_id=p.user_id,
                action="quota.updated",
                target_type="membership",
                target_id=mid,
                payload={
                    "workspace_fields": sorted(ws_limits),
                    "tenant_fields": sorted(tenant_limits),
                },
            )
        return {
            "membership_id": mid,
            "workspace_id": ws_id,
            "limits": merged,
            "tenant_limits": merged_tenant,
            "ceiling": ceiling,
        }


# ---------------------------------------------------------------------------------------------------- routes
class QuotaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: dict[str, int | None] | None = Field(default=None)
    tenant: dict[str, int | None] | None = Field(default=None)


def quotas_router(conn: ConnFactory, caller: Callable[..., Principal]) -> APIRouter:
    """Included by identity.api; `caller` rebuilds the principal from the verified context token (R-1.10)."""
    quotas = QuotaAdmin(conn)
    router = APIRouter()
    Who = Annotated[Principal, Depends(caller)]

    @router.get("/internal/v1/quotas/org")
    def org_quotas(p: Who) -> dict[str, Any]:
        return quotas.org_quotas(p)

    @router.put("/internal/v1/quotas/org/admins/{membership_id}")
    def set_quotas(p: Who, membership_id: str, body: QuotaBody) -> dict[str, Any]:
        return quotas.set_admin_quotas(p, membership_id, body.workspace, body.tenant)

    return router


def quotas_policy_router(conn: ConnFactory, caller: Callable[..., Principal]) -> APIRouter:
    """Task 23.6's identity routes in one router (quotas here, workspace policy in `identity.policy_api`), so
    `identity.api` includes them with one line."""
    from identity.policy_api import policy_router

    router = APIRouter()
    router.include_router(quotas_router(conn, caller))
    router.include_router(policy_router(conn, caller))
    return router
