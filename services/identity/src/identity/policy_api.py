"""Workspace policy for the workspace admin (task 23.6; §15.6; R-7.1, R-14.5, R-81.4).

`WorkspacePolicy` is the logic, called in process by `gateway_inprocess.remaining` and over HTTP through the internal
routes below (`gateway.clients.identity.RemainingIdentityClient`). The workspace always comes from the caller's own
active admin membership, never from the request.

* `join_policy` for the Admin Code: `manual` (the admin approves each request, the default), `domain_allowlist`
  (auto-approve when the verified email's domain is in `allowed_domains`) or `auto` (`identity.service.
  join_policy_allows` applies it at join time, R-14.5).
* `emergency_access` (R-7.1, default off): only in a workspace whose organization's deployment type is `medical` or
  `both`. Turning it off stops new requests; an active exception still ends at its 60-minute expiry or by the admin.
* `admin_can_read_private` is shown but never changed here: it is governed by the `private_read_enable` governance
  request (R-4.3, R-8).

Audit metadata carries the names of the fields that changed (R-60.5); the domain list is not free text but stays out
of the metadata as well.

    GET    /internal/v1/workspace/policy
    PATCH  /internal/v1/workspace/policy      {join_policy?, allowed_domains?, emergency_access?}
"""

# No `from __future__ import annotations`: route signatures use the local alias `Who`, which FastAPI must resolve.

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

import lmqa_audit
from identity.scope_admin import _require_admin
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import BadRequest, Conflict, NotFound
from lmqa_models.principal import Principal

ConnFactory = Callable[[], AbstractContextManager[Any]]

JOIN_POLICIES = ("manual", "domain_allowlist", "auto")
MEDICAL_KINDS = ("medical", "both")
MAX_DOMAINS = 50
DOMAIN = re.compile(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
POLICY_SQL = (
    "select w.join_policy, w.allowed_domains, w.emergency_access, w.admin_can_read_private,"
    " o.kind as deployment_type from workspaces w join organizations o on o.id = w.org_id"
    " where w.id = %s and w.org_id = %s"
)


def _domains(values: list[str]) -> list[str]:
    out: list[str] = []
    for raw in values:
        domain = raw.strip().lower().removeprefix("@")
        if not DOMAIN.fullmatch(domain):
            raise BadRequest("Each allowed domain must be a domain name, for example example.com.")
        if domain not in out:
            out.append(domain)
    if len(out) > MAX_DOMAINS:
        raise BadRequest(f"At most {MAX_DOMAINS} allowed domains.")
    return out


def _emergency_available(deployment_type: str) -> bool:
    """Emergency access is a medical feature behind `matters_walls_tiers` (its routes answer 404 while it is off)."""
    return deployment_type in MEDICAL_KINDS and feature_enabled("matters_walls_tiers")


def _view(row: Any) -> dict[str, Any]:
    return {
        "join_policy": row["join_policy"],
        "allowed_domains": list(row["allowed_domains"] or []),
        "emergency_access": bool(row["emergency_access"]),
        "emergency_available": _emergency_available(row["deployment_type"]),
        "admin_can_read_private": bool(row["admin_can_read_private"]),
        "deployment_type": row["deployment_type"],
    }


class WorkspacePolicy:
    def __init__(self, conn: ConnFactory) -> None:
        self._conn = conn

    def get_policy(self, p: Principal) -> dict[str, Any]:
        org_id, ws = _require_admin(p)
        with self._conn() as conn:
            row = conn.execute(POLICY_SQL, [ws, org_id]).fetchone()
        if row is None:
            raise NotFound("Not found")
        return _view(row)

    def update_policy(self, p: Principal, changes: dict[str, Any]) -> dict[str, Any]:
        org_id, ws = _require_admin(p)
        unknown = set(changes) - {"join_policy", "allowed_domains", "emergency_access"}
        if unknown:
            raise BadRequest(f"Unknown policy fields: {', '.join(sorted(unknown))}.")
        if not changes:
            return self.get_policy(p)
        if "join_policy" in changes and changes["join_policy"] not in JOIN_POLICIES:
            raise BadRequest(f"join_policy must be one of {', '.join(JOIN_POLICIES)}.")
        if "emergency_access" in changes and not isinstance(changes["emergency_access"], bool):
            raise BadRequest("emergency_access must be true or false.")
        domains = (
            _domains(list(changes["allowed_domains"] or []))
            if "allowed_domains" in changes
            else None
        )
        with self._conn() as conn:
            row = conn.execute(POLICY_SQL + " for update of w", [ws, org_id]).fetchone()
            if row is None:
                raise NotFound("Not found")
            policy = changes.get("join_policy", row["join_policy"])
            allowed = domains if domains is not None else list(row["allowed_domains"] or [])
            if policy == "domain_allowlist" and not allowed:
                raise BadRequest(
                    "Add at least one allowed domain for the domain allow-list policy."
                )
            emergency = changes.get("emergency_access", row["emergency_access"])
            if (
                emergency
                and not row["emergency_access"]
                and not _emergency_available(row["deployment_type"])
            ):
                raise Conflict("Emergency access is only for medical workspaces.")
            conn.execute(
                "update workspaces set join_policy = %s, allowed_domains = %s, emergency_access = %s"
                " where id = %s and org_id = %s",
                [policy, allowed, emergency, ws, org_id],
            )
            lmqa_audit.append(
                conn,
                org_id=org_id,
                workspace_id=ws,
                actor_id=p.user_id,
                action="workspace.policy_changed",
                target_type="workspace",
                target_id=ws,
                payload={
                    "fields": sorted(changes),
                    "join_policy": policy,
                    "emergency_access": emergency,
                },
            )
        return self.get_policy(p)


# ---------------------------------------------------------------------------------------------------- routes
class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    join_policy: str | None = Field(default=None, max_length=40)
    allowed_domains: list[str] | None = Field(default=None, max_length=MAX_DOMAINS)
    emergency_access: bool | None = None


def policy_router(conn: ConnFactory, caller: Callable[..., Principal]) -> APIRouter:
    """Included by identity.api; `caller` rebuilds the principal from the verified context token (R-1.10)."""
    policy = WorkspacePolicy(conn)
    router = APIRouter()
    Who = Annotated[Principal, Depends(caller)]

    @router.get("/internal/v1/workspace/policy")
    def policy_get(p: Who) -> dict[str, Any]:
        return policy.get_policy(p)

    @router.patch("/internal/v1/workspace/policy")
    def policy_patch(p: Who, body: PolicyBody) -> dict[str, Any]:
        return policy.update_policy(p, body.model_dump(exclude_unset=True))

    return router
