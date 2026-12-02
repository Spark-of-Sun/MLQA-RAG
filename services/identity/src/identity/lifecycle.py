"""Lifecycle effects, revocation fan-out, notifications and Auth0 reconciliation (blueprint 7.5, 7.7, 7.8, 8.6,
G2.8, G2.11, G2.12, G9.11).

Revocation (8.6) when a membership is suspended or removed, in this order:
  1 the database change (the trigger bumps principal_version and NOTIFYs `lmqa_revocation`);
  2 publish `revocation:principal` on Valkey so every gateway instance drops its cached principal and cuts open
    streams within 2 s (G3.4); the gateway also listens to the PostgreSQL NOTIFY as a fallback (<= 5 s);
  3 Auth0: remove the Organization membership, delete refresh tokens and sessions.
Steps 2 and 3 are retried by the identity worker until they succeed; step 1 alone already denies access, because
every request resolves the principal from PostgreSQL.
"""

from __future__ import annotations

import json
import smtplib
import ssl
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

import lmqa_audit
from identity.auth0_mgmt import Auth0Error, Auth0Management
from lmqa_keys import Field, FieldCipher, field_cipher_from_settings
from lmqa_models.contracts import Machine

ConnFactory = Callable[[], AbstractContextManager[Any]]
REVOCATION_CHANNEL = "revocation:principal"
_MEMBERSHIP = Machine.load("membership")

TEMPLATES: dict[str, tuple[str, str]] = {
    "admin_request": (
        "A new workspace admin is waiting for approval",
        "Someone asked to join {org} as an admin.",
    ),
    "tenant_request": (
        "A new member is waiting for approval",
        "Someone asked to join your workspace.",
    ),
    "approved": ("Your access was approved", "You can now sign in to {org}."),
    "suspended": ("Your access was suspended", "Your access to {org} has been suspended."),
    "emergency_access_started": (
        "Emergency access was used",
        "A member started emergency access. Review it within 72 hours.",
    ),
    "private_read_enabled": (
        "Admin private reading was enabled",
        "Your workspace admin can now open private documents"
        " in a recorded break-glass session. Each session is listed in your audit history.",
    ),
    "successor_effective": (
        "Your workspace has a new admin",
        "A successor admin now manages your workspace.",
    ),
    "wall_lifted": (
        "Your access changed",
        "An access restriction on one of your matters was lifted.",
    ),
    "co_owner_invited": (
        "You were invited as co-owner",
        "Accept the invitation with your passkey within 72 hours.",
    ),
    "owner_recovery_started": (
        "Owner recovery was requested",
        "An owner recovery was requested for {org}. You can veto it within 72 hours.",
    ),
    "successor_outgoing": (
        "Your workspace was handed to a successor",
        "A successor admin now manages the workspace you administered. Your access to it has ended.",
    ),
    "owner_recovered": (
        "The organization owner was recovered",
        "A new owner identity now governs {org}. The new owner must enroll two passkeys.",
    ),
}


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str | None
    password: str | None
    sender: str

    def __repr__(self) -> str:
        return f"SmtpConfig(host={self.host!r}, port={self.port})"


def smtp_from_env(env: dict[str, str]) -> SmtpConfig | None:
    host = env.get("SMTP_HOST")
    if not host or host.startswith("<"):
        return None
    return SmtpConfig(
        host,
        int(env.get("SMTP_PORT", "587")),
        env.get("SMTP_USER"),
        env.get("SMTP_PASSWORD"),
        env.get("SMTP_FROM", env.get("SMTP_USER") or "no-reply@localhost"),
    )


class Notifier:
    """Outbox-backed mail: `enqueue` writes a row in the caller's transaction; `deliver` sends pending rows."""

    def __init__(
        self, conn: ConnFactory, smtp: SmtpConfig | None, keys: FieldCipher | None = None
    ) -> None:
        self._conn = conn
        self._smtp = smtp
        self._keys = keys

    @staticmethod
    def enqueue(conn: Any, user_id: str, kind: str, variables: dict[str, Any]) -> None:
        if kind not in TEMPLATES:
            raise ValueError(f"unknown notification {kind}")
        conn.execute(
            "insert into notifications (to_user_id, kind, template_vars) values (%s, %s, %s::jsonb)",
            [user_id, kind, json.dumps(variables)],
        )

    def deliver(self, limit: int = 50) -> int:
        if not self._smtp:
            return 0
        keys = self._keys or field_cipher_from_settings()
        sent = 0
        with self._conn() as conn:
            rows = conn.execute(
                "select n.id, n.kind, n.template_vars, u.id as user_id, u.email_ct from notifications n"
                " join users u on u.id = n.to_user_id"
                " where n.state = 'pending' order by n.created_at limit %s for update of n skip locked",
                [limit],
            ).fetchall()
            for row in rows:
                subject, body = TEMPLATES[row["kind"]]
                try:
                    email = keys.open(
                        conn, Field.contact("user.email", row["user_id"]), row["email_ct"]
                    )
                    self._send(
                        str(email),
                        subject,
                        body.format_map(_Safe(row["template_vars"] or {})),
                    )
                    conn.execute(
                        "update notifications set state = 'sent', sent_at = now() where id = %s",
                        [row["id"]],
                    )
                    sent += 1
                except (OSError, smtplib.SMTPException) as exc:
                    conn.execute(
                        "update notifications set attempts = attempts + 1, last_error = %s,"
                        " state = case when attempts >= 9 then 'dead' else 'pending' end where id = %s",
                        [type(exc).__name__, row["id"]],
                    )
        return sent

    def _send(self, to: str, subject: str, body: str) -> None:
        assert self._smtp is not None
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self._smtp.sender, to, subject
        msg.set_content(body + "\n\nThis message was sent by Cyte. Do not reply.")
        with smtplib.SMTP(self._smtp.host, self._smtp.port, timeout=15) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if self._smtp.user and self._smtp.password:
                smtp.login(self._smtp.user, self._smtp.password)
            smtp.send_message(msg)


class _Safe(dict):
    def __missing__(self, key: str) -> str:
        return "your organization" if key == "org" else ""


class Revoker:
    def __init__(
        self,
        conn: ConnFactory,
        auth0: Auth0Management | None,
        publish: Callable[[str, str], Any] | None,
    ):
        self._conn = conn
        self._auth0 = auth0
        self._publish = publish

    def fan_out(self, user_id: str) -> dict[str, bool]:
        with self._conn() as conn:
            row = conn.execute(
                "select u.auth0_sub, o.auth0_org_id, m.principal_version, m.status from users u"
                " join memberships m on m.user_id = u.id join organizations o on o.id = m.org_id"
                " where u.id = %s order by m.created_at desc limit 1",
                [user_id],
            ).fetchone()
        if not row:
            return {}
        result = {"published": False, "auth0": False}
        if self._publish:
            self._publish(REVOCATION_CHANNEL, f"{user_id}:{row['principal_version']}")
            result["published"] = True
        if self._auth0 and row["status"] in {"suspended", "removed"}:
            try:
                if row["auth0_org_id"]:
                    self._auth0.remove_member(row["auth0_org_id"], row["auth0_sub"])
                self._auth0.revoke_user_sessions(row["auth0_sub"])
                result["auth0"] = True
            except Auth0Error:
                result["auth0"] = (
                    False  # retried by the worker; the database change already denies access
                )
        return result


# --- governance effects that move people and workspaces -------------------------------------------------------


def successor_transfer_effect(conn: Any, request: dict[str, Any]) -> None:
    """Re-parent a frozen workspace to the pending successor (7.8, R-18.4, R-18.5): new admin active, old admin
    removed, private reading reset to off, every active break-glass session revoked, walls untouched, tenants that
    were cascade-suspended restored, every member's scope version bumped, notices to tenants and the outgoing admin,
    and an audit event in the workspace chain. Raises (the request fails, nothing changes) unless the workspace is
    still frozen and has exactly one pending successor."""
    ws = request["target_id"]
    frozen = conn.execute(
        "select id from workspaces where id = %s and org_id = %s and status = 'frozen' for update",
        [ws, request["org_id"]],
    ).fetchone()
    if not frozen:
        raise RuntimeError("the workspace is not frozen")
    pending = conn.execute(
        "select id, user_id from memberships where workspace_id = %s and role = 'admin'"
        " and status = 'pending_approval' order by created_at desc",
        [ws],
    ).fetchall()
    if len(pending) != 1:
        raise RuntimeError("the workspace needs exactly one pending successor")
    succ = pending[0]
    outgoing = conn.execute(
        "update memberships set status = 'removed', state_reason = 'removed' where workspace_id = %s"
        " and role = 'admin' and status in ('active', 'suspended') and id <> %s returning user_id",
        [ws, succ["id"]],
    ).fetchall()
    # Break-glass sessions belong to the outgoing admin's trust; the trigger bumps each holder's scope.
    revoked = conn.execute(
        "update break_glass_sessions set state = 'revoked', revoked_at = now()"
        " where workspace_id = %s and state = 'active'",
        [ws],
    ).rowcount
    conn.execute(
        "update memberships set status = 'active', state_reason = 'successor_effective' where id = %s"
        " and status = 'pending_approval'",
        [succ["id"]],
    )
    conn.execute(
        "update workspaces set admin_user_id = %s, admin_can_read_private = false,"
        " status = 'active', state_changed_at = now() where id = %s and status = 'frozen'",
        [succ["user_id"], ws],
    )
    conn.execute(
        "update memberships set status = 'active', state_reason = 'reactivated' where workspace_id = %s"
        " and role = 'tenant' and status = 'suspended' and state_reason = 'workspace_frozen'",
        [ws],
    )
    for row in conn.execute(
        "select user_id from memberships where workspace_id = %s and status = 'active'", [ws]
    ).fetchall():
        conn.execute("select app_bump_scope(%s)", [row["user_id"]])
    conn.execute(
        "insert into notifications (org_id, to_user_id, kind, template_vars)"
        " select %s, m.user_id, 'successor_effective', '{}'::jsonb from memberships m"
        " where m.workspace_id = %s and m.status = 'active'",
        [request["org_id"], ws],
    )
    for row in outgoing:
        conn.execute(
            "insert into notifications (org_id, to_user_id, kind, template_vars)"
            " values (%s, %s, 'successor_outgoing', '{}'::jsonb)",
            [request["org_id"], row["user_id"]],
        )
    lmqa_audit.append(
        conn,
        org_id=request["org_id"],
        workspace_id=ws,
        action="workspace.successor_effective",
        target_type="workspace",
        target_id=ws,
        payload={
            "request": str(request["id"]),
            "outgoing_admins": len(outgoing),
            "break_glass_revoked": revoked,
        },
    )


def owner_recovery_effect_factory(
    auth0: Auth0Management | None,
) -> Callable[[Any, dict[str, Any]], None]:
    """The `owner_recovery` effect (R-69.3, §14.6): after three operators approved and the 72-hour veto window
    passed, attach the new Super Admin identity (the request's target user), require it to enroll two passkeys,
    and remove the old owner's membership, which bumps its principal version and cuts its sessions (8.6). A
    co-owner keeps their membership. Auth0 is mirrored best effort; PostgreSQL alone already decides access, and a
    failed mirror raises an alert for the operators instead of failing the recovery."""

    def effect(conn: Any, request: dict[str, Any]) -> None:
        org_id, new_user = request["org_id"], request["target_id"]
        org = conn.execute(
            "select id, auth0_org_id from organizations where id = %s for update", [org_id]
        ).fetchone()
        if not org:
            raise RuntimeError("the organization is gone")
        user = conn.execute("select id, auth0_sub from users where id = %s", [new_user]).fetchone()
        if not user:
            raise RuntimeError("the new owner identity does not exist")
        if conn.execute(
            "select 1 from memberships where user_id = %s"
            " and status in ('pending_approval', 'active', 'suspended')",
            [new_user],
        ).fetchone():
            raise RuntimeError("the new owner identity already has a membership")
        old = conn.execute(
            "update memberships set status = 'removed', state_reason = 'owner_replaced'"
            " where org_id = %s and role = 'super_admin' and not co_owner"
            " and status in ('active', 'suspended') returning user_id",
            [org_id],
        ).fetchall()
        conn.execute(
            "insert into memberships (user_id, org_id, role, status, state_reason, decided_at,"
            " passkeys_required) values (%s, %s, 'super_admin', 'active', 'owner_recovered', now(), 2)",
            [new_user, org_id],
        )
        conn.execute(
            "insert into notifications (org_id, to_user_id, kind, template_vars)"
            " select %s, m.user_id, 'owner_recovered', '{}'::jsonb from memberships m"
            " where m.org_id = %s and m.status = 'active' and (m.role = 'admin' or m.co_owner"
            " or m.user_id = %s)",
            [org_id, org_id, new_user],
        )
        lmqa_audit.append(
            conn,
            org_id=org_id,
            action="organization.owner_recovered",
            target_type="user",
            target_id=new_user,
            payload={
                "request": str(request["id"]),
                "old_owners": len(old),
                "passkeys_required": 2,
            },
        )
        if not auth0 or not org["auth0_org_id"]:
            return
        subs = [
            str(r["auth0_sub"])
            for r in conn.execute(
                "select auth0_sub from users where id = any(%s::uuid[])",
                [[str(r["user_id"]) for r in old]],
            ).fetchall()
        ]
        try:
            for sub in subs:
                auth0.remove_member(org["auth0_org_id"], sub)
                auth0.revoke_user_sessions(sub)
            auth0.add_member(org["auth0_org_id"], user["auth0_sub"])
            auth0.assign_role(org["auth0_org_id"], user["auth0_sub"], "super_admin")
        except Auth0Error:
            conn.execute(
                "insert into alerts (org_id, rule, severity, summary, dedup_key)"
                " values (%s, 'auth0_recovery_mirror', 'page',"
                " 'Owner recovery could not be mirrored to Auth0', %s) on conflict do nothing",
                [org_id, f"auth0_recovery_mirror:{request['id']}"],
            )

    return effect


def co_owner_set_effect(conn: Any, request: dict[str, Any]) -> None:
    conn.execute(
        "update memberships set co_owner = true where id = %s and role = 'super_admin'",
        [request["target_id"]],
    )


CASCADE_REASONS = frozenset({"workspace_frozen", "org_frozen"})  # guard `cascade_suspended`


def cascade_suspend_tenants(
    conn: Any, workspace_id: Any, reason: str = "workspace_frozen"
) -> list[str]:
    """7.7, R-17.1, the `workspace.freeze` effects `disable_admin_code` and `cascade_suspend_tenants`: disable the
    workspace's live Admin Code and move every active tenant to `suspended` with `reason` (transition
    `membership.cascade_suspend`, actor `system`). Each row's trigger bumps principal_version and NOTIFYs
    `lmqa_revocation`, which revokes access (8.6 step 1). Runs in the caller's transaction, which must carry the
    system context (`app.actor`, no `app.user_id`): the database refuses the pair for anyone else. Returns the
    user IDs of the suspended tenants, for the Auth0 mirror after commit."""
    if reason not in CASCADE_REASONS:
        raise ValueError(f"unknown cascade reason {reason}")
    _MEMBERSHIP.check("system", "active", "suspended", {"scope_frozen": True})
    conn.execute(
        "update join_codes set state = 'disabled' where workspace_id = %s and state = 'active'",
        [workspace_id],
    )
    rows = conn.execute(
        "update memberships set status = 'suspended', state_reason = %s where workspace_id = %s"
        " and role = 'tenant' and status = 'active' returning user_id",
        [reason, workspace_id],
    ).fetchall()
    return [str(r["user_id"]) for r in rows]


def restore_cascade_suspended(
    conn: Any, workspace_id: Any, reasons: frozenset[str] = frozenset({"workspace_frozen"})
) -> list[str]:
    """R-17.2, transition `membership.cascade_reactivate` (guard `cascade_suspended`): restore only the tenants a
    cascade suspended. A tenant the admin suspended (`suspended_by_admin`) stays suspended. Join codes are not
    touched: a disabled Admin Code stays disabled until the admin rotates it (`IdentityService.generate_code`).
    Same system-context rule as `cascade_suspend_tenants`. Returns the restored user IDs."""
    if not reasons <= CASCADE_REASONS:
        raise ValueError("restore_cascade_suspended restores cascade reasons only")
    _MEMBERSHIP.check("system", "suspended", "active", {"cascade_suspended": True})
    rows = conn.execute(
        "update memberships set status = 'active', state_reason = 'reactivated'"
        " where workspace_id = %s and role = 'tenant' and status = 'suspended'"
        " and state_reason = any(%s) returning user_id",
        [workspace_id, sorted(reasons)],
    ).fetchall()
    return [str(r["user_id"]) for r in rows]


def freeze_workspace_cascade(conn: Any, workspace_id: str, reason: str = "workspace_frozen") -> int:
    """7.7: freeze an active workspace as the system actor, then `cascade_suspend_tenants`. Used by the operator
    hold (`destruction.py`); the Super Admin path is `IdentityService.decide_admin`."""
    conn.execute(
        "update workspaces set status = 'frozen', frozen_at = now(), state_changed_at = now()"
        " where id = %s and status = 'active'",
        [workspace_id],
    )
    return len(cascade_suspend_tenants(conn, workspace_id, reason))


def reactivate_workspace_cascade(
    conn: Any, workspace_id: str, reasons: frozenset[str] = frozenset({"workspace_frozen"})
) -> int:
    """Reactivate a frozen workspace as the system actor and `restore_cascade_suspended`; codes stay disabled."""
    conn.execute(
        "update workspaces set status = 'active', frozen_at = null, state_changed_at = now()"
        " where id = %s and status = 'frozen'",
        [workspace_id],
    )
    return len(restore_cascade_suspended(conn, workspace_id, reasons))


def reconcile_auth0_roles(conn_factory: ConnFactory, auth0: Auth0Management) -> list[str]:
    """G2.11: detect role assignments made in Auth0 out of band. PostgreSQL is the authority; a difference raises
    an alert (and is never copied into the database)."""
    findings: list[str] = []
    with conn_factory() as conn:
        orgs = conn.execute(
            "select id, auth0_org_id from organizations where auth0_org_id is not null and status = 'active'"
        ).fetchall()
        for org in orgs:
            expected = {
                str(r["auth0_sub"]): str(r["role"])
                for r in conn.execute(
                    "select u.auth0_sub, m.role from memberships m join users u on u.id = m.user_id"
                    " where m.org_id = %s and m.status = 'active'",
                    [org["id"]],
                ).fetchall()
            }
            for sub in auth0.members(org["auth0_org_id"]):
                roles = auth0.member_roles(org["auth0_org_id"], sub)
                want = expected.get(sub)
                if want is None or roles not in ([want], []):
                    findings.append(f"{org['id']}:{sub}")
                    conn.execute(
                        "insert into alerts (org_id, rule, severity, summary, dedup_key)"
                        " values (%s, 'auth0_role_drift', 'page', 'Auth0 role assignment differs from PostgreSQL',"
                        " %s) on conflict do nothing",
                        [org["id"], f"auth0_role_drift:{org['id']}:{sub}"],
                    )
    return findings
