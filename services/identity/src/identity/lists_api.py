"""Workspace admin lists (task 23.4; blueprint 5.4 to 5.8, 15.4, 15.6, 15.7; R-6.9, R-7, R-8, R-72.1, R-74.1, R-75.2).

`ScopeLists` reads what `identity.scope_admin.ScopeAdmin` writes, with the same scope rules (`_require_admin`,
`_require_tenant`): every query is bound to the caller's own workspace or organization, never to an ID from the
request alone, and anything outside it answers the same 404 as a missing row.

* walls: the workspace admin sees the workspace's walls, except one on themselves (the walled user sees only "no
  access", R-6.9); the Super Admin, second approver of `wall_lift`, sees opaque rows (wall ID, reason code, request
  state) of open lift requests only, read from `governance_requests`, never from `matter_walls`;
* break-glass: the admin's sessions of the last 30 days with their expiry;
* matters: one matter with its grants and live wall count, rename, and close (`DELETE`: `closed_at` is set and the
  grants end; walls, exceptions and documents stay, so closing never widens access);
* emergency access: a tenant sees their own exceptions (with their note); the admin sees the workspace's;
* admin drawer: one admin's counts only (tenants and usage from `workspace_usage`, as Manage Admins reads them, R-3.3),
  last active and the membership status history from `membership_transitions` (migration 0032). Never a tenant's
  identity.

Internal routes (identity deployable, `SERVICE_TRANSPORT=http`; `lists_router` is included by `identity.api`):

    GET    /internal/v1/lists/walls
    GET    /internal/v1/lists/break-glass
    GET    /internal/v1/lists/matters/{matter_id}
    PATCH  /internal/v1/lists/matters/{matter_id}        {label}
    DELETE /internal/v1/lists/matters/{matter_id}
    GET    /internal/v1/lists/emergency
    GET    /internal/v1/lists/org/admins/{membership_id}
"""

# No `from __future__ import annotations`: route signatures use the local alias `Who`, which FastAPI must resolve.

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

import lmqa_audit
from identity.scope_admin import ConnFactory, _require_admin, _require_tenant
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import BadRequest, NotFound
from lmqa_models.principal import Principal, wire_status

# The fixed reason list of the Manage Admins and Manage Tenants row actions (R-81.3). The code goes to audit
# metadata; the optional note only to the sealed payload (R-60.5).
MEMBERSHIP_REASONS = frozenset(
    {
        "identity_verified",
        "policy_violation",
        "security_concern",
        "left_organization",
        "role_change",
        "inactive",
        "duplicate_account",
        "user_request",
        "other",
    }
)
NOTE_MAX = 1000
OPEN_REQUEST_STATES = ("requested", "approved", "waiting", "executable")
RECENT = timedelta(days=30)


def check_reason(reason_code: str | None, note: str | None) -> dict[str, Any] | None:
    """Validate a row-action reason; returns the sealed content for the note (None without one)."""
    if reason_code is not None and reason_code not in MEMBERSHIP_REASONS:
        raise BadRequest("Choose a reason from the list.")
    text = (note or "").strip()
    if len(text) > NOTE_MAX:
        raise BadRequest(f"The note must be at most {NOTE_MAX} characters.")
    return {"note": text} if text else None


def _require_super_admin(p: Principal) -> str:
    m = p.membership
    if not m or m.role != "super_admin" or not m.active:
        raise NotFound("not found")
    return m.org_id


def _effective(state: str, expires_at: datetime | None, now: datetime) -> str:
    """`active` past its expiry reads as `expired` before the minute sweep catches up."""
    if state == "active" and expires_at is not None and expires_at <= now:
        return "expired"
    return state


class ScopeLists:
    def __init__(self, conn: ConnFactory) -> None:
        self._conn = conn

    # --- walls (R-6.9) ---------------------------------------------------------------------------------------

    def list_walls(self, p: Principal) -> list[dict[str, Any]]:
        m = p.membership
        if m is not None and m.role == "super_admin":
            return self._opaque_walls(p)
        _, ws = _require_admin(p)
        with self._conn() as conn:
            rows = conn.execute(
                "select w.id, w.matter_id, m.label as matter_label, m.kind as matter_kind, w.user_id,"
                " w.reason_code, w.effective_from, w.lifted_at, lr.id as lift_request_id,"
                " lr.state as lift_request_state"
                " from matter_walls w join matters m on m.id = w.matter_id"
                " left join lateral (select g.id, g.state from governance_requests g"
                "   where g.kind = 'wall_lift' and g.target_id = w.id order by g.created_at desc limit 1) lr"
                "   on true"
                " where w.workspace_id = %s and w.user_id <> %s"
                " order by (w.lifted_at is null) desc, w.effective_from desc",
                [ws, p.user_id],
            ).fetchall()
        return [dict(r) for r in rows]

    def _opaque_walls(self, p: Principal) -> list[dict[str, Any]]:
        org_id = _require_super_admin(p)
        with self._conn() as conn:
            rows = conn.execute(
                "select target_id as id, reason_code, id as lift_request_id, state as lift_request_state"
                " from governance_requests where org_id = %s and kind = 'wall_lift' and state = any(%s)"
                " order by created_at desc",
                [org_id, list(OPEN_REQUEST_STATES)],
            ).fetchall()
        return [dict(r) for r in rows]

    # --- break-glass (R-8) -----------------------------------------------------------------------------------

    def list_break_glass(self, p: Principal) -> list[dict[str, Any]]:
        _, ws = _require_admin(p)
        now = datetime.now(UTC)
        with self._conn() as conn:
            rows = conn.execute(
                "select id, state, reason, created_at, expires_at, revoked_at from break_glass_sessions"
                " where workspace_id = %s and admin_user_id = %s and created_at > %s"
                " order by created_at desc limit 50",
                [ws, p.user_id, now - RECENT],
            ).fetchall()
        return [{**dict(r), "state": _effective(r["state"], r["expires_at"], now)} for r in rows]

    # --- matters (R-74.1) ------------------------------------------------------------------------------------

    def get_matter(self, p: Principal, matter_id: str) -> dict[str, Any]:
        _, ws = _require_admin(p)
        with self._conn() as conn:
            row = conn.execute(
                "select id, label, kind, created_at, closed_at,"
                " (select count(*) from matter_walls w where w.matter_id = m.id and w.lifted_at is null) as walls"
                " from matters m where m.id = %s and m.workspace_id = %s",
                [matter_id, ws],
            ).fetchone()
            if not row:
                raise NotFound("not found")
            grants = conn.execute(
                "select user_id, max_tier, expires_at, granted_at from matter_grants where matter_id = %s"
                " order by granted_at",
                [matter_id],
            ).fetchall()
        return {**dict(row), "grants": [dict(g) for g in grants]}

    def update_matter(self, p: Principal, matter_id: str, label: str) -> dict[str, Any]:
        org_id, ws = _require_admin(p)
        label = label.strip()
        if not 1 <= len(label) <= 200:
            raise BadRequest("invalid matter")
        with self._conn() as conn:
            row = conn.execute(
                "update matters set label = %s where id = %s and workspace_id = %s and closed_at is null"
                " returning id, label, kind, created_at, closed_at",
                [label, matter_id, ws],
            ).fetchone()
            if not row:
                raise NotFound("not found")
            lmqa_audit.append(
                conn,
                org_id=org_id,
                workspace_id=ws,
                actor_id=p.user_id,
                action="matter.updated",
                target_type="matter",
                target_id=matter_id,
                # The label itself may name a patient: not in metadata (R-60.5).
                payload={"field": "label"},
            )
        return dict(row)

    def close_matter(self, p: Principal, matter_id: str) -> dict[str, Any]:
        org_id, ws = _require_admin(p)
        with self._conn() as conn:
            row = conn.execute(
                "update matters set closed_at = now() where id = %s and workspace_id = %s and closed_at is null"
                " returning id, closed_at",
                [matter_id, ws],
            ).fetchone()
            if not row:
                raise NotFound("not found")
            ended = conn.execute(
                "delete from matter_grants where matter_id = %s and workspace_id = %s",
                [matter_id, ws],
            ).rowcount
            lmqa_audit.append(
                conn,
                org_id=org_id,
                workspace_id=ws,
                actor_id=p.user_id,
                action="matter.closed",
                target_type="matter",
                target_id=matter_id,
                payload={"grants_ended": ended},
            )
        return {**dict(row), "status": "closed", "grants_ended": ended}

    # --- emergency access (R-7, R-75.2) ----------------------------------------------------------------------

    def list_emergency(self, p: Principal) -> list[dict[str, Any]]:
        m = p.membership
        own = m is not None and m.role == "tenant"
        _, ws = _require_tenant(p) if own else _require_admin(p)
        now = datetime.now(UTC)
        with self._conn() as conn:
            rows = conn.execute(
                "select e.id, e.matter_id, m.label as matter_label, e.user_id, e.reason_code, e.state,"
                " e.tier_cap, e.created_at, e.expires_at, e.revoked_at, e.review_state, e.review_due_at, e.note"
                " from access_exceptions e join matters m on m.id = e.matter_id"
                " where e.workspace_id = %s and (%s::uuid is null or e.user_id = %s::uuid)"
                " order by e.created_at desc limit 100",
                [ws, p.user_id if own else None, p.user_id if own else None],
            ).fetchall()
        # The note is the tenant's own free text: shown back to them, not listed for the admin here.
        return [
            {
                **{k: v for k, v in dict(r).items() if own or k != "note"},
                "state": _effective(r["state"], r["expires_at"], now),
            }
            for r in rows
        ]

    # --- admin drawer (R-72.1, R-81.3) -----------------------------------------------------------------------

    def admin_detail(self, p: Principal, membership_id: str) -> dict[str, Any]:
        org_id = _require_super_admin(p)
        with self._conn() as conn:
            row = conn.execute(
                "select m.id, m.status, m.state_reason, m.owner_linked, m.created_at, m.decided_at,"
                " u.last_seen_at as last_active, w.id as workspace_id, w.name as workspace_name,"
                " w.status as workspace_status, coalesce(wu.tenants, 0) as tenants,"
                " coalesce(wu.documents, 0) as documents, coalesce(wu.queries, 0) as queries,"
                " wu.refreshed_at as usage_refreshed_at"
                " from memberships m join users u on u.id = m.user_id join workspaces w on w.id = m.workspace_id"
                " left join workspace_usage wu on wu.workspace_id = w.id"
                " where m.id = %s and m.org_id = %s and m.role = 'admin'",
                [membership_id, org_id],
            ).fetchone()
            if not row:
                raise NotFound("not found")
            history = self._history(conn, row)
        # Document and question counts are the frozen `usage_counts` feature, as in Manage Admins.
        hidden = set() if feature_enabled("usage_counts") else {"documents", "queries"}
        return {
            **{k: v for k, v in dict(row).items() if k not in hidden},
            "status": wire_status(row["status"]),
            # No 30-day token source is readable in the Super Admin's scope: `workspace_usage` holds totals only
            # and the per-query token counts are content-plane rows (R-3.3).
            "tokens_30d": None,
            "history": history,
        }

    @staticmethod
    def _history(conn: Any, membership: Any) -> list[dict[str, Any]]:
        """The lifecycle transition log (migration 0032). Before it is applied, or for a row that predates it, the
        request and the latest decision are read from the membership itself (`source: membership`)."""
        logged = conn.execute("select to_regclass('public.membership_transitions') as t").fetchone()
        if logged and logged["t"]:
            rows = conn.execute(
                "select from_status, to_status, state_reason, actor_kind, at from membership_transitions"
                " where membership_id = %s order by at, id",
                [membership["id"]],
            ).fetchall()
            if rows:
                return [
                    {
                        **dict(r),
                        "from_status": wire_status(r["from_status"]) if r["from_status"] else None,
                        "to_status": wire_status(r["to_status"]),
                        "source": "log",
                    }
                    for r in rows
                ]
        out = [
            {
                "from_status": None,
                "to_status": "pending",
                "state_reason": None,
                "actor_kind": "member",
                "at": membership["created_at"],
                "source": "membership",
            }
        ]
        if membership["decided_at"] and membership["status"] != "pending_approval":
            out.append(
                {
                    "from_status": None,
                    "to_status": wire_status(membership["status"]),
                    "state_reason": membership["state_reason"],
                    "actor_kind": None,
                    "at": membership["decided_at"],
                    "source": "membership",
                }
            )
        return out


# ---------------------------------------------------------------------------------------------------- routes
class MatterPatch(BaseModel):
    label: str = Field(max_length=200)


def lists_router(conn: ConnFactory, caller: Callable[..., Principal]) -> APIRouter:
    """The internal routes above; `caller` is `identity.api`'s dependency that rebuilds the principal from the
    verified context token (R-1.10)."""
    lists = ScopeLists(conn)
    router = APIRouter()
    Who = Annotated[Principal, Depends(caller)]

    @router.get("/internal/v1/lists/walls")
    def walls(p: Who) -> list[dict[str, Any]]:
        return lists.list_walls(p)

    @router.get("/internal/v1/lists/break-glass")
    def break_glass(p: Who) -> list[dict[str, Any]]:
        return lists.list_break_glass(p)

    @router.get("/internal/v1/lists/matters/{matter_id}")
    def matter_get(p: Who, matter_id: str) -> dict[str, Any]:
        return lists.get_matter(p, matter_id)

    @router.patch("/internal/v1/lists/matters/{matter_id}")
    def matter_patch(p: Who, matter_id: str, body: MatterPatch) -> dict[str, Any]:
        return lists.update_matter(p, matter_id, body.label)

    @router.delete("/internal/v1/lists/matters/{matter_id}")
    def matter_close(p: Who, matter_id: str) -> dict[str, Any]:
        return lists.close_matter(p, matter_id)

    @router.get("/internal/v1/lists/emergency")
    def emergency(p: Who) -> list[dict[str, Any]]:
        return lists.list_emergency(p)

    @router.get("/internal/v1/lists/org/admins/{membership_id}")
    def admin_detail(p: Who, membership_id: str) -> dict[str, Any]:
        return lists.admin_detail(p, membership_id)

    return router
