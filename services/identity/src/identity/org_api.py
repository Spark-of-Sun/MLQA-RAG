"""Organization settings, workspaces and email-bound invites for the Super Admin (task 23.1; R-12, R-16, R-18.1,
R-72.1; blueprint 7.6, 7.8, 15.4).

`OrgAdmin` is the logic, called in process by `gateway_inprocess.org` and over HTTP through the internal routes
below (`gateway.clients.org`). Every call runs in the Super Admin's database context (16_super_admin.sql), so only
the caller's organization, its workspaces' metadata and its join codes are reachable; no tenant row or content.

    GET    /internal/v1/org                          organization metadata, state and settings
    PATCH  /internal/v1/org/settings                 {approval_mode?, retention_days?, deployment_type?, data_region?,
                                                     sso_connection?, delivery_mode?, on_fail?}
    GET    /internal/v1/org/workspaces               metadata and state only
    GET    /internal/v1/org/workspaces/{workspace}
    POST   /internal/v1/org/invites                  {kind: admin | successor, email, workspace?}: the code, once

Invites (R-16.2, R-18.1): a 64-character code of kind `admin_invite` or `successor`, one use, stored as the keyed
HMAC of kind and code plus the keyed blind index of the normalized invitee email (never the email). `join-admin`
accepts it only for a caller whose email has the same blind index (`IdentityService._check_invite`). Audit
metadata carries IDs and kind names only (R-60.5).
"""

# No `from __future__ import annotations`: route signatures use the local alias `Who`, which FastAPI must resolve.

import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, Depends
from psycopg import sql
from pydantic import BaseModel, Field

import lmqa_audit
from identity.saga import DATA_REGIONS, DEPLOYMENT_TYPES
from identity.service import IdentityService, jsonable
from lmqa_db import Claims
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import BadRequest, Conflict, NotFound, Unavailable
from lmqa_models.principal import Principal
from lmqa_security import codes

# API kind -> join_codes.kind (db/migrations/0029_org_settings_invites.sql).
INVITE_KINDS: dict[str, codes.Kind] = {"admin": "admin_invite", "successor": "successor"}
# One use; 7 days (assumed default: blueprint 7.6 sets no invite expiry).
INVITE_TTL = timedelta(days=7)
INVITE_MAX_USES = 1
APPROVAL_MODES = ("manual", "invite_only")
DELIVERY_MODES = ("sentence", "buffered")
ON_FAIL = ("strip", "regenerate")
RETENTION_DAYS = (365, 36_500)  # assumed bounds: at least one year, at most 100 years
SSO_CONNECTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")
EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{2,63}")
# PATCH field -> organizations column.
SETTINGS_COLUMNS = {
    "approval_mode": "approval_mode",
    "retention_days": "retention_days",
    "deployment_type": "kind",
    "data_region": "region",
    "sso_connection": "sso_connection",
    "delivery_mode": "default_delivery_mode",
    "on_fail": "default_on_fail",
}
ORG_SQL = """
    select id, name, kind as deployment_type, status, region as data_region, deployment as tenancy, approval_mode,
           retention_days, legal_hold, sso_connection, default_delivery_mode as delivery_mode,
           default_on_fail as on_fail, created_at, state_changed_at
    from organizations where id = %s
"""
WORKSPACES_SQL = """
    select w.id, w.name, w.status, w.created_at, w.state_changed_at, w.frozen_at, w.sealed_at, w.legal_hold,
           w.delivery_mode, w.on_fail,
           (select a.status from memberships a where a.workspace_id = w.id and a.role = 'admin'
              and a.status in ('pending_approval', 'active', 'suspended') limit 1) as admin_status
    from workspaces w where w.org_id = %s
"""


def _uuid(value: str | None) -> str | None:
    """An opaque ID from a path or body; anything else is the same 404 as a missing row (R-70.1)."""
    if value is None:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise NotFound("Not found") from None


class OrgAdmin:
    def __init__(self, identity: IdentityService) -> None:
        self._identity = identity
        self._db = identity._db

    @staticmethod
    def _org_id(p: Principal) -> str:
        m = p.membership
        if m is None or m.role != "super_admin" or not m.active:
            raise NotFound("Not found")
        return m.org_id

    # ------------------------------------------------------------------ organization
    def org(self, p: Principal) -> dict[str, Any]:
        org_id = self._org_id(p)
        with self._db.as_service("identity", p) as conn:
            row = conn.execute(ORG_SQL, [org_id]).fetchone()
        if row is None:
            raise NotFound("Not found")
        out = jsonable(row)
        # R-12: keys and data are pinned to the deployment type and region when the organization is provisioned.
        fixed = row["status"] != "pending"
        out["editable"] = {"deployment_type": not fixed, "data_region": not fixed}
        return out

    def update_settings(self, p: Principal, changes: dict[str, Any]) -> dict[str, Any]:  # noqa: C901, PLR0912 - one check per field
        org_id = self._org_id(p)
        unknown = set(changes) - set(SETTINGS_COLUMNS)
        if unknown:
            raise BadRequest(f"Unknown settings: {', '.join(sorted(unknown))}.")
        if not changes:
            return self.org(p)
        for name, value in changes.items():
            if value is None and name != "sso_connection":
                raise BadRequest(f"{name} cannot be empty.")
        allowed = {
            "approval_mode": APPROVAL_MODES,
            "deployment_type": DEPLOYMENT_TYPES,
            "data_region": DATA_REGIONS,
            "delivery_mode": DELIVERY_MODES,
            "on_fail": ON_FAIL,
        }
        for name, values in allowed.items():
            if name in changes and changes[name] not in values:
                raise BadRequest(f"{name} must be one of {', '.join(values)}.")
        if "retention_days" in changes:
            days = changes["retention_days"]
            low, high = RETENTION_DAYS
            if not isinstance(days, int) or isinstance(days, bool) or not low <= days <= high:
                raise BadRequest(f"retention_days must be between {low} and {high}.")
        sso = changes.get("sso_connection")
        if "sso_connection" in changes:
            if not feature_enabled("auth0_organizations"):
                raise BadRequest("SSO connections need Auth0 Organizations, which are not enabled.")
            if sso is not None and (not isinstance(sso, str) or not SSO_CONNECTION.fullmatch(sso)):
                raise BadRequest("sso_connection must be an Auth0 connection name.")
        with self._db.as_service("identity", p) as conn:
            current = conn.execute(
                "select status, legal_hold, retention_days from organizations where id = %s for update",
                [org_id],
            ).fetchone()
            if current is None:
                raise NotFound("Not found")
            if current["status"] != "pending" and {"deployment_type", "data_region"} & set(changes):
                raise Conflict(
                    "The deployment type and data region are fixed once the organization is provisioned."
                )
            if (
                current["legal_hold"]
                and "retention_days" in changes
                and changes["retention_days"] < current["retention_days"]
            ):
                raise Conflict(
                    "Retention cannot be shortened while the organization is on legal hold."
                )
            names = sorted(changes)
            conn.execute(
                sql.SQL("update organizations set {} where id = %s").format(
                    sql.SQL(", ").join(
                        sql.SQL("{} = %s").format(sql.Identifier(SETTINGS_COLUMNS[n]))
                        for n in names
                    )
                ),
                [*(changes[n] for n in names), org_id],
            )
            lmqa_audit.append(
                conn,
                org_id=org_id,
                actor_id=p.user_id,
                action="org.settings_changed",
                target_type="organization",
                target_id=org_id,
                payload={"fields": names},
            )
        return self.org(p)

    # ------------------------------------------------------------------ workspaces (metadata and state only)
    def workspaces(self, p: Principal) -> list[dict[str, Any]]:
        org_id = self._org_id(p)
        with self._db.as_service("identity", p) as conn:
            rows = conn.execute(WORKSPACES_SQL + " order by w.created_at", [org_id]).fetchall()
        return [jsonable(r) for r in rows]

    def workspace(self, p: Principal, workspace: str) -> dict[str, Any]:
        org_id = self._org_id(p)
        ws = _uuid(workspace)
        with self._db.as_service("identity", p) as conn:
            row = conn.execute(WORKSPACES_SQL + " and w.id = %s", [org_id, ws]).fetchone()
        if row is None:
            raise NotFound("Not found")
        return jsonable(row)

    # ------------------------------------------------------------------ email-bound invites
    def create_invite(
        self, p: Principal, kind: str, email: str, workspace: str | None = None
    ) -> dict[str, Any]:
        org_id = self._org_id(p)
        code_kind = INVITE_KINDS.get(kind)
        if code_kind is None:
            raise BadRequest("kind must be admin or successor.")
        if code_kind == "successor" and not feature_enabled("governance_requests"):
            # The successor takes over only through `successor_transfer` (R-18.3): no governance, no successor.
            raise NotFound("Not found")
        email = email.strip()
        if len(email) > 254 or not EMAIL.fullmatch(email):
            raise BadRequest("Enter a valid email address.")
        ws = _uuid(workspace)
        if (code_kind == "successor") != (ws is not None):
            raise BadRequest(
                "A successor invite names one frozen workspace; an admin invite names none."
            )
        # The platform blind-index key, read outside the Super Admin context (as `IdentityService.resolve`).
        with self._db.as_service("identity", Claims(actor="identity:invite")) as conn:
            bound = self._identity.keys.blind_index(conn, email)
        assert bound is not None
        peppers = self._identity._peppers()
        with self._db.as_service("identity", p) as conn:
            if ws is not None:
                self._check_successor_target(conn, org_id, ws)
            # One live invite per email and kind (and workspace): a new one revokes the previous one.
            old = conn.execute(
                "update join_codes set revoked_at = now(),"
                " state = case when state = 'active' then 'revoked' else state end"
                " where org_id = %s and kind = %s and bound_email_blind_index = %s"
                " and workspace_id is not distinct from %s and revoked_at is null returning lookup_id",
                [org_id, code_kind, bound, ws],
            ).fetchall()
            new, row = self._insert_invite(conn, p, org_id, code_kind, ws, bound, peppers)
            lmqa_audit.append(
                conn,
                org_id=org_id,
                actor_id=p.user_id,
                action=f"invite.{kind}.created",
                target_type="join_code",
                target_id=new.lookup_id,
                payload={
                    "kind": kind,
                    "workspace_id": ws,
                    "previous_lookup_ids": [r["lookup_id"] for r in old],
                },
            )
        return {
            "code": new.display,
            "lookup_id": new.lookup_id,
            "kind": kind,
            "workspace": ws,
            "created_at": row["created_at"].isoformat(),
            "expires_at": row["expires_at"].isoformat(),
            "max_uses": row["max_uses"],
            "uses": row["uses"],
        }

    @staticmethod
    def _check_successor_target(conn: psycopg.Connection[Any], org_id: str, ws: str) -> None:
        target = conn.execute(WORKSPACES_SQL + " and w.id = %s", [org_id, ws]).fetchone()
        if target is None:
            raise NotFound("Not found")
        if target["status"] != "frozen":
            raise Conflict("A successor can be invited only to a frozen workspace.")
        if target["admin_status"] is not None:
            raise Conflict(
                "This workspace still has an admin. Remove them before inviting a successor."
            )

    @staticmethod
    def _insert_invite(  # noqa: PLR0913, PLR0917 - one join_codes row
        conn: psycopg.Connection[Any],
        p: Principal,
        org_id: str,
        code_kind: codes.Kind,
        ws: str | None,
        bound: bytes,
        peppers: codes.Peppers,
    ) -> tuple[codes.NewCode, Any]:
        for _ in range(3):  # a lookup-ID collision (32^8 space) is retried with a fresh code
            new = codes.generate(code_kind)
            pepper_id, mac = peppers.hash_new(code_kind, new.code)
            try:
                with conn.transaction():
                    row = conn.execute(
                        "insert into join_codes (kind, lookup_id, code_hmac, pepper_id, org_id, workspace_id,"
                        " created_by, expires_at, max_uses, bound_email_blind_index)"
                        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                        " returning created_at, expires_at, max_uses, uses",
                        [
                            code_kind,
                            new.lookup_id,
                            mac,
                            pepper_id,
                            org_id,
                            ws,
                            p.user_id,
                            datetime.now(UTC) + INVITE_TTL,
                            INVITE_MAX_USES,
                            bound,
                        ],
                    ).fetchone()
            except psycopg.errors.UniqueViolation:
                continue
            assert row is not None
            return new, row
        raise Unavailable("Could not create an invite.")  # pragma: no cover - three collisions


# ---------------------------------------------------------------------------------------------------- routes
class SettingsBody(BaseModel):
    approval_mode: str | None = Field(default=None, max_length=40)
    retention_days: int | None = None
    deployment_type: str | None = Field(default=None, max_length=40)
    data_region: str | None = Field(default=None, max_length=40)
    sso_connection: str | None = Field(default=None, max_length=128)
    delivery_mode: str | None = Field(default=None, max_length=40)
    on_fail: str | None = Field(default=None, max_length=40)


class InviteBody(BaseModel):
    kind: str = Field(max_length=20)
    email: str = Field(max_length=254)
    workspace: str | None = Field(default=None, max_length=64)


def org_router(org: OrgAdmin, caller: Callable[..., Principal]) -> APIRouter:
    """Included by identity.api; `caller` is its dependency that rebuilds the caller from the context token."""
    router = APIRouter()
    Who = Annotated[Principal, Depends(caller)]

    @router.get("/internal/v1/org")
    def org_get(p: Who) -> dict[str, Any]:
        return org.org(p)

    @router.patch("/internal/v1/org/settings")
    def org_settings(p: Who, body: SettingsBody) -> dict[str, Any]:
        return org.update_settings(p, body.model_dump(exclude_unset=True))

    @router.get("/internal/v1/org/workspaces")
    def org_workspaces(p: Who) -> list[dict[str, Any]]:
        return org.workspaces(p)

    @router.get("/internal/v1/org/workspaces/{workspace}")
    def org_workspace(p: Who, workspace: str) -> dict[str, Any]:
        return org.workspace(p, workspace)

    @router.post("/internal/v1/org/invites")
    def org_invite(p: Who, body: InviteBody) -> dict[str, Any]:
        return org.create_invite(p, body.kind, body.email, body.workspace)

    return router
