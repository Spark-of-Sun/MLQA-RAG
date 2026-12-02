"""Organization settings, workspaces and email-bound invites for the Super Admin (task 23.1; §15.4; R-12, R-16,
R-18.1, R-24, R-70, R-72.1).

The service is `prod.org`: `identity.org_api.OrgAdmin` in process (`gateway_inprocess.org`), or
`gateway.clients.org.OrgClient` with `SERVICE_TRANSPORT=http`. Every route is in contracts/authz-matrix.yaml (block
"Task 23.1"), `super_admin` only; `PATCH /v1/org/settings` and `POST /v1/org/invites` step up. The organization
always comes from the caller; bodies forbid unknown fields, so no `org_id` or scope can be sent. An invite's plaintext
code is returned once in the response and never logged.
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import uuid
from typing import Any, Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from gateway.clients.org import OrgClient


class OrgSettingsBody(BaseModel):
    """Only the fields sent change; `sso_connection: null` clears it. Deployment type and region change only while
    the organization is `pending` (R-12)."""

    model_config = ConfigDict(extra="forbid")

    approval_mode: Literal["manual", "invite_only"] | None = None
    retention_days: int | None = Field(default=None, ge=365, le=36_500)
    deployment_type: Literal["legal", "medical", "both"] | None = None
    data_region: str | None = Field(default=None, max_length=40)
    sso_connection: str | None = Field(default=None, max_length=128)
    delivery_mode: Literal["sentence", "buffered"] | None = None
    on_fail: Literal["strip", "regenerate"] | None = None


class InviteBody(BaseModel):
    """`workspace`: the frozen workspace a `successor` invite is bound to (an ID from `GET /v1/org/workspaces`,
    checked against the caller's organization); none for `admin`."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["admin", "successor"]
    email: str = Field(min_length=3, max_length=254)
    workspace: uuid.UUID | None = None


def register_org_routes(app: FastAPI, svc: Any, P: Any) -> None:
    prod: Any = svc.production
    org: Any = getattr(prod, "org", None) or OrgClient(svc.client("identity"))

    @app.get("/v1/org")
    def org_get(p: P) -> dict[str, Any]:
        # Organization metadata, state and settings; no tenant or content data.
        return org.org(p)

    @app.patch("/v1/org/settings")
    def org_settings(p: P, body: OrgSettingsBody) -> dict[str, Any]:
        return org.update_settings(p, body.model_dump(exclude_unset=True))

    @app.get("/v1/org/workspaces")
    def org_workspaces(p: P) -> list[dict[str, Any]]:
        return org.workspaces(p)

    @app.get("/v1/org/workspaces/{workspace}")
    def org_workspace(p: P, workspace: uuid.UUID) -> dict[str, Any]:
        return org.workspace(p, str(workspace))

    @app.post("/v1/org/invites", status_code=201)
    def org_invite(p: P, body: InviteBody) -> dict[str, Any]:
        workspace = str(body.workspace) if body.workspace else None
        return org.create_invite(p, body.kind, body.email, workspace)
