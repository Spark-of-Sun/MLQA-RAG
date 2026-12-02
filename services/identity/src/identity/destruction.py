"""Organization and workspace destruction, sealing and retention (blueprint 6.3, 6.4, 7.8, 9.5, 12.6, 12.7, G9.5,
G9.6).

The ritual for an organization (12.7), at least 60 days from request to irreversible destruction:

  R1 org_delete governance request approved -> `deletion_pending` (effect below); workspaces frozen; notices
  R2 30-day grace: export window; one person can cancel (cancel_delete)
  R4 `sealed`: workspace content keys sealed (CMK copies removed, escrow kept); KeyGuard schedules the CMK, the
     replica (first) and the escrow key with the 30-day provider window after a custodian approves the key stage
  R6 provider window over: keys gone; vectors, objects and the Auth0 Organization deleted; `destroyed`
  R7 destruction record and tombstone

R6 and R7 run on the clock (`Lifecycle.finalize`, task 19.7): KeyGuard's `finalize_org_keys` confirms the window
recorded when it scheduled the keys has ended and the provider no longer holds them; the destruction record (the
key-stage approvers with their roles, authenticators and step-up times, and the key references) is hashed into the
`org.destroyed` control-chain event and written to the tombstone ledger. `ingestion.retention` purges vectors and
objects; this module deletes the Auth0 Organization.

Restoring is easy at every step before R6: cancel the deletion, re-enable the key, release (one person plus a
custodian). Retention and legal hold are checked at every step; a hold stops the clock.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any

import lmqa_audit
from identity.lifecycle import freeze_workspace_cascade
from lmqa_keys.keyguard import (
    KeyGuardRefusal,
    destroy_org_keys,
    destroy_workspace_keys,
    destruction_record,
    finalize_org_keys,
)
from lmqa_keys.keyring import KeyRing
from lmqa_keys.providers import KeyProvider
from lmqa_models.policy import Policy

ConnFactory = Callable[[], AbstractContextManager[Any]]
log = logging.getLogger("identity.destruction")


def org_delete_effect(conn: Any, request: dict[str, Any]) -> None:
    """R1: the request was approved and its wait is over."""
    org = request["target_id"]
    held = conn.execute("select legal_hold from organizations where id = %s", [org]).fetchone()
    if held and held["legal_hold"]:
        raise KeyGuardRefusal("organization is under legal hold")
    conn.execute(
        "update organizations set status = 'deletion_pending', deletion_requested_at = now(),"
        " state_changed_at = now() where id = %s and status in ('active', 'frozen')",
        [org],
    )
    for ws in conn.execute(
        "select id from workspaces where org_id = %s and status = 'active'", [org]
    ).fetchall():
        freeze_workspace_cascade(conn, str(ws["id"]), reason="org_frozen")
    conn.execute(
        "insert into notifications (org_id, to_user_id, kind, template_vars) select %s, m.user_id, 'suspended',"
        " '{}'::jsonb from memberships m where m.org_id = %s and m.role in ('admin', 'super_admin')",
        [org, org],
    )
    lmqa_audit.append(
        conn,
        org_id=org,
        action="org.deletion_pending",
        target_type="organization",
        target_id=org,
        payload={"request": str(request["id"])},
    )


def workspace_destroy_effect_factory(keyring: KeyRing) -> Callable[[Any, dict[str, Any]], None]:
    def effect(conn: Any, request: dict[str, Any]) -> None:
        ws = request["target_id"]
        # KeyGuard checks sealed, legal hold, retention, the wait and the approver set (R-54.4); the request is
        # still `executable` while its effect runs.
        approvals = destroy_workspace_keys(conn, ws, request["id"])
        row = conn.execute("select org_id from workspaces where id = %s", [ws]).fetchone()
        conn.execute(
            "update workspaces set status = 'destroyed', state_changed_at = now() where id = %s",
            [ws],
        )
        # Tombstone ledger (R-58.4): identity records it through the guarded definer (db/policies/45_retention.sql).
        conn.execute(
            "select app_tombstone_record('workspace', %s, %s, '{}'::text[], %s::uuid[])",
            [row["org_id"], ws, [a.approver_id for a in approvals]],
        )
        keyring.forget(ws)
        lmqa_audit.append(
            conn,
            org_id=row["org_id"],
            workspace_id=ws,
            action="workspace.destroyed",
            target_type="workspace",
            target_id=ws,
            payload={"request": str(request["id"])},
        )

    return effect


def org_key_destroy_effect_factory(
    provider: KeyProvider, *, drill: bool = False
) -> Callable[[Any, dict[str, Any]], None]:
    """R4 key stage (`org_key_destroy`, `platform_destroy`): KeyGuard lifts deletion protection and schedules the
    replica, the CMK and the escrow key with the provider's maximum window."""

    def effect(conn: Any, request: dict[str, Any]) -> None:
        org = request["org_id"]
        plan = destroy_org_keys(conn, provider, org, request["id"], drill=drill)
        lmqa_audit.append(
            conn,
            org_id=org,
            action="org.keys_scheduled",
            target_type="organization",
            target_id=org,
            payload={
                "request": str(request["id"]),
                "keys": len(plan.key_refs),
                "window_days": plan.window_days,
            },
        )

    return effect


def workspace_unseal_effect_factory(keyring: KeyRing, escrow: tuple[KeyProvider, str] | None):
    def effect(conn: Any, request: dict[str, Any]) -> None:
        if escrow is None:
            raise KeyGuardRefusal("escrow is not configured")
        ws = request["target_id"]
        org = conn.execute(
            "select org_id from workspaces where id = %s and status = 'sealed'", [ws]
        ).fetchone()
        if not org:
            raise KeyGuardRefusal("workspace is not sealed")
        keyring.unseal_workspace(conn, org["org_id"], ws, escrow)
        conn.execute(
            "update workspaces set status = 'frozen', sealed_at = null, state_changed_at = now() where id = %s",
            [ws],
        )
        lmqa_audit.append(
            conn,
            org_id=org["org_id"],
            workspace_id=ws,
            action="workspace.unsealed",
            target_type="workspace",
            target_id=ws,
            payload={"request": str(request["id"])},
        )

    return effect


class Lifecycle:
    """The clock: sealing after inactivity windows, the deletion grace, retention, and the end of the ritual (R6, R7),
    run every few minutes by identity.worker."""

    def __init__(
        self,
        conn: ConnFactory,
        policy: Policy,
        keyring: KeyRing,
        provider: KeyProvider,
        auth0: Any | None = None,
    ) -> None:
        self._conn = conn
        self._policy = policy
        self._keyring = keyring
        self._provider = provider
        self._auth0 = auth0

    def tick(self, now: datetime | None = None) -> dict[str, int]:
        now = now or datetime.now(UTC)
        out = {
            "sealed_workspaces": 0,
            "sealed_orgs": 0,
            "retention_due": 0,
            "audit_months_shredded": 0,
            "orgs_destroyed": 0,
            "auth0_orgs_deleted": 0,
        }
        with self._conn() as conn:
            # 7.8: a frozen workspace with no successor for 30 days is sealed.
            for ws in conn.execute(
                "select id, org_id from workspaces where status = 'frozen' and not legal_hold and frozen_at < %s",
                [now - timedelta(seconds=self._policy.workspace_seal_after)],
            ).fetchall():
                self._keyring.seal_workspace(conn, ws["id"])
                conn.execute(
                    "update workspaces set status = 'sealed', sealed_at = now(), state_changed_at = now()"
                    " where id = %s",
                    [ws["id"]],
                )
                lmqa_audit.append(
                    conn,
                    org_id=ws["org_id"],
                    workspace_id=ws["id"],
                    action="workspace.sealed",
                    target_type="workspace",
                    target_id=ws["id"],
                    payload={"reason": "no_successor"},
                )
                out["sealed_workspaces"] += 1
            # R2 -> R4: deletion grace over.
            for org in conn.execute(
                "select id from organizations where status = 'deletion_pending' and not legal_hold"
                " and deletion_requested_at < %s",
                [now - timedelta(seconds=self._policy.org_delete_grace)],
            ).fetchall():
                for ws in conn.execute(
                    "select id from workspaces where org_id = %s and status in ('frozen', 'active')",
                    [org["id"]],
                ).fetchall():
                    self._keyring.seal_workspace(conn, ws["id"])
                    conn.execute(
                        "update workspaces set status = 'sealed', sealed_at = now() where id = %s",
                        [ws["id"]],
                    )
                conn.execute(
                    "update organizations set status = 'sealed', state_changed_at = now() where id = %s",
                    [org["id"]],
                )
                lmqa_audit.append(
                    conn,
                    org_id=org["id"],
                    action="org.sealed",
                    target_type="organization",
                    target_id=org["id"],
                    payload={},
                )
                out["sealed_orgs"] += 1
            out["retention_due"] = conn.execute(
                "select count(*) as n from documents where retention_until < %s and not legal_hold"
                " and lifecycle not in ('deleting', 'deleted')",
                [now],
            ).fetchone()["n"]
            # R-61.6: audit payload keys past the organization's retention are shredded with a tombstone each; the
            # metadata chain stays verifiable. Document content is shredded by ingestion.retention.
            out["audit_months_shredded"] = int(
                conn.execute("select app_audit_retention_shred(500) as n").fetchone()["n"] or 0
            )
        out["orgs_destroyed"] = len(self.finalize(now))
        out["auth0_orgs_deleted"] = self.delete_auth0_organizations()
        return out

    def finalize(self, now: datetime | None = None) -> list[str]:
        """R6 and R7 (12.7, R-56.5): for each sealed organization whose key stage was executed and whose recorded
        provider window has ended, KeyGuard confirms the keys are gone (`finalize_org_keys`), the sealed workspaces
        and the organization become `destroyed`, and the destruction record goes to the tombstone ledger and the
        control chain. The ingestion purge then removes vectors and objects (`ingestion.retention`), and the
        Auth0 Organization is deleted (`delete_auth0_organizations`). One organization per transaction; a refusal
        leaves it sealed and is retried on the next tick."""
        now = now or datetime.now(UTC)
        done: list[str] = []
        with self._conn() as conn:
            due = conn.execute(
                "select distinct on (o.id) o.id as org_id, r.id as request_id from organizations o"
                " join governance_requests r on r.org_id = o.id and r.state = 'executed'"
                " and r.kind in ('org_key_destroy', 'platform_destroy')"
                " where o.status = 'sealed' and not o.legal_hold and exists (select 1 from org_keys k"
                " where k.org_id = o.id and k.state = 'pending_deletion' and k.deletion_scheduled_at"
                " + make_interval(days => coalesce(k.deletion_window_days, 30)) <= %s)"
                " order by o.id, r.executed_at desc",
                [now],
            ).fetchall()
        for row in due:
            org, request = str(row["org_id"]), str(row["request_id"])
            try:
                with self._conn() as conn:
                    self._destroy(conn, org, request, now)
                done.append(org)
            except KeyGuardRefusal as exc:
                log.warning("organization %s not destroyed yet: %s", org, exc)
        return done

    def _destroy(self, conn: Any, org: str, request: str, now: datetime) -> None:
        plan = finalize_org_keys(conn, self._provider, org, request, now=now)
        conn.execute(
            "update workspaces set status = 'destroyed', state_changed_at = now()"
            " where org_id = %s and status = 'sealed'",
            [org],
        )
        conn.execute(
            "update organizations set status = 'destroyed', state_changed_at = now() where id = %s"
            " and status = 'sealed'",
            [org],
        )
        record = destruction_record(plan, now)
        conn.execute(
            "select app_tombstone_record('organization', %s, %s, %s::text[], %s::uuid[])",
            [org, org, plan.key_refs, [a.approver_id for a in plan.approvals]],
        )
        lmqa_audit.append(
            conn,
            org_id=org,
            action="org.destroyed",
            target_type="organization",
            target_id=org,
            severity="critical",
            payload={
                "request": request,
                "keys": len(plan.key_refs),
                "window_days": plan.window_days,
                "approver_roles": sorted(a.approver_role for a in plan.approvals),
                "record_sha256": record["sha256"],
            },
        )

    def delete_auth0_organizations(self) -> int:
        """R6: delete the Auth0 Organization of every destroyed organization (idempotent: 404 counts as done)."""
        if self._auth0 is None:
            return 0
        n = 0
        with self._conn() as conn:
            rows = conn.execute(
                "select id, auth0_org_id from organizations where status = 'destroyed' and auth0_org_id is not null"
            ).fetchall()
        for row in rows:
            try:
                self._auth0.delete_organization(str(row["auth0_org_id"]))
            except Exception as exc:
                log.warning(
                    "auth0 organization of %s not deleted yet (%s)", row["id"], type(exc).__name__
                )
                continue
            with self._conn() as conn:
                conn.execute(
                    "update organizations set auth0_org_id = null where id = %s and status = 'destroyed'",
                    [row["id"]],
                )
            n += 1
        return n

    def schedule_key_stage(self, org_id: str, request_id: str, *, drill: bool = False) -> list[str]:
        """R4 key stage: KeyGuard checks every condition, then schedules with the policy window."""
        with self._conn() as conn:
            plan = destroy_org_keys(conn, self._provider, org_id, request_id, drill=drill)
            refs = plan.key_refs
            lmqa_audit.append(
                conn,
                org_id=org_id,
                action="org.keys_scheduled",
                target_type="organization",
                target_id=org_id,
                payload={"keys": len(refs), "window_days": plan.window_days},
            )
        return refs

    def restore(self, org_id: str, actor_id: str) -> None:
        """Easy direction (12.5): cancel scheduled deletion, re-enable keys, back to `frozen`."""
        with self._conn() as conn:
            keys = conn.execute(
                "select key_ref, replica_ref, escrow_ref from org_keys where org_id = %s", [org_id]
            ).fetchall()
            for k in keys:
                for ref in (k["key_ref"], k["replica_ref"], k["escrow_ref"]):
                    if ref:
                        self._provider.cancel_deletion(ref)
                        self._provider.enable(ref)
            conn.execute(
                "update org_keys set state = 'enabled', deletion_protection = true, deletion_scheduled_at = null,"
                " deletion_window_days = null where org_id = %s and state <> 'destroyed'",
                [org_id],
            )
            conn.execute(
                "update organizations set status = 'frozen', state_changed_at = now() where id = %s"
                " and status = 'sealed'",
                [org_id],
            )
            lmqa_audit.append(
                conn,
                org_id=org_id,
                actor_id=actor_id,
                action="org.restored",
                target_type="organization",
                target_id=org_id,
                payload={},
            )
