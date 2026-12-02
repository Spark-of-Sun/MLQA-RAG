"""`identity.org_api.OrgAdmin` over HTTP (task 23.1, `SERVICE_TRANSPORT=http`; endpoints in `identity.org_api`).

Same method signatures as the in-process object, so `gateway.routes.org` does not change. Scope is never sent:
identity rebuilds the Super Admin from the database by the signed `auth0_sub` claim.
"""

from __future__ import annotations

from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.principal import Principal


class OrgClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def org(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/org", p)

    def update_settings(self, p: Principal, changes: dict[str, Any]) -> dict[str, Any]:
        return self._c.call("PATCH", "/internal/v1/org/settings", p, json_body=changes)

    def workspaces(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/org/workspaces", p)

    def workspace(self, p: Principal, workspace: str) -> dict[str, Any]:
        return self._c.call("GET", f"/internal/v1/org/workspaces/{workspace}", p)

    def create_invite(
        self, p: Principal, kind: str, email: str, workspace: str | None = None
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            "/internal/v1/org/invites",
            p,
            json_body={"kind": kind, "email": email, "workspace": workspace},
        )
