"""Co-owner management (task 23.2; R-1.9, R-9.3, R-15.1 to R-15.5, R-72.1, R-72.2; blueprint 7.5, 6.7 `co_owner_set`).

    invite   the primary Super Admin names the invitee's email: an email-bound invite (migration 0030) plus a
             `co_owner_set` governance request whose target is the co-owner membership to be. The code is returned
             once. Refused while a co-owner exists or another invite is open (R-15.2).
    accept   the invitee, signed in with a passkey (fresh step-up) and holding no membership, posts the code. The
             verified email must match the invite. The membership is created `pending_approval` (no access), the
             acceptance is the request's one approval (approver role `invitee`), which starts the 72-hour cooling-off
             (R-15.3), and every admin of the organization is notified.
    effect   when the wait ends, the governance clock runs `co_owner_effect`: the membership becomes `active` and
             `co_owner_set_effect` (identity.lifecycle) marks it co-owner. The role is `super_admin` (R-15.4).
    remove   the primary Super Admin ends the co-owner membership, or cancels an open invite and its request.
    status   state only: none, invited, cooling_off, active or suspended, with dates; never the invitee's email.
    prompt   R-15.5: an active organization without a co-owner 14 days after activation; `GET /v1/me` reports it.

Every code failure answers the one `CodeInvalid` message; the true reason goes to `join_attempts` and the audit log.
Audit metadata carries reason codes and IDs only (R-60.5). Every database step runs in the system context
(`identity:co_owner`) after the caller was checked here, like the governance service.

Internal routes (identity deployable, gateway credential and a context token, as `identity.api`):
    GET    /internal/v1/org/co-owner                  status
    GET    /internal/v1/org/co-owner/prompt           {"designate_co_owner": bool}
    POST   /internal/v1/org/co-owner/invite           {email}; step-up proof in the signed `actor` claim
    POST   /internal/v1/org/co-owner/accept           {code}; the caller may hold no membership (unscoped token)
    DELETE /internal/v1/org/co-owner                  step-up proof in the signed `actor` claim
"""

# No `from __future__ import annotations`: route signatures use the local aliases `Ctx` and `Who`.

import hashlib
import hmac
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import psycopg
from fastapi import Depends, FastAPI
from pydantic import BaseModel, Field

import lmqa_audit
from identity.governance import GovernanceService
from identity.lifecycle import TEMPLATES, co_owner_set_effect
from identity.service import CodeInvalid, IdentityService, jsonable
from lmqa_auth.context import ContextClaims
from lmqa_models.errors import BadRequest, Conflict, Forbidden, NotFound
from lmqa_models.policy import Policy
from lmqa_models.principal import Actor, Principal
from lmqa_security import codes

log = logging.getLogger("identity.co_owner")

ConnFactory = Callable[[], AbstractContextManager[Any]]
KIND = "co_owner_set"
INVITE_REASON = "co_owner_invite"
CODE_KIND: codes.Kind = (
    "org"  # 64 Crockford characters with a check character; hashed under its own domain below
)
CODE_DOMAIN = "co_owner"
LIVE = ("pending_approval", "active", "suspended")
OPEN_INVITE = ("pending", "accepted")
OPEN_REQUEST = ("requested", "approved", "waiting", "executable")
PROMPT_AFTER = timedelta(days=14)
EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{1,63}")

# Notification kinds this module sends; the Notifier refuses unknown kinds, so they are added to its table here.
TEMPLATES.setdefault(
    "co_owner_accepted",
    (
        "A co-owner accepted the invitation",
        "A co-owner accepted the invitation to {org}. They become co-owner after a 72-hour waiting period.",
    ),
)
TEMPLATES.setdefault(
    "co_owner_effective",
    ("A co-owner was added", "{org} now has a co-owner who shares the owner's approvals."),
)
TEMPLATES.setdefault(
    "co_owner_removed",
    ("The co-owner was removed", "The co-owner of {org} was removed by the organization owner."),
)


def _mac(pepper: str, code: str) -> bytes:
    return hmac.new(
        codes.pepper_bytes(pepper), f"{CODE_DOMAIN}:{code}".encode(), hashlib.sha256
    ).digest()


def _normalize_email(raw: str) -> str:
    email = raw.strip().lower()
    if len(email) > 254 or not EMAIL.fullmatch(email):
        raise BadRequest("Enter a valid email address.")
    return email


def _audit(conn: Any, org_id: Any, actor_id: Any, action: str, target: Any, **payload: Any) -> None:
    lmqa_audit.append(
        conn,
        org_id=org_id,
        actor_id=actor_id,
        action=action,
        target_type="co_owner_invite",
        target_id=target,
        payload={k: str(v) for k, v in payload.items()},
    )


def _notify(conn: Any, org_id: Any, kind: str, *, exclude: Any = None, also: Any = None) -> None:
    """Every active admin and Super Admin of the organization (R-15.3), minus `exclude`, plus `also`."""
    conn.execute(
        "insert into notifications (org_id, to_user_id, kind, template_vars)"
        " select %s, m.user_id, %s, '{}'::jsonb from memberships m where m.org_id = %s and m.status = 'active'"
        " and m.role in ('admin', 'super_admin') and m.user_id is distinct from %s",
        [org_id, kind, org_id, exclude],
    )
    if also is not None:
        conn.execute(
            "insert into notifications (org_id, to_user_id, kind, template_vars)"
            " values (%s, %s, %s, '{}'::jsonb)",
            [org_id, also, kind],
        )


def co_owner_effect(conn: Any, request: dict[str, Any]) -> None:
    """The `co_owner_set` effect after the cooling-off: activate the accepted membership, then reuse
    `co_owner_set_effect` to mark it co-owner. Raises (the request fails, nothing changes) unless the invite was
    accepted, the membership is still pending and the organization has no live co-owner (R-1.9)."""
    invite = conn.execute(
        "select * from co_owner_invites where governance_request_id = %s for update",
        [request["id"]],
    ).fetchone()
    if not invite or invite["state"] != "accepted":
        raise RuntimeError("the co-owner invitation was not accepted")
    member = conn.execute(
        "select id, user_id, org_id, role, status from memberships where id = %s for update",
        [request["target_id"]],
    ).fetchone()
    if (
        not member
        or member["status"] != "pending_approval"
        or member["role"] != "super_admin"
        or str(member["org_id"]) != str(request["org_id"])
    ):
        raise RuntimeError("the co-owner membership is not pending")
    if conn.execute(
        "select 1 from memberships where org_id = %s and co_owner and status = any(%s)",
        [request["org_id"], list(LIVE)],
    ).fetchone():
        raise RuntimeError("the organization already has a co-owner")
    # System actor: `membership` pending_approval -> active (guard governance_executed).
    conn.execute(
        "update memberships set status = 'active', state_reason = 'approved', decided_at = now()"
        " where id = %s and status = 'pending_approval'",
        [member["id"]],
    )
    co_owner_set_effect(conn, request)
    conn.execute(
        "update co_owner_invites set state = 'effective', effective_at = now(), updated_at = now()"
        " where id = %s",
        [invite["id"]],
    )
    _notify(conn, request["org_id"], "co_owner_effective")
    _audit(
        conn,
        request["org_id"],
        None,
        "co_owner.effective",
        invite["id"],
        request=request["id"],
        membership=member["id"],
    )


def register_co_owner_effect(governance: GovernanceService) -> None:
    governance.register(KIND, co_owner_effect)


class CoOwnerService:
    def __init__(
        self,
        conn: ConnFactory,
        identity: IdentityService,
        governance: GovernanceService,
        policy: Policy,
    ) -> None:
        self._conn = conn
        self._identity = identity
        self._governance = governance
        self._policy = policy

    # ------------------------------------------------------------------ checks
    @staticmethod
    def _super_admin(p: Principal) -> str:
        m = p.membership
        if m is None or m.role != "super_admin" or not m.active:
            raise NotFound("Not found")
        return m.org_id

    def _owner(self, conn: Any, p: Principal) -> str:
        """The organization of the caller when they are its active primary Super Admin (not the co-owner)."""
        org_id = self._super_admin(p)
        assert p.membership is not None
        row = conn.execute(
            "select co_owner from memberships where id = %s and status = 'active'",
            [p.membership.id],
        ).fetchone()
        if row is None or row["co_owner"]:
            raise Forbidden("Only the organization owner can manage the co-owner.")
        return org_id

    def _fresh(self, actor: Actor) -> None:
        """Passkey step-up within `step_up_max_age` (the gateway sets `step_up_at` only for a strong login)."""
        if not actor.authenticator_id or actor.step_up_at is None:
            raise Forbidden("step_up_required")
        if (datetime.now(UTC) - actor.step_up_at).total_seconds() > self._policy.step_up_max_age:
            raise Forbidden("step_up_required")

    @staticmethod
    def _sweep(conn: Any, org_id: Any) -> None:
        """Close invites whose request ended (cancelled, expired, rejected, failed) or that expired unaccepted, and
        drop the pending membership an ended acceptance left behind."""
        rows = conn.execute(
            "select i.id, i.state, i.membership_id, i.expires_at, r.state as request_state"
            " from co_owner_invites i join governance_requests r on r.id = i.governance_request_id"
            " where i.org_id = %s and i.state = any(%s) for update of i",
            [org_id, list(OPEN_INVITE)],
        ).fetchall()
        now = datetime.now(UTC)
        for row in rows:
            request_state = row["request_state"]
            unaccepted_late = row["state"] == "pending" and row["expires_at"] <= now
            if request_state == "executed" or (
                request_state in OPEN_REQUEST and not unaccepted_late
            ):
                continue  # still open, or the effect already ran (it sets `effective` itself)
            if request_state == "cancelled":
                to = "cancelled"
            elif request_state == "expired" or request_state in OPEN_REQUEST:
                to = "expired"
            else:
                to = "failed"
            conn.execute(
                "update co_owner_invites set state = %s, ended_at = now(), updated_at = now() where id = %s",
                [to, row["id"]],
            )
            conn.execute(
                "delete from memberships where id = %s and status = 'pending_approval'",
                [row["membership_id"]],
            )

    @staticmethod
    def _live_co_owner(conn: Any, org_id: Any) -> Any:
        return conn.execute(
            "select id, user_id, status, decided_at from memberships where org_id = %s and co_owner"
            " and status = any(%s) for update",
            [org_id, list(LIVE)],
        ).fetchone()

    @staticmethod
    def _open_invite(conn: Any, org_id: Any) -> Any:
        return conn.execute(
            "select i.*, r.state as request_state, r.wait_until from co_owner_invites i"
            " join governance_requests r on r.id = i.governance_request_id"
            " where i.org_id = %s and i.state = any(%s) for update of i",
            [org_id, list(OPEN_INVITE)],
        ).fetchone()

    @staticmethod
    def _prompt_due(conn: Any, org_id: Any) -> bool:
        """R-15.5: active for 14 days, no co-owner and no open invite. Every organization counts as production: the
        schema has no trial or demo organizations."""
        row = conn.execute(
            "select o.status = 'active' and o.state_changed_at <= %s"
            " and not exists (select 1 from memberships m where m.org_id = o.id and m.co_owner"
            "   and m.status = any(%s))"
            " and not exists (select 1 from co_owner_invites i where i.org_id = o.id and i.state = any(%s))"
            " as due from organizations o where o.id = %s",
            [datetime.now(UTC) - PROMPT_AFTER, list(LIVE), list(OPEN_INVITE), org_id],
        ).fetchone()
        return bool(row and row["due"])

    # ------------------------------------------------------------------ reads
    def status(self, p: Principal) -> dict[str, Any]:
        org_id = self._super_admin(p)
        assert p.membership is not None
        with self._conn() as conn:
            self._sweep(conn, org_id)
            me = conn.execute(
                "select co_owner from memberships where id = %s", [p.membership.id]
            ).fetchone()
            out: dict[str, Any] = {
                "state": "none",
                "you_are_co_owner": bool(me and me["co_owner"]),
                "designate_prompt": self._prompt_due(conn, org_id),
            }
            co = self._live_co_owner(conn, org_id)
            if co is not None:
                out.update(state=co["status"], membership_id=co["id"], since=co["decided_at"])
                return jsonable(out)
            invite = self._open_invite(conn, org_id)
            if invite is not None:
                out.update(
                    state="invited" if invite["state"] == "pending" else "cooling_off",
                    invite_id=invite["id"],
                    request_id=invite["governance_request_id"],
                    lookup_id=invite["lookup_id"],
                    invited_at=invite["created_at"],
                    expires_at=invite["expires_at"],
                    accepted_at=invite["accepted_at"],
                    effective_at=invite["wait_until"],
                )
        return jsonable(out)

    def prompt(self, p: Principal) -> bool:
        m = p.membership
        if m is None or m.role != "super_admin" or not m.active:
            return False
        with self._conn() as conn:
            me = conn.execute("select co_owner from memberships where id = %s", [m.id]).fetchone()
            if me is None or me["co_owner"]:
                return False
            return self._prompt_due(conn, m.org_id)

    # ------------------------------------------------------------------ invite (R-15.1, R-15.2)
    def _peppers(self) -> codes.Peppers:
        # The join-code pepper ring (CODE_PEPPER_*), shared with the Organization and Admin Codes on purpose.
        return self._identity._peppers()

    def _insert_invite(  # noqa: PLR0913, PLR0917 - the invite row's inputs
        self,
        conn: Any,
        org_id: str,
        request: Mapping[str, Any],
        membership_id: str,
        index: bytes,
        p: Principal,
    ) -> tuple[Any, codes.NewCode]:
        peppers = self._peppers()
        pepper = peppers.get(peppers.current)
        if not pepper:
            raise codes.PepperMissingError(f"CODE_PEPPER_{peppers.current.upper()} is not set")
        for _ in range(3):  # a lookup-ID collision (32^8 space) is retried with a fresh code
            new = codes.generate(CODE_KIND)
            try:
                with conn.transaction():
                    row = conn.execute(
                        "insert into co_owner_invites (org_id, governance_request_id, membership_id,"
                        " lookup_id, code_hmac, pepper_id, email_blind_index, invited_by, expires_at)"
                        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id, expires_at",
                        [
                            org_id,
                            request["id"],
                            membership_id,
                            new.lookup_id,
                            _mac(pepper, new.code),
                            peppers.current,
                            index,
                            p.user_id,
                            request["expires_at"],
                        ],
                    ).fetchone()
            except psycopg.errors.UniqueViolation as exc:
                if "co_owner_invites_one_open" in str(exc):
                    raise Conflict("A co-owner invitation is already open.") from exc
                continue
            return row, new
        raise Conflict("Could not create an invitation. Try again.")  # pragma: no cover

    def invite(self, actor: Actor, p: Principal, email: str) -> dict[str, Any]:
        address = _normalize_email(email)
        with self._conn() as conn:
            org_id = self._owner(conn, p)
            self._sweep(conn, org_id)
            if self._live_co_owner(conn, org_id) is not None:
                raise Conflict("This organization already has a co-owner.")
            if self._open_invite(conn, org_id) is not None:
                raise Conflict(
                    "A co-owner invitation is already open. Cancel it before inviting again."
                )
            index = self._identity.keys.blind_index(conn, address)
            mine = conn.execute(
                "select email_blind_index from users where id = %s", [p.user_id]
            ).fetchone()
            if index is None:
                raise BadRequest("Enter a valid email address.")
            if (
                mine
                and mine["email_blind_index"] is not None
                and bytes(mine["email_blind_index"]) == bytes(index)
            ):
                raise BadRequest("The co-owner must use a different email address from yours.")
        membership_id = str(uuid.uuid4())
        request = self._governance.create(
            actor, org_id=org_id, kind=KIND, target_id=membership_id, reason_code=INVITE_REASON
        )
        try:
            with self._conn() as conn:
                row, new = self._insert_invite(conn, org_id, request, membership_id, index, p)
                invitee = conn.execute(
                    "select id from users where email_blind_index = %s", [index]
                ).fetchone()
                if invitee is not None:
                    conn.execute(
                        "insert into notifications (org_id, to_user_id, kind, template_vars)"
                        " values (%s, %s, 'co_owner_invited', '{}'::jsonb)",
                        [org_id, invitee["id"]],
                    )
                _audit(
                    conn,
                    org_id,
                    p.user_id,
                    "co_owner.invited",
                    row["id"],
                    request=request["id"],
                    lookup_id=new.lookup_id,
                )
        except BaseException:
            self._governance.cancel(actor, str(request["id"]))
            raise
        return {
            "code": new.display,  # shown once; only its keyed HMAC is stored
            "lookup_id": new.lookup_id,
            "invite_id": str(row["id"]),
            "request_id": str(request["id"]),
            "expires_at": row["expires_at"].isoformat(),
            "state": "invited",
        }

    # ------------------------------------------------------------------ accept (R-15.3, R-15.4)
    def _refuse(self, p: Principal, lookup_id: str | None, reason: str, row: Any) -> None:
        """Record the true reason in its own transaction (it survives the caller's rollback)."""
        with self._conn() as conn:
            conn.execute(
                "insert into join_attempts (lookup_id, user_id, outcome, true_reason)"
                " values (%s, %s, 'rejected', %s)",
                [lookup_id, p.user_id, f"co_owner_{reason}"],
            )
            if row is not None:
                _audit(
                    conn,
                    row["org_id"],
                    p.user_id,
                    "co_owner.accept_rejected",
                    row["id"],
                    reason=reason,
                )

    @staticmethod
    def _rejection(row: Any, valid: bool, caller_index: Any, p: Principal) -> str | None:  # noqa: PLR0911 - one return per true reason
        if row is None:
            return "unknown_lookup_id"
        if not valid:
            return "mismatch"
        if row["state"] != "pending":
            return str(row["state"])
        if row["expires_at"] <= datetime.now(UTC) or row["request_state"] != "requested":
            return "expired"
        if row["org_status"] != "active":
            return "scope_inactive"
        if str(row["invited_by"]) == p.user_id:
            return "self"
        if caller_index is None or bytes(caller_index) != bytes(row["email_blind_index"]):
            return "email_mismatch"
        return None

    def accept(self, actor: Actor, p: Principal, raw_code: str) -> dict[str, Any]:
        if p.membership is not None:
            raise Conflict("You already have a membership. One membership per person is supported.")
        self._fresh(actor)
        code = codes.parse(raw_code, CODE_KIND)
        lookup_id = codes.lookup_of(raw_code)
        peppers = self._peppers()
        reason: str | None
        with self._conn() as conn:
            row = None
            if code is not None:
                row = conn.execute(
                    "select i.*, r.state as request_state, o.status as org_status, o.name as org_name"
                    " from co_owner_invites i join governance_requests r on r.id = i.governance_request_id"
                    " join organizations o on o.id = i.org_id where i.lookup_id = %s for update of i",
                    [code[: codes.LOOKUP_LEN]],
                ).fetchone()
            pepper = peppers.get(row["pepper_id"]) if row else None
            expected = _mac(pepper or peppers.get(peppers.current) or "0" * 64, code or "")
            valid = (
                row is not None
                and pepper is not None
                and hmac.compare_digest(expected, bytes(row["code_hmac"]))
            )
            caller = conn.execute(
                "select email_blind_index from users where id = %s", [p.user_id]
            ).fetchone()
            reason = (
                "format"
                if code is None
                else self._rejection(row, valid, caller["email_blind_index"] if caller else None, p)
            )
            if reason is None and row is not None:
                try:
                    with conn.transaction():
                        conn.execute(
                            "insert into memberships (id, user_id, org_id, role, status, state_reason)"
                            " values (%s, %s, %s, 'super_admin', 'pending_approval', 'requested')",
                            [row["membership_id"], p.user_id, row["org_id"]],
                        )
                except psycopg.errors.UniqueViolation as exc:
                    raise Conflict("You already have a membership.") from exc
                conn.execute(
                    "update co_owner_invites set state = 'accepted', invitee_user_id = %s, accepted_at = now(),"
                    " updated_at = now() where id = %s",
                    [p.user_id, row["id"]],
                )
                _audit(
                    conn,
                    row["org_id"],
                    p.user_id,
                    "co_owner.accepted",
                    row["id"],
                    request=row["governance_request_id"],
                    membership=row["membership_id"],
                )
        if reason is not None or row is None:
            self._refuse(p, lookup_id, reason or "unknown_lookup_id", row)
            raise CodeInvalid
        invitee = Actor(
            id=p.user_id,
            kind="user",
            roles=frozenset({"invitee"}),
            authenticator_id=actor.authenticator_id,
            step_up_at=actor.step_up_at,
        )
        try:
            # The acceptance is the request's one approval: requested -> approved -> waiting (72 h, R-15.3).
            request = self._governance.approve(invitee, str(row["governance_request_id"]))
        except BaseException:
            with self._conn() as conn:
                conn.execute(
                    "delete from memberships where id = %s and status = 'pending_approval'",
                    [row["membership_id"]],
                )
                conn.execute(
                    "update co_owner_invites set state = 'pending', invitee_user_id = null, accepted_at = null,"
                    " updated_at = now() where id = %s and state = 'accepted'",
                    [row["id"]],
                )
            raise
        with self._conn() as conn:
            _notify(conn, row["org_id"], "co_owner_accepted", exclude=p.user_id)
        wait_until = request.get("wait_until")
        return {
            "state": "cooling_off",
            "organization": row["org_name"],
            "effective_at": wait_until.isoformat()
            if isinstance(wait_until, datetime)
            else wait_until,
        }

    # ------------------------------------------------------------------ remove
    def remove(self, actor: Actor, p: Principal) -> dict[str, Any]:
        with self._conn() as conn:
            org_id = self._owner(conn, p)
            self._sweep(conn, org_id)
            co = self._live_co_owner(conn, org_id)
            if co is not None:
                # System actor: `membership` active|suspended -> removed (cascade_remove); the trigger bumps the
                # principal version, so the co-owner's next request is refused (8.6 step 1).
                conn.execute(
                    "update memberships set status = 'removed', state_reason = 'removed', decided_at = now()"
                    " where id = %s",
                    [co["id"]],
                )
                invite = conn.execute(
                    "update co_owner_invites set state = 'removed', ended_at = now(), updated_at = now()"
                    " where membership_id = %s and state = 'effective' returning id",
                    [co["id"]],
                ).fetchone()
                _notify(conn, org_id, "co_owner_removed", also=co["user_id"])
                _audit(
                    conn,
                    org_id,
                    p.user_id,
                    "co_owner.removed",
                    invite["id"] if invite else co["id"],
                    membership=co["id"],
                )
                return {"state": "none", "removed": "co_owner"}
            invite = self._open_invite(conn, org_id)
            if invite is None:
                raise NotFound("Not found")
        # The initiator cancels the request first, so the effect can no longer run; then the invite closes.
        if invite["request_state"] in OPEN_REQUEST:
            self._governance.cancel(actor, str(invite["governance_request_id"]))
        with self._conn() as conn:
            conn.execute(
                "update co_owner_invites set state = 'cancelled', ended_at = now(), updated_at = now()"
                " where id = %s and state = any(%s)",
                [invite["id"], list(OPEN_INVITE)],
            )
            conn.execute(
                "delete from memberships where id = %s and status = 'pending_approval'",
                [invite["membership_id"]],
            )
            _audit(
                conn,
                org_id,
                p.user_id,
                "co_owner.invite_cancelled",
                invite["id"],
                request=invite["governance_request_id"],
            )
        return {"state": "none", "removed": "invite"}


# ---------------------------------------------------------------------------------------------------- routes
class InviteBody(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class AcceptBody(BaseModel):
    code: str = Field(min_length=8, max_length=100)


def register_co_owner_routes(  # noqa: PLR0913 - the shared objects of identity.api
    app: FastAPI,
    *,
    context: Any,
    identity: IdentityService,
    governance: GovernanceService,
    conn: ConnFactory,
    policy: Policy,
) -> CoOwnerService:
    """Attach the co-owner routes and the `co_owner_set` effect to the identity deployable."""
    from identity.api import actor_proof, caller_from  # identity.api imports this module

    register_co_owner_effect(governance)
    service = CoOwnerService(conn, identity, governance, policy)
    Ctx = Annotated[ContextClaims, Depends(context)]

    def caller(claims: Ctx) -> Principal:
        return caller_from(claims, identity.lookup)

    Who = Annotated[Principal, Depends(caller)]

    def actor_of(p: Principal, claims: ContextClaims) -> Actor:
        authenticator, step_up_at = actor_proof(claims)
        roles = frozenset({p.role}) if p.role else frozenset()
        return Actor(p.user_id, "user", roles, authenticator, step_up_at)

    @app.get("/internal/v1/org/co-owner")
    def co_owner_status(p: Who) -> dict[str, Any]:
        return service.status(p)

    @app.get("/internal/v1/org/co-owner/prompt")
    def co_owner_prompt(p: Who) -> Mapping[str, bool]:
        return {"designate_co_owner": service.prompt(p)}

    @app.post("/internal/v1/org/co-owner/invite")
    def co_owner_invite(p: Who, claims: Ctx, body: InviteBody) -> dict[str, Any]:
        return service.invite(actor_of(p, claims), p, body.email)

    @app.post("/internal/v1/org/co-owner/accept")
    def co_owner_accept(p: Who, claims: Ctx, body: AcceptBody) -> dict[str, Any]:
        return service.accept(actor_of(p, claims), p, body.code)

    @app.delete("/internal/v1/org/co-owner")
    def co_owner_remove(p: Who, claims: Ctx) -> dict[str, Any]:
        return service.remove(actor_of(p, claims), p)

    return service
