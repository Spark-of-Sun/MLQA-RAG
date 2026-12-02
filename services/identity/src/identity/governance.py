"""Governance requests: the one mechanism for control-plane actions that need two people and a wait (blueprint 6.7,
G2.10, G9.9).

    requested -> approved -> waiting -> executable -> executed
    exits: rejected, cancelled (the initiator, at any open state), expired (approvals expire after 72 h), failed

Rules enforced here and again by database constraints:
* the initiator cannot approve; one human cannot approve twice (primary key); one authenticator cannot approve twice
  (unique), so two approvals need two distinct authenticators as well as two people;
* each approval and rejection needs passkey step-up within `Policy.step_up_max_age` (5 minutes in production);
* the approver set must contain the roles a kind needs (`KindRule.required_roles`, R-55.1), for example an operator
  key_custodian for unsealing; each approval records the role it counted for, which KeyGuard checks again;
* key destruction happens only in the `workspace_destroy`, `org_key_destroy` and `platform_destroy` effects,
  through `lmqa_keys.keyguard` (R-54.4);
* a veto (owner_recovery: any active admin or the co-owner, checked in PostgreSQL) rejects the request, also during
  its wait;
* the wait starts when the last required approval arrives; `tick()` moves due requests forward and expires stale
  ones; effects run only from `executable`, exactly once, in the same transaction that marks the request executed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import lmqa_audit
from lmqa_keys.keyguard import KEY_STAGE_ROLES, OPERATOR_ROLES
from lmqa_models.contracts import transition
from lmqa_models.errors import BadRequest, Conflict, Forbidden, NotFound
from lmqa_models.policy import Policy
from lmqa_models.principal import Actor  # shared with the gateway edge

ConnFactory = Callable[[], AbstractContextManager[Any]]
Effect = Callable[[Any, dict[str, Any]], None]


@dataclass(frozen=True)
class KindRule:
    initiators: frozenset[str]  # super_admin, admin, operator_support, ...
    approvers: frozenset[str]
    approvals_required: int
    target_type: str
    # Roles the approver set must contain, with counts (R-55.1), e.g. an operator key_custodian for unsealing.
    required_roles: Mapping[str, int] = field(default_factory=dict)

    @property
    def total_required(self) -> int:
        return max(self.approvals_required, sum(self.required_roles.values()))


RULES: Mapping[str, KindRule] = {
    "successor_transfer": KindRule(
        frozenset({"super_admin"}), frozenset({"co_owner", "security_officer"}), 1, "workspace"
    ),
    "private_read_enable": KindRule(
        frozenset({"admin"}), frozenset({"super_admin", "co_owner"}), 1, "workspace"
    ),
    "wall_lift": KindRule(
        frozenset({"admin", "super_admin"}),
        frozenset({"super_admin", "co_owner", "security_officer"}),
        1,
        "wall",
    ),
    # The Super Admin or co-owner starts it; an operator key_custodian must approve; 72-hour wait.
    "workspace_unseal": KindRule(
        frozenset({"super_admin", "co_owner"}),
        frozenset({"co_owner", "key_custodian"}),
        1,
        "workspace",
        {"key_custodian": 1},
    ),
    "workspace_destroy": KindRule(
        frozenset({"super_admin", "co_owner"}),
        frozenset({"co_owner", "security_officer", "key_custodian"}),
        2,
        "workspace",
        KEY_STAGE_ROLES["workspace_destroy"],
    ),
    # R1: the co-owner or an out-of-band verified signatory; the key_custodian approves the key stage
    # (`org_key_destroy`) once the 30-day grace is over and the organization is sealed.
    "org_delete": KindRule(
        frozenset({"super_admin"}), frozenset({"co_owner", "signatory"}), 1, "organization"
    ),
    "org_key_destroy": KindRule(
        frozenset({"super_admin", "co_owner", "security_officer", "key_custodian"}),
        frozenset({"key_custodian"}),
        1,
        "organization",
        KEY_STAGE_ROLES["org_key_destroy"],
    ),
    # Platform-initiated destruction: a verified customer signatory, a security_officer and two key_custodians.
    "platform_destroy": KindRule(
        frozenset({"security_officer"}),
        frozenset({"signatory", "security_officer", "key_custodian"}),
        4,
        "organization",
        KEY_STAGE_ROLES["platform_destroy"],
    ),
    # R-69.1: operator_support starts it at the signatory's request; a security_officer and a different
    # operator_support lead approve (three distinct operators). The target is the new owner's user ID; any admin or
    # the co-owner can veto during the 72-hour wait (R-69.2).
    "owner_recovery": KindRule(
        frozenset({"support"}),
        frozenset({"security_officer", "support"}),
        2,
        "user",
        {"security_officer": 1, "support": 1},
    ),
    "co_owner_set": KindRule(frozenset({"super_admin"}), frozenset({"invitee"}), 1, "membership"),
}


class GovernanceService:
    def __init__(
        self, conn: ConnFactory, policy: Policy, effects: Mapping[str, Effect] | None = None
    ) -> None:
        self._conn = conn
        self._policy = policy
        self._effects = dict(effects or {})

    def register(self, kind: str, effect: Effect) -> None:
        self._effects[kind] = effect

    # --- create ---------------------------------------------------------------------------------------------

    def create(  # noqa: PLR0913 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        actor: Actor,
        *,
        org_id: str,
        kind: str,
        target_id: str,
        reason_code: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        rule = RULES.get(kind)
        if rule is None:
            raise BadRequest("unknown governance request kind")
        # Operator roles count only for operators (a customer token can never start an operator kind).
        if not {
            r
            for r in actor.roles & rule.initiators
            if r not in OPERATOR_ROLES or actor.kind == "operator"
        }:
            raise Forbidden("you cannot start this request")
        if rule.target_type == "organization" and str(target_id) != str(org_id):
            raise BadRequest("the target must be this organization")
        now = datetime.now(UTC)
        with self._conn() as conn:
            if kind == "owner_recovery":
                _check_recovery_target(conn, org_id, target_id)
            try:
                row = conn.execute(
                    "insert into governance_requests (org_id, workspace_id, kind, target_type, target_id,"
                    " reason_code, initiator_id, initiator_kind, approvals_required, wait_seconds, expires_at)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning *",
                    [
                        org_id,
                        workspace_id,
                        kind,
                        rule.target_type,
                        target_id,
                        reason_code,
                        actor.id,
                        actor.kind,
                        rule.total_required,
                        self._policy.wait_for(kind),
                        now + timedelta(seconds=self._policy.approval_expiry),
                    ],
                ).fetchone()
            except Exception as exc:
                if "governance_one_open_per_target" in str(exc):
                    raise Conflict("a request for this target is already open") from exc
                raise
            lmqa_audit.append(
                conn,
                org_id=org_id,
                workspace_id=workspace_id,
                actor_id=_user(actor),
                action="governance.requested",
                target_type="governance_request",
                target_id=row["id"],
                payload={"kind": kind, "reason": reason_code},
            )
            if kind == "owner_recovery":
                # R-69.2: every admin and any co-owner hears of it and can veto during the wait.
                conn.execute(
                    "insert into notifications (org_id, to_user_id, kind, template_vars)"
                    " select %s, m.user_id, 'owner_recovery_started', '{}'::jsonb from memberships m"
                    " where m.org_id = %s and m.status = 'active' and (m.role = 'admin' or m.co_owner)",
                    [org_id, org_id],
                )
        return dict(row)

    # --- decide ---------------------------------------------------------------------------------------------

    def approve(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "approve")

    def reject(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "reject")

    def veto(self, actor: Actor, request_id: str) -> dict[str, Any]:
        return self._decide(actor, request_id, "veto")

    def _decide(self, actor: Actor, request_id: str, decision: str) -> dict[str, Any]:  # noqa: C901 - one linear flow; splitting it is a DEV-33 follow-up
        now = datetime.now(UTC)
        with self._conn() as conn:
            req = conn.execute(
                "select * from governance_requests where id = %s for update", [request_id]
            ).fetchone()
            if not req:
                raise NotFound("not found")
            rule = RULES[req["kind"]]
            if str(req["initiator_id"]) == actor.id:
                raise Forbidden("the initiator cannot decide their own request")
            if decision != "veto" and not actor.roles & rule.approvers:
                raise Forbidden("you cannot decide this request")
            if decision == "veto":
                _check_veto(conn, req, actor)
            # R-69.2: a veto also stops a recovery during its 72-hour wait.
            vetoing_wait = decision == "veto" and req["state"] == "waiting"
            if req["state"] != "requested" and not vetoing_wait:
                raise Conflict(f"request is {req['state']}")
            if not vetoing_wait and req["expires_at"] <= now:
                self._move(conn, req, "expire")
                raise Conflict("request expired")
            # Approving and rejecting both need passkey step-up within `step_up_max_age` (state machine guard).
            if not actor.authenticator_id or not actor.step_up_at:
                raise Forbidden("step_up_required")
            if (now - actor.step_up_at).total_seconds() > self._policy.step_up_max_age:
                raise Forbidden("step_up_required")
            role = (
                self._approver_role(conn, rule, actor, request_id)
                if decision == "approve"
                else None
            )
            try:
                conn.execute(
                    "insert into governance_approvals (request_id, approver_id, approver_kind, authenticator_id,"
                    " step_up_at, decision, approver_role) values (%s, %s, %s, %s, %s, %s, %s)",
                    [
                        request_id,
                        actor.id,
                        actor.kind,
                        actor.authenticator_id,
                        actor.step_up_at,
                        decision,
                        role,
                    ],
                )
            except Exception as exc:
                raise Conflict("this person or authenticator has already decided") from exc
            if decision in {"reject", "veto"}:
                req = self._move(conn, req, "veto_waiting" if vetoing_wait else "reject")
            else:
                rows = conn.execute(
                    "select approver_role from governance_approvals where request_id = %s"
                    " and decision = 'approve'",
                    [request_id],
                ).fetchall()
                held = [str(r["approver_role"] or "") for r in rows]
                complete = len(held) >= req["approvals_required"] and all(
                    held.count(r) >= n for r, n in rule.required_roles.items()
                )
                if complete:
                    req = self._move(conn, req, "approve")
                    req = self._move(
                        conn,
                        req,
                        "start_wait",
                        wait_until=now + timedelta(seconds=int(req["wait_seconds"])),
                    )
            lmqa_audit.append(
                conn,
                org_id=req["org_id"],
                workspace_id=req["workspace_id"],
                actor_id=_user(actor),
                action=f"governance.{decision}",
                target_type="governance_request",
                target_id=request_id,
                payload={"kind": req["kind"], "actor_kind": actor.kind},
            )
        return dict(req)

    def cancel(self, actor: Actor, request_id: str) -> dict[str, Any]:
        """The initiator can always cancel an open request (restoring direction)."""
        with self._conn() as conn:
            req = conn.execute(
                "select * from governance_requests where id = %s for update", [request_id]
            ).fetchone()
            if not req:
                raise NotFound("not found")
            if str(req["initiator_id"]) != actor.id:
                raise Forbidden("only the initiator can cancel")
            action = {
                "requested": "cancel",
                "approved": "cancel_approved",
                "waiting": "cancel_waiting",
                "executable": "cancel_executable",
            }.get(req["state"])
            if not action:
                raise Conflict(f"request is {req['state']}")
            req = self._move(conn, req, action)
            lmqa_audit.append(
                conn,
                org_id=req["org_id"],
                workspace_id=req["workspace_id"],
                actor_id=_user(actor),
                action="governance.cancelled",
                target_type="governance_request",
                target_id=request_id,
                payload={"kind": req["kind"]},
            )
        return dict(req)

    # --- time and execution ---------------------------------------------------------------------------------

    def tick(self) -> dict[str, int]:
        """Expire stale requests, open waits that are over, and execute what is executable. Run every minute."""
        now = datetime.now(UTC)
        counts = {"expired": 0, "executable": 0, "executed": 0, "failed": 0}
        with self._conn() as conn:
            for req in conn.execute(
                "select * from governance_requests where state = 'requested' and expires_at <= %s for update"
                " skip locked",
                [now],
            ).fetchall():
                self._move(conn, req, "expire")
                counts["expired"] += 1
            for req in conn.execute(
                "select * from governance_requests where state = 'waiting' and wait_until <= %s for update skip locked",
                [now],
            ).fetchall():
                self._move(conn, req, "wait_over")
                counts["executable"] += 1
        with self._conn() as conn:
            due = conn.execute(
                "select id from governance_requests where state = 'executable' order by created_at"
            ).fetchall()
        for row in due:
            counts["executed" if self.execute(str(row["id"])) else "failed"] += 1
        return counts

    def execute(self, request_id: str) -> bool:
        with self._conn() as conn:
            req = conn.execute(
                "select * from governance_requests where id = %s and state = 'executable' for update skip locked",
                [request_id],
            ).fetchone()
            if not req:
                return False
            effect = self._effects.get(req["kind"])
            if effect is None:
                self._move(conn, req, "fail", failure="no effect registered")
                return False
            try:
                with conn.transaction():
                    effect(conn, dict(req))
            except Exception as exc:
                self._move(conn, req, "fail", failure=type(exc).__name__ + ": " + str(exc)[:300])
                lmqa_audit.append(
                    conn,
                    org_id=req["org_id"],
                    workspace_id=req["workspace_id"],
                    action="governance.failed",
                    target_type="governance_request",
                    target_id=request_id,
                    payload={"kind": req["kind"]},
                )
                return False
            self._move(conn, req, "execute", executed_at=datetime.now(UTC))
            lmqa_audit.append(
                conn,
                org_id=req["org_id"],
                workspace_id=req["workspace_id"],
                action="governance.executed",
                target_type="governance_request",
                target_id=request_id,
                payload={"kind": req["kind"]},
            )
        return True

    # --- reads ----------------------------------------------------------------------------------------------

    def list_for_org(self, org_id: str, *, opaque: bool = True) -> list[dict[str, Any]]:
        """Approvers see opaque IDs and reason codes only (5.6: the existence of a wall is itself sensitive)."""
        with self._conn() as conn:
            rows = conn.execute(
                "select id, kind, state, reason_code, target_type, target_id, created_at, wait_until, expires_at,"
                " approvals_required, (select count(*) from governance_approvals a where a.request_id = r.id"
                " and a.decision = 'approve') as approvals from governance_requests r where org_id = %s"
                " order by created_at desc limit 200",
                [org_id],
            ).fetchall()
        out = [dict(r) for r in rows]
        if opaque:
            for r in out:
                r["target_id"] = str(r["target_id"])[:8] + "…"
        return out

    def get(self, org_id: str, request_id: str, *, opaque: bool = True) -> dict[str, Any]:
        """One request of the caller's organization with its decisions (no approver IDs); 404 otherwise."""
        with self._conn() as conn:
            row = conn.execute(
                "select id, kind, state, reason_code, target_type, target_id, created_at, wait_until, expires_at,"
                " executed_at, approvals_required, initiator_kind from governance_requests"
                " where id = %s and org_id = %s",
                [request_id, org_id],
            ).fetchone()
            if not row:
                raise NotFound("not found")
            decisions = conn.execute(
                "select approver_kind, approver_role, decision, created_at from governance_approvals"
                " where request_id = %s order by created_at",
                [request_id],
            ).fetchall()
        out = dict(row)
        out["decisions"] = [dict(d) for d in decisions]
        out["approvals"] = sum(1 for d in decisions if d["decision"] == "approve")
        out["required_roles"] = dict(RULES[out["kind"]].required_roles)
        if opaque:
            out["target_id"] = str(out["target_id"])[:8] + "…"
        return out

    # --- internals ------------------------------------------------------------------------------------------

    @staticmethod
    def _approver_role(conn: Any, rule: KindRule, actor: Actor, request_id: str) -> str:
        """The role this approval counts for: a still-missing required role if the actor holds one. Operator roles
        count only for operators (a customer token can never carry key_custodian or security_officer)."""
        eligible = sorted(
            r
            for r in actor.roles & rule.approvers
            if r not in OPERATOR_ROLES or actor.kind == "operator"
        )
        if not eligible:
            raise Forbidden("you cannot decide this request")
        held = [
            str(r["approver_role"] or "")
            for r in conn.execute(
                "select approver_role from governance_approvals where request_id = %s and decision = 'approve'",
                [request_id],
            ).fetchall()
        ]
        missing = [r for r in eligible if held.count(r) < rule.required_roles.get(r, 0)]
        if missing:
            return missing[0]
        open_slots = (
            rule.total_required
            - len(held)
            - sum(max(0, n - held.count(r)) for r, n in rule.required_roles.items())
        )
        if open_slots <= 0:
            raise Forbidden("this request now needs an approver with a different role")
        return eligible[0]

    @staticmethod
    def _move(conn: Any, req: Mapping[str, Any], action: str, **extra: Any) -> dict[str, Any]:
        t = transition("governance_request", action)
        if t is None or t.from_status != req["state"]:
            raise Conflict(f"illegal governance transition {req['state']} --{action}->")
        sets = ["state = %s", "updated_at = now()"] + [f"{k} = %s" for k in extra]
        row = conn.execute(
            f"update governance_requests set {', '.join(sets)} where id = %s returning *",  # noqa: S608 - column names are keyword args from this module; values bound
            [t.to_status, *extra.values(), req["id"]],
        ).fetchone()
        return dict(row)


def _user(actor: Actor) -> str | None:
    return actor.id if actor.kind == "user" else None


def _check_recovery_target(conn: Any, org_id: str, target_id: str) -> None:
    """One open recovery per organization; the new owner identity exists and holds no live membership."""
    if conn.execute(
        "select 1 from governance_requests where org_id = %s and kind = 'owner_recovery'"
        " and state in ('requested', 'approved', 'waiting', 'executable')",
        [org_id],
    ).fetchone():
        raise Conflict("a recovery for this organization is already open")
    if not conn.execute("select 1 from users where id = %s", [target_id]).fetchone():
        raise BadRequest("the new owner identity must sign in once first")
    if conn.execute(
        "select 1 from memberships where user_id = %s and status in ('pending_approval', 'active', 'suspended')",
        [target_id],
    ).fetchone():
        raise BadRequest("the new owner identity already has a membership")


def _check_veto(conn: Any, req: Mapping[str, Any], actor: Actor) -> None:
    """R-69.2: only owner recovery can be vetoed, by an active admin or the active co-owner of the organization,
    checked in PostgreSQL rather than from token roles."""
    if req["kind"] != "owner_recovery":
        raise BadRequest("only owner recovery can be vetoed")
    if (
        actor.kind != "user"
        or not conn.execute(
            "select 1 from memberships where user_id = %s and org_id = %s and status = 'active'"
            " and (role = 'admin' or (role = 'super_admin' and co_owner))",
            [actor.id, req["org_id"]],
        ).fetchone()
    ):
        raise Forbidden("only an admin or the co-owner can veto")
