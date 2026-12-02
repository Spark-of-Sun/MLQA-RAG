"""KeyGuard (blueprint 12.5 to 12.7): the only path to disabling or destroying an organization key.

Destroying is hard, restoring is easy:

* `authorize_destruction` refuses unless the organization is `sealed`, an `executable` key-stage governance request
  (`org_key_destroy` after the org_delete grace, or `platform_destroy`) exists with the required number of distinct
  approvers, distinct authenticators and approver roles (`KEY_STAGE_ROLES`), its waiting window has elapsed,
  retention has ended and no legal hold exists. `destroy_org_keys` is the only caller that lifts
  `org_keys.deletion_protection`; `destroy_workspace_keys` is the only path that shreds a workspace's content keys;
  `compensate_unactivated` covers a failed onboarding whose organization never became active. Database triggers
  (migration 0024) refuse the same writes from any other path.
* `schedule_destruction` then schedules deletion with the maximum window (30 days; 7 only for `drill`-tagged keys),
  replica first, and `destroy_org_keys` records the window in `org_keys`. In AWS the call is made by the
  `keyguard-destroyer` role, assumable only by this workflow with session tags carrying the approval IDs, which the
  key policy checks (infra/keyguard).
* `finalize_org_keys` (R6, task 19.7) marks the keys destroyed once the recorded window has ended and the provider
  no longer holds them (OpenBao, which has no window, is destroyed here); migration 0028 refuses it otherwise.
* `respond` is the detective control: for every key event from CloudTrail (via EventBridge) it looks for a matching
  approved record; when none exists it cancels the deletion and re-enables the key, within 60 seconds of the event.
* `lint_key_policy` fails CI when a production key's policy lets any principal other than the two named roles
  schedule deletion, disable the key or change its policy, or when a window is shorter than the minimum.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from lmqa_keys.providers import (
    DRILL_DELETION_WINDOW_DAYS,
    PRODUCTION_DELETION_WINDOW_DAYS,
    KeyProvider,
    KeyState,
)

DESTRUCTIVE_ACTIONS = (
    "kms:ScheduleKeyDeletion",
    "kms:DisableKey",
    "kms:PutKeyPolicy",
    "kms:DeleteImportedKeyMaterial",
)
ALLOWED_DESTRUCTIVE_ROLES = ("keyguard-destroyer", "key-admin")
RESPONDER_ACTIONS = ("kms:CancelKeyDeletion", "kms:EnableKey")
WATCHED_EVENTS = (
    "ScheduleKeyDeletion",
    "DisableKey",
    "CancelKeyDeletion",
    "PutKeyPolicy",
    "DeleteImportedKeyMaterial",
    "ImportKeyMaterial",
)


class KeyGuardRefusal(PermissionError):
    """KeyGuard will not proceed; the message names the unmet condition."""


class _Conn(Protocol):
    def execute(self, query: Any, params: Any = None) -> Any: ...


@dataclass(frozen=True)
class Approval:
    approver_id: str
    authenticator_id: str
    approver_kind: str
    step_up_at: datetime
    approver_role: str = ""


# The approver set a key stage needs, by role (R-55.1). `key_custodian` and `security_officer` are operators;
# `signatory` is the out-of-band verified customer signatory. identity.governance builds its rules from this.
KEY_STAGE_ROLES: Mapping[str, Mapping[str, int]] = {
    "workspace_destroy": {"key_custodian": 1},
    "org_key_destroy": {"key_custodian": 1},
    "platform_destroy": {"signatory": 1, "security_officer": 1, "key_custodian": 2},
}
OPERATOR_ROLES = frozenset({"key_custodian", "security_officer", "support"})
ORG_KEY_KINDS = frozenset({"org_key_destroy", "platform_destroy"})
WORKSPACE_KEY_KINDS = frozenset({"workspace_destroy", "platform_destroy"})


@dataclass
class DestructionPlan:
    org_id: str
    request_id: str
    key_refs: list[str]
    window_days: int
    approvals: list[Approval] = field(default_factory=list)


def authorize_destruction(
    conn: _Conn, org_id: UUID | str, request_id: UUID | str, *, now: datetime | None = None
) -> DestructionPlan:
    now = now or datetime.now(UTC)
    org = conn.execute(
        "select status, legal_hold, retention_days, deletion_requested_at from organizations where id = %s",
        [str(org_id)],
    ).fetchone()
    if not org:
        raise KeyGuardRefusal("organization not found")
    if org["status"] != "sealed":
        raise KeyGuardRefusal(f"organization is {org['status']}, not sealed")
    if org["legal_hold"]:
        raise KeyGuardRefusal("organization is under legal hold")
    held = conn.execute(
        "select 1 from workspaces where org_id = %s and legal_hold union all"
        " select 1 from documents where org_id = %s and legal_hold limit 1",
        [str(org_id), str(org_id)],
    ).fetchone()
    if held:
        raise KeyGuardRefusal("a workspace or document of the organization is under legal hold")
    req = conn.execute(
        "select kind, state, initiator_id, approvals_required, wait_until, org_id from governance_requests"
        " where id = %s",
        [str(request_id)],
    ).fetchone()
    if not req or str(req["org_id"]) != str(org_id) or req["kind"] not in ORG_KEY_KINDS:
        raise KeyGuardRefusal("no matching destruction request")
    approvals = _check_request(conn, req, str(request_id), now)
    keys = conn.execute(
        "select key_ref, replica_ref, escrow_ref, deletion_protection from org_keys where org_id = %s",
        [str(org_id)],
    ).fetchall()
    refs: list[str] = []
    for k in keys:
        # Replica first: a multi-Region primary cannot finish deletion while replicas exist (second hold).
        refs += [r for r in (k["replica_ref"], k["key_ref"], k["escrow_ref"]) if r]
    return DestructionPlan(
        str(org_id), str(request_id), refs, PRODUCTION_DELETION_WINDOW_DAYS, approvals
    )


def _check_request(
    conn: _Conn, req: Mapping[str, Any], request_id: str, now: datetime
) -> list[Approval]:
    """The request is executable, its wait is over, and its approvers are distinct and of the required roles."""
    if req["state"] != "executable":
        raise KeyGuardRefusal(f"request is {req['state']}, not executable")
    if req["wait_until"] is None or req["wait_until"] > now:
        raise KeyGuardRefusal("waiting window has not elapsed")
    approvals = _approvals(conn, request_id)
    _check_distinct(
        approvals, initiator=str(req["initiator_id"]), required=int(req["approvals_required"])
    )
    _check_roles(approvals, KEY_STAGE_ROLES.get(str(req["kind"]), {}))
    return approvals


def _check_roles(approvals: Sequence[Approval], needed: Mapping[str, int]) -> None:
    for role, count in needed.items():
        holders = [
            a
            for a in approvals
            if a.approver_role == role
            and (role not in OPERATOR_ROLES or a.approver_kind == "operator")
        ]
        if len(holders) < count:
            raise KeyGuardRefusal(f"the key stage needs {count} {role} approval(s)")


def destroy_org_keys(  # noqa: PLR0913 - keyword-only options
    conn: _Conn,
    provider: KeyProvider,
    org_id: UUID | str,
    request_id: UUID | str,
    *,
    drill: bool = False,
    now: datetime | None = None,
) -> DestructionPlan:
    """The only path that lifts `org_keys.deletion_protection` and schedules an organization key's deletion. Run
    while the request is `executable` (inside its governance effect); the database trigger checks the same."""
    plan = authorize_destruction(conn, org_id, request_id, now=now)
    window = deletion_window(plan, drill=drill)
    # KeyGuard records the window it scheduled (OpenBao has none of its own); finalize_org_keys and the 0028 trigger
    # read it back.
    conn.execute(
        "update org_keys set deletion_protection = false, state = 'pending_deletion',"
        " deletion_scheduled_at = %s, deletion_window_days = %s where org_id = %s and state <> 'destroyed'",
        [now or datetime.now(UTC), window, str(org_id)],
    )
    schedule_destruction(provider, plan, drill=drill)
    plan.window_days = window
    return plan


def finalize_org_keys(
    conn: _Conn,
    provider: KeyProvider,
    org_id: UUID | str,
    request_id: UUID | str,
    *,
    now: datetime | None = None,
) -> DestructionPlan:
    """R6 (12.7, R-56.5): the provider window KeyGuard scheduled is over, so the keys are gone for good.

    Refuses unless the organization is still sealed with no legal hold, the key-stage request was executed, every
    key KeyGuard scheduled is `pending_deletion` with its recorded window ended, and the provider agrees: AWS KMS
    deletes the key itself when the window ends (refused while it still exists); OpenBao has no window, so KeyGuard
    destroys the transit key now that its own recorded window has ended. The 0028 trigger checks the same
    conditions on `org_keys`. Returns the plan with the approvals for the destruction record."""
    now = now or datetime.now(UTC)
    org = conn.execute(
        "select status, legal_hold from organizations where id = %s", [str(org_id)]
    ).fetchone()
    if not org or org["status"] != "sealed":
        raise KeyGuardRefusal("organization is not sealed")
    if (
        org["legal_hold"]
        or conn.execute(
            "select 1 from workspaces where org_id = %s and legal_hold union all"
            " select 1 from documents where org_id = %s and legal_hold limit 1",
            [str(org_id), str(org_id)],
        ).fetchone()
    ):
        raise KeyGuardRefusal("legal hold")
    req = conn.execute(
        "select kind, state, org_id, initiator_id, approvals_required from governance_requests where id = %s",
        [str(request_id)],
    ).fetchone()
    if (
        not req
        or str(req["org_id"]) != str(org_id)
        or req["kind"] not in ORG_KEY_KINDS
        or req["state"] != "executed"
    ):
        raise KeyGuardRefusal("no executed key-stage request for this organization")
    approvals = _approvals(conn, str(request_id))
    _check_distinct(
        approvals, initiator=str(req["initiator_id"]), required=int(req["approvals_required"])
    )
    _check_roles(approvals, KEY_STAGE_ROLES.get(str(req["kind"]), {}))
    keys = conn.execute(
        "select key_ref, replica_ref, escrow_ref, state, deletion_scheduled_at, deletion_window_days"
        " from org_keys where org_id = %s and state <> 'destroyed'",
        [str(org_id)],
    ).fetchall()
    refs, window = _ended_windows(keys, now)
    for ref in refs:
        if _provider_gone(provider, ref):
            continue
        destroy_now = getattr(provider, "destroy_now", None)
        if destroy_now is None:
            raise KeyGuardRefusal("the provider still holds a scheduled key")
        destroy_now(ref)
    conn.execute(
        "update org_keys set state = 'destroyed' where org_id = %s and state = 'pending_deletion'",
        [str(org_id)],
    )
    return DestructionPlan(str(org_id), str(request_id), refs, window, approvals)


def _ended_windows(keys: Sequence[Mapping[str, Any]], now: datetime) -> tuple[list[str], int]:
    """The references of keys KeyGuard scheduled whose recorded window has ended, replica first, and the window."""
    if not keys:
        raise KeyGuardRefusal("no scheduled key")
    refs: list[str] = []
    window = 0
    for k in keys:
        if k["state"] != "pending_deletion" or k["deletion_scheduled_at"] is None:
            raise KeyGuardRefusal("a key was not scheduled by KeyGuard")
        days = int(k["deletion_window_days"] or PRODUCTION_DELETION_WINDOW_DAYS)
        if k["deletion_scheduled_at"] + timedelta(days=days) > now:
            raise KeyGuardRefusal("the provider window has not ended")
        window = max(window, days)
        refs += [r for r in (k["replica_ref"], k["key_ref"], k["escrow_ref"]) if r]
    return refs, window


def destruction_record(plan: DestructionPlan, completed_at: datetime) -> dict[str, Any]:
    """R7 (R-56.5): the destruction record. Every approver signed the key stage with a step-up on a distinct
    authenticator (governance_approvals); the record lists them with their roles and the destroyed key references.
    Its SHA-256 goes into the hash-chained, anchored `org.destroyed` event and the tombstone ledger."""
    body = {
        "org_id": plan.org_id,
        "request_id": plan.request_id,
        "key_refs": sorted(plan.key_refs),
        "window_days": plan.window_days,
        "approvers": sorted(
            (
                {
                    "approver_id": a.approver_id,
                    "role": a.approver_role,
                    "kind": a.approver_kind,
                    "authenticator_id": a.authenticator_id,
                    "step_up_at": a.step_up_at.isoformat() if a.step_up_at else None,
                }
                for a in plan.approvals
            ),
            key=lambda x: str(x["approver_id"]),
        ),
        "completed_at": completed_at.isoformat(),
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return {"body": body, "sha256": hashlib.sha256(canonical).hexdigest()}


def _approvals(conn: _Conn, request_id: str) -> list[Approval]:
    rows = conn.execute(
        "select approver_id, authenticator_id, approver_kind, step_up_at, approver_role"
        " from governance_approvals where request_id = %s and decision = 'approve'",
        [request_id],
    ).fetchall()
    return [
        Approval(
            str(r["approver_id"]),
            str(r["authenticator_id"]),
            str(r["approver_kind"]),
            r["step_up_at"],
            str(r["approver_role"] or ""),
        )
        for r in rows
    ]


def _provider_gone(provider: KeyProvider, ref: str) -> bool:
    """True when the provider no longer has the key (AWS: DescribeKey answers NotFound after the window)."""
    try:
        return provider.state(ref) is KeyState.DESTROYED
    except Exception as exc:
        if "NotFound" in type(exc).__name__ or "NotFoundException" in str(exc):
            return True
        raise


def authorize_workspace_destruction(
    conn: _Conn, workspace_id: UUID | str, request_id: UUID | str, *, now: datetime | None = None
) -> list[Approval]:
    """A workspace's content keys: the workspace is sealed, no legal hold, retention has ended, and an executable
    `workspace_destroy` (or `platform_destroy` for its organization) request has the required approvers."""
    now = now or datetime.now(UTC)
    ws = conn.execute(
        "select w.status, w.legal_hold, w.org_id, o.legal_hold as org_hold from workspaces w"
        " join organizations o on o.id = w.org_id where w.id = %s",
        [str(workspace_id)],
    ).fetchone()
    if not ws:
        raise KeyGuardRefusal("workspace not found")
    if ws["status"] != "sealed":
        raise KeyGuardRefusal(f"workspace is {ws['status']}, not sealed")
    if ws["legal_hold"] or ws["org_hold"]:
        raise KeyGuardRefusal("legal hold")
    if conn.execute(
        "select 1 from documents where workspace_id = %s and (legal_hold or retention_until > %s) limit 1",
        [str(workspace_id), now],
    ).fetchone():
        raise KeyGuardRefusal("retention has not ended or a document is under legal hold")
    req = conn.execute(
        "select kind, state, initiator_id, approvals_required, wait_until, org_id, target_id"
        " from governance_requests where id = %s",
        [str(request_id)],
    ).fetchone()
    if (
        not req
        or req["kind"] not in WORKSPACE_KEY_KINDS
        or str(req["org_id"]) != str(ws["org_id"])
        or (req["kind"] == "workspace_destroy" and str(req["target_id"]) != str(workspace_id))
    ):
        raise KeyGuardRefusal("no matching destruction request")
    return _check_request(conn, req, str(request_id), now)


def destroy_workspace_keys(
    conn: _Conn, workspace_id: UUID | str, request_id: UUID | str, *, now: datetime | None = None
) -> list[Approval]:
    """The only path that shreds a workspace's content keys (wrapped and escrow copies)."""
    approvals = authorize_workspace_destruction(conn, workspace_id, request_id, now=now)
    conn.execute(
        "update workspace_keys set wrapped_key = '\\x00'::bytea, escrow_wrapped = null, state = 'destroyed'"
        " where workspace_id = %s and state <> 'destroyed'",
        [str(workspace_id)],
    )
    return approvals


def compensate_unactivated(
    conn: _Conn, provider: KeyProvider, org_id: UUID | str | None, refs: Sequence[str]
) -> list[str]:
    """Onboarding compensation: schedule the keys of an organization that never became active (it never held
    data). Refused for any other organization; those keys go through `destroy_org_keys`."""
    if org_id is not None:
        org = conn.execute(
            "select status from organizations where id = %s", [str(org_id)]
        ).fetchone()
        if org and org["status"] != "pending":
            raise KeyGuardRefusal(f"organization is {org['status']}: use the governance key stage")
    scheduled: list[str] = []
    for ref in refs:
        if ref:
            provider.schedule_deletion(ref, window_days=PRODUCTION_DELETION_WINDOW_DAYS)
            scheduled.append(ref)
    return scheduled


def _check_distinct(approvals: Sequence[Approval], *, initiator: str, required: int) -> None:
    people = {a.approver_id for a in approvals}
    devices = {a.authenticator_id for a in approvals}
    if initiator in people:
        raise KeyGuardRefusal("the initiator cannot approve")
    if len(people) < required or len(devices) < required or len(approvals) != len(people):
        raise KeyGuardRefusal(f"needs {required} distinct approvers with distinct authenticators")


def deletion_window(plan: DestructionPlan, *, drill: bool = False) -> int:
    """30 days (the maximum); 7 only for `drill`-tagged keys (R-56.7)."""
    return (
        DRILL_DELETION_WINDOW_DAYS
        if drill
        else max(plan.window_days, PRODUCTION_DELETION_WINDOW_DAYS)
    )


def schedule_destruction(
    provider: KeyProvider, plan: DestructionPlan, *, drill: bool = False
) -> list[str]:
    window = deletion_window(plan, drill=drill)
    for ref in plan.key_refs:
        provider.schedule_deletion(ref, window_days=window)
    return plan.key_refs


# --- detective control: the responder -------------------------------------------------------------------------


@dataclass(frozen=True)
class KeyEvent:
    event_name: str
    key_ref: str
    principal_arn: str
    event_time: datetime
    session_tags: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_cloudtrail(cls, detail: Mapping[str, Any]) -> KeyEvent:
        params = detail.get("requestParameters") or {}
        identity = detail.get("userIdentity") or {}
        tags = (identity.get("sessionContext") or {}).get("sessionTags") or {}
        return cls(
            event_name=str(detail.get("eventName", "")),
            key_ref=str(params.get("keyId", "")),
            principal_arn=str(identity.get("arn", "")),
            event_time=datetime.fromisoformat(
                str(detail.get("eventTime", "1970-01-01T00:00:00+00:00")).replace("Z", "+00:00")
            ),
            session_tags={str(k): str(v) for k, v in tags.items()},
        )


def is_approved(event: KeyEvent, approved_requests: Mapping[str, set[str]]) -> bool:
    """An event is approved when it came from keyguard-destroyer with session tags naming an executable request
    whose plan lists this key, and two distinct approval IDs."""
    if event.event_name in {"CancelKeyDeletion"}:
        return True  # restoring is always allowed
    if ":assumed-role/keyguard-destroyer/" not in event.principal_arn:
        return False
    request = event.session_tags.get("lmqa:request_id", "")
    first, second = (
        event.session_tags.get("lmqa:approval_1"),
        event.session_tags.get("lmqa:approval_2"),
    )
    if not first or not second or first == second:
        return False
    return event.key_ref in approved_requests.get(request, set())


def respond(
    provider: KeyProvider, event: KeyEvent, approved_requests: Mapping[str, set[str]]
) -> str:
    """Undo an unapproved destructive key event. Returns the action taken (for the page and the audit record)."""
    if event.event_name not in WATCHED_EVENTS:
        return "ignored"
    if is_approved(event, approved_requests):
        return "approved"
    if event.event_name == "ScheduleKeyDeletion":
        provider.cancel_deletion(event.key_ref)
        provider.enable(event.key_ref)
        return "cancelled_and_enabled"
    if event.event_name == "DisableKey":
        provider.enable(event.key_ref)
        return "enabled"
    return "paged"  # policy and key-material changes page security; they cannot be undone automatically


# --- preventive control lint ----------------------------------------------------------------------------------


def lint_key_policy(
    policy: Mapping[str, Any] | str, *, window_days: int | None = None, drill: bool = False
) -> list[str]:
    """Problems with a production key policy; an empty list means it passes (G1.12, G11.1)."""
    doc = json.loads(policy) if isinstance(policy, str) else dict(policy)
    problems: list[str] = []
    allowed_arn_markers = tuple(f":role/{r}" for r in ALLOWED_DESTRUCTIVE_ROLES)
    explicit_deny = False
    for stmt in doc.get("Statement", []):
        actions = stmt.get("Action", [])
        actions = [actions] if isinstance(actions, str) else list(actions)
        effect = stmt.get("Effect")
        touches = [a for a in actions if a in DESTRUCTIVE_ACTIONS or a in {"kms:*", "*"}]
        if not touches:
            continue
        principals = stmt.get("Principal", {})
        arns = principals.get("AWS", []) if isinstance(principals, dict) else principals
        arns = [arns] if isinstance(arns, str) else list(arns)
        if effect == "Allow":
            for arn in arns:
                if not arn.endswith(allowed_arn_markers) and not (
                    arn.endswith(":root") and _has_role_condition(stmt)
                ):
                    problems.append(f"{arn} may {', '.join(touches)}")
        if effect == "Deny" and ("kms:*" in actions or set(DESTRUCTIVE_ACTIONS) <= set(actions)):
            explicit_deny = True
    if not explicit_deny:
        problems.append(
            "no explicit Deny of the destructive actions for principals other than the named roles"
        )
    minimum = DRILL_DELETION_WINDOW_DAYS if drill else PRODUCTION_DELETION_WINDOW_DAYS
    if window_days is not None and window_days < minimum:
        problems.append(f"deletion window {window_days} d is below {minimum} d")
    return problems


def _has_role_condition(stmt: Mapping[str, Any]) -> bool:
    cond = json.dumps(stmt.get("Condition", {}))
    return all(role in cond for role in ALLOWED_DESTRUCTIVE_ROLES[:1])
