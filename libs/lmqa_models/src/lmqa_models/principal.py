"""The resolved caller. Built from the database on every request, never from token claims (blueprint 8)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Membership:
    id: str
    role: str  # super_admin | admin | tenant
    status: str  # pending_approval | active | rejected | suspended | removed (6.2)
    org_id: str
    org_name: str
    org_kind: str
    org_status: str
    workspace_id: str | None
    workspace_name: str | None
    workspace_status: str | None
    # R-9.2: the workspace's active admin is the organization owner's second identity (disclosed to tenants).
    owner_linked_admin: bool = False
    # What the caller can see (`memberships.scope_hash`, `scope_version`, maintained by triggers, 16.2) and the
    # revocation counter; they key the answer cache (R-37.2). '' means no scope event has happened yet.
    scope_hash: str = ""
    scope_version: int = 0
    principal_version: int = 0

    @property
    def active(self) -> bool:
        return (
            self.status == "active"
            and self.org_status == "active"
            and (self.workspace_id is None or self.workspace_status == "active")
        )


@dataclass(frozen=True)
class Principal:
    user_id: str
    sub: str
    email: str | None
    name: str | None
    membership: Membership | None

    @property
    def role(self) -> str | None:
        return self.membership.role if self.membership else None


@dataclass(frozen=True)
class Actor:
    """A human acting on a governance request: a customer user or an operator, with their step-up proof.
    Shared by the gateway, which builds it from the verified token, and identity's `GovernanceService`."""

    id: str
    kind: str  # user | operator
    roles: frozenset[str]
    authenticator_id: str | None = None
    step_up_at: datetime | None = None


def wire_status(status: str) -> str:
    """The membership state as the MVP API and frontend name it: section 6.2 `pending_approval` is `pending`."""
    return "pending" if status == "pending_approval" else status


def me_view(p: Principal) -> dict[str, Any]:
    """`GET /v1/me` without the feature list: the caller and their membership, from the resolved principal only."""
    m = p.membership
    membership = None
    if m is not None:
        membership = {
            "id": m.id,
            "role": m.role,
            "status": wire_status(m.status),
            "active": m.active,
            "organization": {
                "id": m.org_id,
                "name": m.org_name,
                "kind": m.org_kind,
                "status": m.org_status,
            },
            "workspace": None
            if m.workspace_id is None
            else {
                "id": m.workspace_id,
                "name": m.workspace_name,
                "status": m.workspace_status,
                "owner_linked_admin": m.owner_linked_admin,
            },
        }
    return {
        "user": {"id": p.user_id, "email": p.email, "name": p.name},
        "membership": membership,
    }
