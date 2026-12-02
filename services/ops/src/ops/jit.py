"""Just-in-time operator access (blueprint 14.3, 14.4, R-67, R-68, G9.7).

Grants follow the `access_session` state machine: requested -> approved | denied, approved -> active (the requester
activates it), active -> expired | revoked.

* Operators hold no standing access. A grant is requested with a reason and a ticket and approved by someone other
  than the requester: a `security_officer` or `operator_sre` for infrastructure, the organization's Super Admin for
  control-plane metadata, the workspace admin for content (R-67.1 to R-67.3). Nobody approves or denies their own
  request (here and by database CHECKs).
* Session lengths (R-67.4): infrastructure 4 h by default and 24 h at most, control plane 4 h and 8 h, content 1 h
  and 4 h. The length counts from activation. An approval unused for 24 hours cannot be activated, and there is no
  extension: renewal is a new request and a new approval.
* If the customer cannot be reached, nothing here lets an operator approve control or content access, so only
  infrastructure stabilization remains possible (R-67.7).
* Every step is written to the customer organization's audit chain, so the customer sees it (R-67.6).
* `ops_metadata_ro`, the only database role an infrastructure session gets, has no policy on content tables.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import lmqa_audit
from lmqa_models.errors import BadRequest, Conflict, Forbidden, NotFound
from lmqa_models.policy import Policy

ConnFactory = Callable[[], AbstractContextManager[Any]]
PLANES = ("infrastructure", "control", "content")
HOUR = 3600
# R-67.4 default session lengths; the maximums are policy (`operator_*_max`, Appendix C).
DEFAULT_SECONDS = {"infrastructure": 4 * HOUR, "control": 4 * HOUR, "content": 1 * HOUR}
APPROVAL_UNUSED_LIMIT = 24 * HOUR

# R-66.2: the operator roles. Roles come from ops.operator_accounts, never from token claims.
OPERATOR_ROLES = frozenset(
    {"operator_sre", "operator_support", "security_officer", "key_custodian", "operator_admin"}
)
INFRA_REQUESTERS = frozenset({"operator_sre", "security_officer"})
INFRA_APPROVERS = frozenset({"operator_sre", "security_officer"})
CUSTOMER_PLANE_REQUESTERS = frozenset({"operator_support"})


@dataclass(frozen=True)
class Operator:
    id: str
    roles: frozenset[str]
    authenticator_id: str | None = None
    step_up_at: datetime | None = None


class JitAccess:
    def __init__(self, conn: ConnFactory, policy: Policy) -> None:
        self._conn = conn
        self._policy = policy

    def _max(self, plane: str) -> int:
        return {
            "infrastructure": self._policy.operator_infrastructure_max,
            "control": self._policy.operator_control_max,
            "content": self._policy.operator_content_max,
        }[plane]

    def request(  # noqa: PLR0913 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        op: Operator,
        *,
        org_id: str,
        plane: str,
        reason: str,
        ticket: str,
        workspace_id: str | None = None,
        hours: float | None = None,
    ) -> dict[str, Any]:
        if plane not in PLANES:
            raise BadRequest("unknown plane")
        if plane == "infrastructure" and not op.roles & INFRA_REQUESTERS:
            raise Forbidden("infrastructure access is for operator_sre or security_officer")
        if plane in {"control", "content"} and not op.roles & CUSTOMER_PLANE_REQUESTERS:
            raise Forbidden("customer-plane access is for operator_support")
        if plane == "content" and not workspace_id:
            raise BadRequest("content access names one workspace")
        wanted = DEFAULT_SECONDS[plane] if hours is None else int(hours * HOUR)
        if wanted > self._max(plane):
            raise BadRequest(f"{plane} access is limited to {self._max(plane) // HOUR} hours")
        with self._conn() as conn:
            row = conn.execute(
                "insert into ops.operator_access_grants (operator_id, org_id, workspace_id, plane, reason, ticket_ref,"
                " requested_seconds) values (%s, %s, %s, %s, %s, %s, %s) returning *",
                [op.id, org_id, workspace_id, plane, reason, ticket, wanted],
            ).fetchone()
            lmqa_audit.append(
                conn,
                org_id=org_id,
                workspace_id=workspace_id,
                action="operator.access_requested",
                target_type="operator_grant",
                target_id=row["id"],
                payload={"plane": plane, "ticket": ticket, "seconds": wanted},
            )
        return dict(row)

    def list(self, *, state: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "select id, operator_id, org_id, workspace_id, plane, ticket_ref, state, requested_seconds,"
                " created_at, approved_at, starts_at, expires_at, revoked_at from ops.operator_access_grants"
                " where (%s::text is null or state = %s) order by created_at desc limit %s",
                [state, state, limit],
            ).fetchall()
        return [dict(r) for r in rows]

    def approve_as_operator(self, approver: Operator, grant_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            g = self._grant(conn, grant_id)
            if g["plane"] != "infrastructure":
                raise Forbidden("customer-plane access is approved by the customer")
            if str(g["operator_id"]) == approver.id:
                raise Forbidden("an operator cannot approve their own access")
            if not approver.roles & INFRA_APPROVERS:
                raise Forbidden("needs security_officer or operator_sre")
            return self._approve(conn, g, approved_by=approver.id)

    def approve_as_customer(
        self,
        grant_id: str,
        *,
        customer_user_id: str,
        customer_role: str,
        customer_org_id: str,
        customer_workspace_id: str | None,
    ) -> dict[str, Any]:
        with self._conn() as conn:
            g = self._grant(conn, grant_id)
            if g["plane"] == "infrastructure":
                raise Forbidden("infrastructure access is approved by an operator")
            if str(g["org_id"]) != str(customer_org_id):
                raise NotFound("not found")
            if g["plane"] == "control" and customer_role != "super_admin":
                raise Forbidden("control-plane access is approved by the Super Admin")
            if g["plane"] == "content" and (
                customer_role != "admin" or str(g["workspace_id"]) != str(customer_workspace_id)
            ):
                raise Forbidden("content access is approved by the workspace admin")
            return self._approve(conn, g, customer_approved_by=customer_user_id)

    # ------------------------------------------------------------------ the customer's side (task 23.6, R-67.2, R-67.3)
    @staticmethod
    def _customer_plane(role: str) -> str:
        """The Super Admin decides control-plane metadata access; the workspace admin decides content access."""
        plane = {"super_admin": "control", "admin": "content"}.get(role)
        if plane is None:
            raise NotFound("not found")
        return plane

    def list_for_customer(
        self, *, org_id: str, role: str, workspace_id: str | None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """The requests the caller decides: control-plane for the organization (Super Admin) or content for the
        caller's workspace (admin). The operator is an opaque account ID; the reason and ticket are shown so the
        customer can decide."""
        plane = self._customer_plane(role)
        with self._conn() as conn:
            rows = conn.execute(
                "select id, operator_id, plane, reason, ticket_ref, state, requested_seconds, created_at,"
                " approved_at, starts_at, expires_at, revoked_at, customer_approved_by, denied_by"
                " from ops.operator_access_grants where org_id = %s and plane = %s"
                " and (%s::text <> 'content' or workspace_id = %s::uuid)"
                " order by created_at desc limit %s",
                [org_id, plane, plane, workspace_id, max(1, min(limit, 500))],
            ).fetchall()
        return [dict(r) for r in rows]

    def decide_as_customer(  # noqa: PLR0913 - the customer principal's parts
        self,
        grant_id: str,
        action: str,
        *,
        customer_user_id: str,
        customer_role: str,
        customer_org_id: str,
        customer_workspace_id: str | None,
    ) -> dict[str, Any]:
        """`approve`, `deny` (requested) or `revoke` (active). A grant outside the caller's plane, organization or
        workspace is the same 404 as a missing one. Every decision goes to the customer's audit chain (R-67.6)."""
        plane = self._customer_plane(customer_role)
        if action not in {"approve", "deny", "revoke"}:
            raise NotFound("not found")
        with self._conn() as conn:
            g = self._grant(conn, grant_id)
            if (
                g["plane"] != plane
                or str(g["org_id"]) != str(customer_org_id)
                or (plane == "content" and str(g["workspace_id"]) != str(customer_workspace_id))
            ):
                raise NotFound("not found")
            if action == "approve":
                return self._approve(conn, g, customer_approved_by=customer_user_id)
            if action == "deny":
                if g["state"] != "requested":
                    raise Conflict(f"grant is {g['state']}")
                row = conn.execute(
                    "update ops.operator_access_grants set state = 'denied', denied_by = %s where id = %s"
                    " returning *",
                    [customer_user_id, grant_id],
                ).fetchone()
                self._audit(
                    conn, g, "operator.access_denied", {"plane": plane}, actor_id=customer_user_id
                )
                return dict(row)
            if g["state"] != "active":
                raise Conflict(f"grant is {g['state']}")
            row = conn.execute(
                "update ops.operator_access_grants set state = 'revoked', revoked_at = now() where id = %s"
                " returning *",
                [grant_id],
            ).fetchone()
            self._audit(
                conn, g, "operator.access_revoked", {"plane": plane}, actor_id=customer_user_id
            )
            return dict(row)

    def deny(self, actor: Operator, grant_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            g = self._grant(conn, grant_id)
            if str(g["operator_id"]) == actor.id:
                raise Forbidden("an operator cannot decide their own access")
            if g["plane"] != "infrastructure":
                raise Forbidden("customer-plane access is decided by the customer")
            if not actor.roles & INFRA_APPROVERS:
                raise Forbidden("needs security_officer or operator_sre")
            if g["state"] != "requested":
                raise Conflict(f"grant is {g['state']}")
            row = conn.execute(
                "update ops.operator_access_grants set state = 'denied', denied_by = %s where id = %s returning *",
                [actor.id, grant_id],
            ).fetchone()
            self._audit(conn, g, "operator.access_denied", {"by": actor.id})
        return dict(row)

    def activate(self, op: Operator, grant_id: str) -> dict[str, Any]:
        """The requester starts an approved session; the clock starts now (R-67.4)."""
        now = datetime.now(UTC)
        with self._conn() as conn:
            g = self._grant(conn, grant_id)
            if str(g["operator_id"]) != op.id:
                raise Forbidden("only the requester activates a grant")
            if g["state"] != "approved":
                raise Conflict(f"grant is {g['state']}")
            if g["approved_at"] is None or now - g["approved_at"] > timedelta(
                seconds=APPROVAL_UNUSED_LIMIT
            ):
                raise Conflict("the approval was unused for 24 hours; request access again")
            seconds = min(
                int(g["requested_seconds"] or DEFAULT_SECONDS[g["plane"]]), self._max(g["plane"])
            )
            row = conn.execute(
                "update ops.operator_access_grants set state = 'active', starts_at = now(),"
                " expires_at = now() + make_interval(secs => %s) where id = %s returning *",
                [seconds, grant_id],
            ).fetchone()
            self._audit(
                conn,
                g,
                "operator.access_granted",
                {"plane": g["plane"], "expires_at": row["expires_at"].isoformat()},
            )
        return dict(row)

    def revoke(self, grant_id: str, actor: str) -> None:
        with self._conn() as conn:
            g = self._grant(conn, grant_id)
            if g["state"] != "active":
                raise Conflict(f"grant is {g['state']}")
            conn.execute(
                "update ops.operator_access_grants set state = 'revoked', revoked_at = now() where id = %s",
                [grant_id],
            )
            self._audit(conn, g, "operator.access_revoked", {"by": actor})

    def expire_due(self) -> int:
        with self._conn() as conn:
            rows = conn.execute(
                "update ops.operator_access_grants set state = 'expired' where state = 'active' and expires_at <= now()"
                " returning id, org_id, workspace_id"
            ).fetchall()
            for r in rows:
                self._audit(conn, r, "operator.access_expired", {})
        return len(rows)

    def active_grant(
        self, operator_id: str, org_id: str, plane: str, workspace_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "select * from ops.operator_access_grants where operator_id = %s and org_id = %s and plane = %s"
                " and (%s::uuid is null or workspace_id = %s::uuid)"
                " and state = 'active' and expires_at > now() order by expires_at desc limit 1",
                [operator_id, org_id, plane, workspace_id, workspace_id],
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _grant(conn: Any, grant_id: str) -> dict[str, Any]:
        g = conn.execute(
            "select * from ops.operator_access_grants where id = %s for update", [grant_id]
        ).fetchone()
        if not g:
            raise NotFound("not found")
        return dict(g)

    @staticmethod
    def _audit(
        conn: Any, g: Any, action: str, payload: dict[str, Any], *, actor_id: str | None = None
    ) -> None:
        lmqa_audit.append(
            conn,
            org_id=g["org_id"],
            workspace_id=g["workspace_id"],
            actor_id=actor_id,
            action=action,
            target_type="operator_grant",
            target_id=g["id"],
            payload=payload,
        )

    def _approve(self, conn: Any, g: dict[str, Any], **who: str) -> dict[str, Any]:
        if g["state"] != "requested":
            raise Conflict(f"grant is {g['state']}")
        sets = ", ".join(f"{k} = %s" for k in who)
        row = conn.execute(
            f"update ops.operator_access_grants set state = 'approved', approved_at = now(), {sets}"  # noqa: S608 - column names are keyword args from this module; values bound
            " where id = %s returning *",
            [*who.values(), g["id"]],
        ).fetchone()
        by = next(iter(who.values()))
        self._audit(
            conn,
            g,
            "operator.access_approved",
            {"plane": g["plane"], "by": by},
            actor_id=by if "customer_approved_by" in who else None,
        )
        return dict(row)
