"""HTTP clients for the identity deployable (task 7.6, `SERVICE_TRANSPORT=http`; endpoints in `identity.api`).

Each class has the method signatures of the in-process object it replaces (`IdentityService`, `GovernanceService`,
`ScopeAdmin`), so the gateway routes do not change. Scope is never sent in a body: identity rebuilds the caller from
the database by the signed `auth0_sub` claim and checks it against the context token. The login email and name and
the governance actor's step-up proof travel as signed claims (`email`, `name`, `actor`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from gateway.clients.base import ServiceClient, require_principal
from lmqa_auth.rpc import principal_from_wire
from lmqa_models.errors import ServiceError
from lmqa_models.principal import Actor, Principal, me_view

log = logging.getLogger("gateway.clients.identity")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _actor_claim(authenticator_id: str | None, step_up_at: datetime | None) -> dict[str, Any]:
    return {"actor": {"authenticator_id": authenticator_id, "step_up_at": _iso(step_up_at)}}


class IdentityClient:
    """`IdentityService` over HTTP."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    # ------------------------------------------------------------------ principal and login
    def known_email(self, sub: str) -> bool:
        body = self._c.call("GET", "/internal/v1/principal/known-email", None, auth0_sub=sub)
        return bool(body and body.get("known"))

    def resolve(self, sub: str, email: str | None, name: str | None) -> Principal:
        body = self._c.call(
            "POST",
            "/internal/v1/principal/resolve",
            None,
            auth0_sub=sub,
            extra={"email": email, "name": name},
        )
        return principal_from_wire(body)

    @staticmethod
    def me(p: Principal) -> dict[str, Any]:
        return me_view(p)

    def quota(self, scope: str, scope_id: str, user_id: str) -> int | None:
        """The configured `queries_per_minute` for one level (None: the default applies)."""
        body = self._c.call("GET", f"/internal/v1/quotas/{scope}/{scope_id}", None, user_id=user_id)
        value = body.get("queries_per_minute") if body else None
        return int(value) if value is not None else None

    def alert_role_mismatch(self, p: Principal, role_claim: str) -> None:
        """Record the `token_role_mismatch` alert; the request is denied either way, so a lost alert is logged."""
        try:
            self._c.call(
                "POST", "/internal/v1/alerts/role-mismatch", p, json_body={"role_claim": role_claim}
            )
        except ServiceError as exc:
            log.warning("role-mismatch alert not recorded: %s", type(exc).__name__)

    # ------------------------------------------------------------------ profile
    def profile(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/profile", p)

    def update_profile(self, p: Principal, changes: dict[str, str | None]) -> dict[str, Any]:
        return self._c.call("PATCH", "/internal/v1/profile", p, json_body=changes)

    # ------------------------------------------------------------------ onboarding
    def create_organization(
        self, p: Principal, name: str, deployment_type: str, data_region: str, idempotency_key: str
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            "/internal/v1/onboarding/organization",
            p,
            json_body={
                "name": name,
                "deployment_type": deployment_type,
                "data_region": data_region,
                "idempotency_key": idempotency_key,
            },
        )

    def join_admin(
        self, p: Principal, ip: str, raw_code: str, workspace_name: str
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            "/internal/v1/onboarding/join-admin",
            p,
            json_body={"ip": ip, "code": raw_code, "workspace_name": workspace_name},
        )

    def preview_tenant(self, p: Principal, ip: str, raw_code: str) -> dict[str, Any]:
        return self._c.call(
            "POST",
            "/internal/v1/onboarding/preview-tenant",
            p,
            json_body={"ip": ip, "code": raw_code},
        )

    def join_tenant(self, p: Principal, ip: str, raw_code: str) -> dict[str, Any]:
        return self._c.call(
            "POST", "/internal/v1/onboarding/join-tenant", p, json_body={"ip": ip, "code": raw_code}
        )

    def withdraw(self, p: Principal) -> None:
        self._c.call("DELETE", "/internal/v1/onboarding/request", p)

    # ------------------------------------------------------------------ Super Admin and admin
    def list_admins(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/org/admins", p)

    def decide_admin(  # noqa: PLR0913 - the IdentityService signature
        self,
        p: Principal,
        membership_id: str,
        action: str,
        *,
        owner_linked: bool = False,
        reason_code: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            f"/internal/v1/org/admins/{membership_id}/{action}",
            p,
            json_body={"owner_linked": owner_linked, "reason_code": reason_code, "note": note},
        )

    def code_info(self, p: Principal, kind: str) -> dict[str, Any] | None:
        return self._c.call("GET", f"/internal/v1/codes/{kind}", p)

    def generate_code(self, p: Principal, kind: str) -> dict[str, Any]:
        return self._c.call("POST", f"/internal/v1/codes/{kind}", p)

    def list_members(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/workspace/members", p)

    def decide_member(
        self,
        p: Principal,
        membership_id: str,
        action: str,
        *,
        reason_code: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            f"/internal/v1/workspace/members/{membership_id}/{action}",
            p,
            json_body={"reason_code": reason_code, "note": note},
        )


class GovernanceClient:
    """`GovernanceService` over HTTP, for the guard's principal. The organization is the token's, never sent."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def list_for_org(self, org_id: str, *, opaque: bool = True) -> list[dict[str, Any]]:
        # Identity takes the organization from the token and `opaque` from the database role.
        del org_id, opaque
        return self._c.call("GET", "/internal/v1/governance", require_principal())

    def get(self, org_id: str, request_id: str, *, opaque: bool = True) -> dict[str, Any]:
        del org_id, opaque
        return self._c.call("GET", f"/internal/v1/governance/{request_id}", require_principal())

    def create(  # noqa: PLR0913 - the GovernanceService signature
        self,
        actor: Actor,
        *,
        org_id: str,
        kind: str,
        target_id: str,
        reason_code: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        del org_id
        return self._c.call(
            "POST",
            "/internal/v1/governance",
            require_principal(),
            json_body={
                "kind": kind,
                "target_id": target_id,
                "reason_code": reason_code,
                "workspace_id": workspace_id,
            },
            extra=_actor_claim(actor.authenticator_id, actor.step_up_at),
        )

    def _decide(self, actor: Actor, request_id: str, action: str) -> dict[str, Any]:
        return self._c.call(
            "POST",
            f"/internal/v1/governance/{request_id}/{action}",
            require_principal(),
            extra=_actor_claim(actor.authenticator_id, actor.step_up_at),
        )

    def approve(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "approve")

    def reject(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "reject")

    def cancel(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "cancel")

    def veto(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "veto")


class ScopeClient:
    """`ScopeAdmin` over HTTP (matters, grants, walls, emergency access, break-glass, reviews)."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def list_matters(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/scope/matters", p)

    def create_matter(self, p: Principal, label: str, kind: str) -> dict[str, Any]:
        return self._c.call(
            "POST", "/internal/v1/scope/matters", p, json_body={"label": label, "kind": kind}
        )

    def grant(
        self,
        p: Principal,
        matter_id: str,
        user_id: str,
        max_tier: int,
        expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            f"/internal/v1/scope/matters/{matter_id}/grants",
            p,
            json_body={"user_id": user_id, "max_tier": max_tier, "expires_at": _iso(expires_at)},
        )

    def revoke_grant(self, p: Principal, matter_id: str, user_id: str) -> None:
        self._c.call("DELETE", f"/internal/v1/scope/matters/{matter_id}/grants/{user_id}", p)

    def create_wall(
        self, p: Principal, matter_id: str, user_id: str, reason_code: str
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            f"/internal/v1/scope/matters/{matter_id}/walls",
            p,
            json_body={"user_id": user_id, "reason_code": reason_code},
        )

    def request_emergency(
        self, p: Principal, matter_id: str, reason_code: str, note: str
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            "/internal/v1/scope/emergency",
            p,
            json_body={"matter_id": matter_id, "reason_code": reason_code, "note": note},
        )

    def end_exception(self, p: Principal, exception_id: str) -> None:
        self._c.call("DELETE", f"/internal/v1/scope/emergency/{exception_id}", p)

    def start_break_glass(
        self, p: Principal, reason: str, step_up_at: datetime | None
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            "/internal/v1/scope/break-glass",
            p,
            json_body={"reason": reason},
            extra=_actor_claim(None, step_up_at),
        )

    def end_break_glass(self, p: Principal, session_id: str) -> None:
        self._c.call("DELETE", f"/internal/v1/scope/break-glass/{session_id}", p)

    def list_reviews(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/scope/reviews", p)

    def close_review(self, p: Principal, task_id: str, outcome: str) -> None:
        self._c.call(
            "POST", f"/internal/v1/scope/reviews/{task_id}/close", p, json_body={"outcome": outcome}
        )


class ListsClient:
    """`identity.lists_api.ScopeLists` over HTTP (task 23.4): walls, break-glass, matters, emergency access and the
    admin drawer."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def list_walls(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/lists/walls", p)

    def list_break_glass(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/lists/break-glass", p)

    def get_matter(self, p: Principal, matter_id: str) -> dict[str, Any]:
        return self._c.call("GET", f"/internal/v1/lists/matters/{matter_id}", p)

    def update_matter(self, p: Principal, matter_id: str, label: str) -> dict[str, Any]:
        return self._c.call(
            "PATCH", f"/internal/v1/lists/matters/{matter_id}", p, json_body={"label": label}
        )

    def close_matter(self, p: Principal, matter_id: str) -> dict[str, Any]:
        return self._c.call("DELETE", f"/internal/v1/lists/matters/{matter_id}", p)

    def list_emergency(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", "/internal/v1/lists/emergency", p)

    def admin_detail(self, p: Principal, membership_id: str) -> dict[str, Any]:
        return self._c.call("GET", f"/internal/v1/lists/org/admins/{membership_id}", p)


class QuotasPolicyClient:
    """`identity.quotas_api.QuotaAdmin` and `identity.policy_api.WorkspacePolicy` over HTTP (task 23.6)."""

    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def org_quotas(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/quotas/org", p)

    def set_admin_quotas(
        self,
        p: Principal,
        membership_id: str,
        workspace: dict[str, Any] | None,
        tenant: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return self._c.call(
            "PUT",
            f"/internal/v1/quotas/org/admins/{membership_id}",
            p,
            json_body={"workspace": workspace, "tenant": tenant},
        )

    def get_policy(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", "/internal/v1/workspace/policy", p)

    def update_policy(self, p: Principal, changes: dict[str, Any]) -> dict[str, Any]:
        return self._c.call("PATCH", "/internal/v1/workspace/policy", p, json_body=changes)
