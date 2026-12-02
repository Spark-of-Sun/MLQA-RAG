"""Identity, onboarding and lifecycle (blueprint 5, 6, 7).

Path A: create an organization (the creator becomes its Super Admin).
Path B: join as admin with the 64-character Organization Code. The membership stays `pending_approval` and the
        workspace `pending` until the Super Admin approves (a leaked code is then a nuisance request, not a
        takeover); approval moves the workspace pending -> provisioning -> active.
Path C: join as tenant with the 32-character Admin Code; `pending_approval` until the admin approves. A preview
        shows what the code joins without consuming a use.
A membership's role never changes (R-1 criterion 8, enforced by the database too): a person who needs another role
is removed and onboards again. The MVP API still reports `pending_approval` as `pending` (`wire_status`).
`remove` (6.2) ends an active or suspended membership; the removed row is kept, so the person may onboard again.
A tenant request is auto-approved by the system actor when the workspace join policy allows it (R-14.5).
Approved and ended memberships are mirrored to the Auth0 Organization only when AUTH0_ORGANIZATIONS=on.
The role comes from the kind of code, never from the client. Every code failure returns one identical error;
the true reason goes to the audit log only. Transitions come from contracts/state-machines.yaml.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql

import lmqa_audit
from identity.auth0_mgmt import Auth0Error, Auth0Management
from identity.code_limits import CodeAttemptLimiter, LimiterUnavailable
from identity.lifecycle import cascade_suspend_tenants, restore_cascade_suspended
from identity.lists_api import check_reason
from identity.saga import DATA_REGIONS, DEPLOYMENT_TYPES, OrganizationSaga, SagaResult
from lmqa_db import Claims, Database, Row
from lmqa_keys import Field, FieldCipher, KeyProviderError, field_cipher_from_settings
from lmqa_models.contracts import Machine, Transition, feature_enabled
from lmqa_models.errors import (
    BadRequest,
    Conflict,
    Forbidden,
    NotFound,
    ServiceError,
    Unavailable,
)
from lmqa_models.principal import Membership, Principal, me_view, wire_status
from lmqa_models.settings import ConfigError, Settings
from lmqa_security import codes

log = logging.getLogger(__name__)
MEMBERSHIP = Machine.load("membership")
WORKSPACE = Machine.load("workspace")

PHONE = re.compile(r"[0-9+()\- ]{3,40}")
PROFILE_FIELDS = ("name", "job_title", "department", "phone")
CONTACT_FIELDS = frozenset(
    {"email", "name", "phone"}
)  # encrypted: users.<field>_ct (lmqa_keys, R-51.3)

CODE_POLICY: dict[codes.Kind, tuple[timedelta, int]] = {  # blueprint 7.6: expiry / max uses
    "org": (timedelta(days=30), 25),
    "admin": (timedelta(days=90), 100),
}

MEMBERSHIP_SQL = """
    select m.id, m.role, m.status, m.org_id, o.name as org_name, o.kind as org_kind, o.status as org_status,
           m.workspace_id, w.name as workspace_name, w.status as workspace_status,
           m.scope_hash, m.scope_version, m.principal_version,
           exists (select 1 from memberships a where a.workspace_id = m.workspace_id and a.role = 'admin'
                   and a.status = 'active' and a.owner_linked) as owner_linked_admin
    from memberships m
    join organizations o on o.id = m.org_id
    left join workspaces w on w.id = m.workspace_id
    where m.user_id = %s and m.status in ('pending_approval', 'active', 'suspended')
    order by m.created_at desc limit 1
"""


def join_policy_allows(policy: str | None, domains: list[str] | None, email: str | None) -> bool:
    """Guard `join_policy_allows` (R-14.5): `auto`, or `domain_allowlist` with the email's domain on the list
    (exact match, case-insensitive). Anything else, including `manual` and an unknown policy, waits for the admin."""
    if policy == "auto":
        return True
    if policy != "domain_allowlist" or not email or email.count("@") != 1:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower()
    return bool(domain) and domain in {d.strip().lower() for d in domains or ()}


def route_step(route: str, action: str, status: str) -> Transition | None:
    """The route view's transition for a public {action} on a row in `status`. `remove` covers both an active and a
    suspended row (6.2): a suspended row takes `remove_suspended`. A `*_suspended` name is never a public action, so
    it cannot dodge the step-up rule keyed on the public name."""
    if action.endswith("_suspended"):
        return None
    machine = Machine.load(route)
    step = machine.action(action)
    if step is not None and step.from_status != status:
        alt = machine.action(f"{action}_suspended")
        if alt is not None and alt.from_status == status:
            step = alt
    return step


# memberships.state_reason per route action (6.2); `suspend` depends on who suspends.
STATE_REASON = {
    "approve": "approved",
    "reject": "rejected",
    "reactivate": "reactivated",
    "remove": "removed",
    "remove_suspended": "removed",
}
SUSPEND_REASON = {
    "admin_membership": "suspended_by_super_admin",
    "tenant_membership": "suspended_by_admin",
}


def _move_workspace(
    conn: psycopg.Connection[Row], workspace_id: object, current: str, to: str
) -> None:
    """Move an admin's workspace along the `workspace` machine (6.3) as the Super Admin. The MVP has nothing to
    provision, so approval runs pending -> provisioning -> active in one transaction; the database refuses
    pending -> active."""
    steps = ["provisioning", "active"] if (current, to) == ("pending", "active") else [to]
    for step in steps:
        if step == current:
            continue
        WORKSPACE.check("super_admin", current, step, {"org_active": True, "provisioned": True})
        conn.execute(
            "update workspaces set status = %s, state_changed_at = now() where id = %s",
            [step, workspace_id],
        )
        current = step


CASCADE_ACTOR = "identity:cascade"


@contextmanager
def _system_step(conn: psycopg.Connection[Row], user_id: str) -> Iterator[None]:
    """Run part of a Super Admin's transaction as the `system` actor (R-17.1, R-17.2). The Super Admin context
    cannot reach tenant memberships (16_super_admin.sql, R-3.3) and the `membership.cascade_*` pairs list only
    `system`, so the cascade swaps the transaction-local context to `app.actor` with no `app.user_id`, then
    restores the caller. It stays one transaction: the cascade commits or rolls back with the admin's change.
    On an exception the transaction aborts, so nothing runs in the system context afterwards."""
    conn.execute(
        "select set_config('app.user_id', '', true), set_config('app.actor', %s, true)",
        [CASCADE_ACTOR],
    )
    yield
    conn.execute(
        "select set_config('app.user_id', %s, true), set_config('app.actor', '', true)",
        [user_id],
    )


def _actor(p: Principal, target: Row) -> str:
    """The caller's relation to a membership row, in the actor names of contracts/state-machines.yaml."""
    m = p.membership
    if str(target["user_id"]) == p.user_id:
        return "member"
    if m is not None and m.status == "active":
        if (
            target["role"] == "admin"
            and m.role == "super_admin"
            and m.org_id == str(target["org_id"])
        ):
            return "approver"
        if (
            target["role"] == "tenant"
            and m.role == "admin"
            and m.workspace_id == str(target["workspace_id"])
        ):
            return "approver"
    return "other"


class CodeInvalid(ServiceError):
    status = 400

    def __init__(self) -> None:
        super().__init__("Code invalid or expired.")


def _membership(row: Row | None) -> Membership | None:
    if row is None:
        return None
    return Membership(
        id=str(row["id"]),
        role=row["role"],
        status=row["status"],
        org_id=str(row["org_id"]),
        org_name=row["org_name"],
        org_kind=row["org_kind"],
        org_status=row["org_status"],
        workspace_id=str(row["workspace_id"]) if row["workspace_id"] else None,
        workspace_name=row["workspace_name"],
        workspace_status=row["workspace_status"],
        owner_linked_admin=bool(row.get("owner_linked_admin")),
        scope_hash=str(row.get("scope_hash") or ""),
        scope_version=int(row.get("scope_version") or 0),
        principal_version=int(row.get("principal_version") or 0),
    )


def _clean_name(value: str, what: str) -> str:
    name = " ".join(value.split())
    if not 2 <= len(name) <= 120:
        raise BadRequest(f"{what} must be between 2 and 120 characters.")
    return name


def jsonable(row: Row) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        elif isinstance(value, UUID):
            out[key] = str(value)
        else:
            out[key] = value
    return out


def _code_meta(row: Row) -> dict[str, Any]:
    return {
        "created_at": row["created_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
        "max_uses": row["max_uses"],
        "uses": row["uses"],
    }


class IdentityService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        keys: FieldCipher | None = None,
        auth0: Auth0Management | None = None,
        limiter: CodeAttemptLimiter | None = None,
    ) -> None:
        self._s = settings
        self._db = db
        self.keys = keys or field_cipher_from_settings()
        self._auth0 = (
            auth0  # None unless AUTH0_ORGANIZATIONS=on (identity.auth0_mgmt.management_from_env)
        )
        self._saga: OrganizationSaga | None = None
        # Code-attempt limits and the per-lookup-ID breaker in Valkey (R-16.7, Q-33); lazy, fails closed.
        self._limiter = limiter or CodeAttemptLimiter()

    # ------------------------------------------------------------------ keys
    def ensure_keys(self, org_id: str, workspace_id: str | None = None) -> None:
        """Provision the organization CMK, the workspace content key and this month's audit keys (R-51.2), in
        their own committed transaction. Idempotent; also the field cipher's provisioner for a workspace that has
        no key yet (the identity role holds the key-table grants)."""
        ring = self.keys.ring
        month = datetime.now(UTC).date()
        with self._db.as_service("identity", Claims(actor="identity:keys")) as conn:
            ring.ensure_org_key(conn, org_id)
            ring.ensure_audit_key(conn, org_id, None, month)
            if workspace_id:
                ring.ensure_workspace_key(conn, org_id, workspace_id)
                ring.ensure_audit_key(conn, org_id, workspace_id, month)

    def _provision_after(self, org_id: Any, workspace_id: Any = None) -> None:
        """Best effort after a commit: a key provider outage must not undo onboarding; the field cipher provisions
        the keys on first use instead."""
        try:
            self.ensure_keys(str(org_id), str(workspace_id) if workspace_id else None)
        except KeyProviderError:
            log.warning(
                "key provisioning for organization %s deferred: key provider unavailable", org_id
            )

    def open_people(
        self, conn: Any, rows: list[Row], *, user_key: str = "user_id"
    ) -> list[dict[str, Any]]:
        """Rows with email_ct/name_ct/phone_ct replaced by the decrypted email, name and phone."""
        out = []
        for r in rows:
            item = self.keys.open_contact_row(conn, dict(r), user_key=user_key)
            out.append({k: v for k, v in item.items() if not k.endswith("_ct")})
        return out

    def _contact(self, conn: Any, user_id: Any, field: str, value: str | None) -> bytes | None:
        return self.keys.seal(conn, Field.contact(f"user.{field}", user_id), value)

    # ------------------------------------------------------------------ principal
    def known_email(self, sub: str) -> bool:
        with self._db.as_service("identity", Claims(actor="identity:login")) as conn:
            row = conn.execute("select email_ct from users where auth0_sub = %s", [sub]).fetchone()
        return bool(row and row["email_ct"])

    def resolve(self, sub: str, email: str | None, name: str | None) -> Principal:
        """The user row for an Auth0 subject, created on first sight. Contact fields are sealed under the user's ID
        (associated data), so the ID is chosen here, before the row exists."""
        with self._db.as_service("identity", Claims(actor="identity:login")) as conn:
            conn.execute(
                "insert into users (id, auth0_sub, last_seen_at) values (%s, %s, now())"
                " on conflict (auth0_sub) do nothing",
                [uuid.uuid4(), sub],
            )
            user = conn.execute(
                "select id, email_ct, name_ct, profile_updated_at, last_seen_at < now() - interval '1 minute' as stale"
                " from users where auth0_sub = %s for update",
                [sub],
            ).fetchone()
            assert user is not None
            uid = user["id"]
            current = self.keys.open_contact_row(conn, dict(user))
            new_email = email or current["email"]
            # A name the person set on their Profile page wins over the Auth0 name.
            new_name = current["name"] if user["profile_updated_at"] else (name or current["name"])
            if (new_email, new_name) != (current["email"], current["name"]) or user["stale"]:
                conn.execute(
                    "update users set email_ct = %s, email_blind_index = %s, name_ct = %s, last_seen_at = now()"
                    " where id = %s",
                    [
                        self._contact(conn, uid, "email", new_email)
                        if new_email != current["email"]
                        else user["email_ct"],
                        self.keys.blind_index(conn, new_email),
                        self._contact(conn, uid, "name", new_name)
                        if new_name != current["name"]
                        else user["name_ct"],
                        uid,
                    ],
                )
            membership = _membership(conn.execute(MEMBERSHIP_SQL, [uid]).fetchone())
        return Principal(str(uid), sub, new_email, new_name, membership)

    def lookup(self, sub: str) -> Principal | None:
        """The principal for an Auth0 subject as the database holds it, read-only (no row is created or updated):
        the identity deployable rebuilds its caller with this from the verified context token (task 7.6)."""
        with self._db.as_service("identity", Claims(actor="identity:login")) as conn:
            user = conn.execute(
                "select id, email_ct, name_ct from users where auth0_sub = %s", [sub]
            ).fetchone()
            if user is None:
                return None
            current = self.keys.open_contact_row(conn, dict(user))
            membership = _membership(conn.execute(MEMBERSHIP_SQL, [user["id"]]).fetchone())
        return Principal(str(user["id"]), sub, current["email"], current["name"], membership)

    @staticmethod
    def me(p: Principal) -> dict[str, Any]:
        # lmqa_models.principal: the gateway edge builds the same view without importing identity.
        return me_view(p)

    # ------------------------------------------------------------------ profile
    def profile(self, p: Principal) -> dict[str, Any]:
        m = p.membership
        assert m is not None
        with self._db.as_service("identity", Claims(actor="identity:login")) as conn:
            row = conn.execute(
                "select u.id, u.email_ct, u.name_ct, u.job_title, u.department, u.phone_ct, u.profile_updated_at,"
                " u.created_at, m.created_at as joined_at, m.decided_at as approved_at"
                " from users u join memberships m on m.user_id = u.id where u.id = %s and m.id = %s",
                [p.user_id, m.id],
            ).fetchone()
            assert row is not None
            person = self.open_people(conn, [row], user_key="id")[0]
        person.pop("id")
        return {
            **jsonable(person),
            "role": m.role,
            "organization": m.org_name,
            "workspace": m.workspace_name,
        }

    def update_profile(self, p: Principal, changes: dict[str, str | None]) -> dict[str, Any]:
        m = p.membership
        assert m is not None
        clean: dict[str, str | None] = {}
        for field, value in changes.items():
            if field not in PROFILE_FIELDS:  # column names are interpolated below: allow-list only
                raise BadRequest(f"Unknown profile field {field!r}.")
            text = " ".join(value.split()) if value else ""
            if field == "name":
                if not 2 <= len(text) <= 120:
                    raise BadRequest("Name must be between 2 and 120 characters.")
            elif field == "phone":
                if text and not PHONE.fullmatch(text):
                    raise BadRequest(
                        "Phone may contain digits, spaces and + ( ) - only (up to 40 characters)."
                    )
            elif len(text) > 120:
                raise BadRequest(
                    f"{field.replace('_', ' ').capitalize()} is limited to 120 characters."
                )
            clean[field] = text or None
        if not clean:
            return self.profile(p)
        with self._db.as_service("identity", p) as conn:
            row = conn.execute(
                "select id, name_ct, job_title, department, phone_ct from users where id = %s for update",
                [p.user_id],
            ).fetchone()
            assert row is not None
            before = self.open_people(conn, [row], user_key="id")[0]
            changed = sorted(f for f, v in clean.items() if before[f] != v)
            if changed:
                # Column names come from PROFILE_FIELDS only; contact fields are stored sealed (<field>_ct).
                columns = [f"{f}_ct" if f in CONTACT_FIELDS else f for f in changed]
                values = [
                    self._contact(conn, p.user_id, f, clean[f]) if f in CONTACT_FIELDS else clean[f]
                    for f in changed
                ]
                assignments = sql.SQL(", ").join(
                    sql.SQL("{} = %s").format(sql.Identifier(c)) for c in columns
                )
                conn.execute(
                    sql.SQL("update users set {}, profile_updated_at = now() where id = %s").format(
                        assignments
                    ),
                    [*values, p.user_id],
                )
                lmqa_audit.append(
                    conn,
                    org_id=m.org_id,
                    workspace_id=m.workspace_id,
                    actor_id=p.user_id,
                    action="profile.updated",
                    target_type="user",
                    target_id=p.user_id,
                    payload={"fields": changed},
                )
        return self.profile(p)

    @staticmethod
    def _require_no_membership(p: Principal) -> None:
        if p.membership is not None:
            raise Conflict("You already have a membership. One membership per person is supported.")

    # ------------------------------------------------------------------ path A
    def _saga_conn(self) -> AbstractContextManager[Any]:
        return self._db.as_service("identity", Claims(actor="identity:saga"))

    @property
    def saga(self) -> OrganizationSaga:
        if self._saga is None:
            self._saga = OrganizationSaga(self._saga_conn, self.keys.ring.provider, self._auth0)
        return self._saga

    def create_organization(
        self,
        p: Principal,
        name: str,
        deployment_type: str,
        data_region: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """R-12: record the organization `pending` and run the provisioning saga. The organization becomes `active`
        (and the creator its Super Admin) only when every step succeeded; a failed step is retried by the identity
        worker with backoff, and a permanent failure compensates (Q-31). A replay with the same idempotency key
        returns the original result and creates nothing."""
        key = (idempotency_key or "").strip()
        if not 8 <= len(key) <= 128:
            raise BadRequest("An idempotency key of 8 to 128 characters is required.")
        with self._saga_conn() as conn:
            sagas = conn.execute(
                "select id, idempotency_key from provisioning_sagas where kind = 'organization' and user_id = %s"
                " and (idempotency_key = %s or state in ('running', 'compensating'))",
                [p.user_id, key],
            ).fetchall()
        if replay := next((s for s in sagas if s["idempotency_key"] == key), None):
            return self._org_result(self.saga.resume(str(replay["id"])))
        if sagas:
            raise Conflict("Your organization is still being set up. Try again in a minute.")
        self._require_no_membership(p)
        if deployment_type not in DEPLOYMENT_TYPES:
            raise BadRequest("Deployment type must be legal, medical or both.")
        if data_region not in DATA_REGIONS:
            raise BadRequest(f"Data region must be one of {', '.join(DATA_REGIONS)}.")
        result = self.saga.start(
            user_id=p.user_id,
            user_sub=p.sub,
            name=_clean_name(name, "Organization name"),
            deployment_type=deployment_type,
            data_region=data_region,
            idempotency_key=key,
        )
        return self._org_result(result)

    @staticmethod
    def _org_result(result: SagaResult) -> dict[str, Any]:
        if result.state in {"compensated", "failed"}:
            raise Unavailable(
                "Your organization could not be set up and nothing was kept. Try again later."
            )
        return {
            "organization_id": result.org_id,
            "saga_id": result.saga_id,
            "status": "active" if result.state == "completed" else "pending",
            "provisioning": result.state,
        }

    # ------------------------------------------------------------------ codes
    def _peppers(self) -> codes.Peppers:
        ring = dict(self._s.code_peppers)
        if self._s.code_pepper and self._s.code_pepper_id not in ring:
            ring[self._s.code_pepper_id] = self._s.code_pepper
        if not ring.get(self._s.code_pepper_id):
            raise ConfigError(
                f"CODE_PEPPER_{self._s.code_pepper_id.upper()} is not set. Run: make setup"
            )
        return codes.Peppers(self._s.code_pepper_id, tuple(sorted(ring.items())))

    def generate_code(self, p: Principal, kind: codes.Kind) -> dict[str, Any]:
        """Rotate (R-16.5): the scope's live code moves to `rotated` (a disabled one stays disabled) and gets
        `revoked_at`, so its next redemption fails; a new code is created and its plaintext returned once. Pending
        requests made with the old code are left pending for the approver to re-review."""
        m = p.membership
        assert m is not None
        ttl, max_uses = CODE_POLICY[kind]
        workspace_id = m.workspace_id if kind == "admin" else None
        peppers = self._peppers()
        with self._db.as_service("identity", p) as conn:
            old = conn.execute(
                "update join_codes set revoked_at = now(),"
                " state = case when state = 'active' then 'rotated' else state end"
                " where org_id = %s and kind = %s and workspace_id is not distinct from %s"
                " and revoked_at is null returning lookup_id",
                [m.org_id, kind, workspace_id],
            ).fetchall()
            for _ in range(3):  # a lookup-ID collision (32^8 space) is retried with a fresh code
                new = codes.generate(kind)
                pepper_id, mac = peppers.hash_new(kind, new.code)
                try:
                    with conn.transaction():
                        row = conn.execute(
                            "insert into join_codes (kind, lookup_id, code_hmac, pepper_id, org_id, workspace_id,"
                            " created_by, expires_at, max_uses) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                            " returning created_at, expires_at, max_uses, uses",
                            [
                                kind,
                                new.lookup_id,
                                mac,
                                pepper_id,
                                m.org_id,
                                workspace_id,
                                p.user_id,
                                datetime.now(UTC) + ttl,
                                max_uses,
                            ],
                        ).fetchone()
                    break
                except psycopg.errors.UniqueViolation:
                    continue
            else:  # pragma: no cover - three collisions in a 2^40 space
                raise Unavailable("Could not create a code. Try again.")
            assert row is not None
            lmqa_audit.append(
                conn,
                org_id=m.org_id,
                workspace_id=workspace_id,
                actor_id=p.user_id,
                action=f"code.{kind}.rotated",
                target_type="join_code",
                target_id=new.lookup_id,
                payload={"previous_lookup_ids": [r["lookup_id"] for r in old]},
            )
        return {"code": new.display, "lookup_id": new.lookup_id, **_code_meta(row)}

    def code_info(self, p: Principal, kind: codes.Kind) -> dict[str, Any] | None:
        m = p.membership
        assert m is not None
        workspace_id = m.workspace_id if kind == "admin" else None
        with self._db.as_service("identity", p) as conn:
            row = conn.execute(
                "select lookup_id, created_at, expires_at, max_uses, uses from join_codes where org_id = %s"
                " and kind = %s and workspace_id is not distinct from %s and revoked_at is null"
                " order by created_at desc limit 1",
                [m.org_id, kind, workspace_id],
            ).fetchone()
        return None if row is None else {"lookup_id": row["lookup_id"], **_code_meta(row)}

    def _ip_hash(self, ip: str) -> bytes:
        """Keyed, so the attempt log cannot be reversed by enumerating addresses."""
        key = codes.pepper_bytes(self._peppers().get(self._s.code_pepper_id) or "")
        return hmac.new(key, f"ip:{ip}".encode(), hashlib.sha256).digest()

    def _log_attempt(
        self,
        conn: psycopg.Connection[Row],
        p: Principal,
        ip: str,
        lookup_id: str | None,
        reason: str,
    ) -> None:
        conn.execute(
            "insert into join_attempts (lookup_id, user_id, ip_hash, outcome, true_reason)"
            " values (%s, %s, %s, %s, %s)",
            [
                lookup_id,
                p.user_id,
                self._ip_hash(ip),
                "ok" if reason == "ok" else "rejected",
                reason,
            ],
        )

    def _reject(
        self, p: Principal, ip: str, lookup_id: str | None, reason: str, row: Row | None
    ) -> None:
        """Record a refused attempt with its true reason (R-16.8). Own transaction, so the record survives the
        caller's rollback. The caller sees only `CodeInvalid`."""
        with self._db.as_service("identity", Claims(actor="identity")) as conn:
            self._log_attempt(conn, p, ip, lookup_id, reason)
            if row is not None:
                lmqa_audit.append(
                    conn,
                    org_id=row["org_id"],
                    workspace_id=row["workspace_id"],
                    actor_id=p.user_id,
                    action="code.rejected",
                    target_type="join_code",
                    target_id=row["lookup_id"],
                    payload={"reason": reason},
                )

    @staticmethod
    def _rejection(  # noqa: PLR0911 - one return per true reason
        row: Row | None, kind: codes.Kind, code: str | None, valid: bool
    ) -> str | None:
        """The true reason a code is refused, or None when it may be used."""
        if code is None:
            return "format"
        if row is None:
            return "unknown_lookup_id"
        if not valid:
            return "mismatch"
        if row["state"] != "active":
            return str(row["state"])  # rotated, expired, exhausted, disabled, revoked
        if row["revoked_at"] is not None:
            return "revoked"
        if row["expires_at"] <= datetime.now(UTC):
            return "expired"
        if row["uses"] >= row["max_uses"]:
            return "exhausted"
        if (
            row["org_status"] != "active"
            or (kind == "admin" and row["workspace_status"] != "active")
            or (kind == "successor" and row["workspace_status"] != "frozen")  # R-18.1
        ):
            return "scope_inactive"
        return None

    def _redeem(  # noqa: PLR0913 - the redemption inputs
        self,
        conn: psycopg.Connection[Row],
        p: Principal,
        ip: str,
        raw: str,
        kind: codes.Kind,
        *,
        consume: bool,
    ) -> Row:
        """Look the code up by its public ID and compare the HMAC in constant time (R-16.6). Every failure raises
        the one `CodeInvalid` error; the true reason goes to `join_attempts` and the audit log only (R-16.8). No use
        is counted here: `_count_use` runs after the membership row exists (R-16.12).

        Limits first (R-16.7): a refusal by the user or IP limit, an open lookup-ID breaker, or an unreachable Valkey
        (fail closed) raises the same `CodeInvalid` before any lookup, with the true reason recorded."""
        lookup_id = codes.lookup_of(raw)
        ip_key = self._ip_hash(ip).hex()
        refused: str | None
        try:
            refused = self._limiter.refusal(p.user_id, ip_key, lookup_id)
        except LimiterUnavailable:
            log.warning("join-code attempt refused: code-attempt limiter unavailable (fail closed)")
            refused = "unavailable"
        if refused is not None:
            self._reject(p, ip, lookup_id, f"limit_{refused}", None)
            raise CodeInvalid
        code = codes.parse(raw, kind)
        row = None
        if code is not None:
            row = conn.execute(
                "select c.*, w.status as workspace_status, w.name as workspace_name, o.name as org_name,"  # noqa: S608 - fixed SQL; values bound
                " w.join_policy, w.allowed_domains,"
                " o.status as org_status from join_codes c join organizations o on o.id = c.org_id"
                " left join workspaces w on w.id = c.workspace_id"
                " where c.lookup_id = %s and c.kind = %s" + (" for update of c" if consume else ""),
                [code[: codes.LOOKUP_LEN], kind],
            ).fetchone()
        # Constant-time comparison under the row's pepper version; same work when no row exists (7.6).
        valid = code is not None and self._peppers().verify(
            kind,
            code,
            row["pepper_id"] if row else None,
            bytes(row["code_hmac"]) if row else None,
        )
        reason = self._rejection(row, kind, code, valid)
        if reason is not None or row is None:
            self._limiter.record_failure(p.user_id, ip_key, lookup_id)
            self._reject(p, ip, lookup_id, reason or "unknown_lookup_id", row)
            raise CodeInvalid
        if consume:  # same transaction: kept only if the membership is created
            self._log_attempt(conn, p, ip, row["lookup_id"], "ok")
        return row

    @staticmethod
    def _count_use(conn: psycopg.Connection[Row], row: Row) -> None:
        """Count one use for the membership just created in this transaction (R-16.12). The row lock taken by
        `_redeem` serializes concurrent joins; the last use moves the code to `exhausted`."""
        conn.execute(
            "update join_codes set uses = uses + 1,"
            " state = case when uses + 1 >= max_uses then 'exhausted' else state end"
            " where id = %s and uses < max_uses",
            [row["id"]],
        )

    # ------------------------------------------------------------------ path B
    def join_admin(
        self, p: Principal, ip: str, raw_code: str, workspace_name: str
    ) -> dict[str, Any]:
        """An Organization Code, or an email-bound invite (task 23.1): kind `admin_invite` joins like an
        Organization Code; kind `successor` (R-18.2) asks to take over its frozen workspace, so no workspace is
        created and the name is ignored. An invite is accepted only when the caller's email matches its binding;
        every refusal is the one `CodeInvalid`, with the true reason in the audit log only (R-16.8)."""
        self._require_no_membership(p)
        with self._db.as_service("identity", p) as conn:
            kind = self._join_kind(conn, raw_code)
            name = "" if kind == "successor" else _clean_name(workspace_name, "Workspace name")
            row = self._redeem(conn, p, ip, raw_code, kind, consume=True)
            self._check_invite(conn, p, ip, row, kind)
            if kind == "successor":
                ws = {"id": row["workspace_id"]}
            else:
                # New workspaces copy the organization's delivery defaults (PATCH /v1/org/settings).
                ws = conn.execute(
                    "insert into workspaces (org_id, name, status, delivery_mode, on_fail)"
                    " select o.id, %s, 'pending', o.default_delivery_mode, o.default_on_fail"
                    " from organizations o where o.id = %s returning id",
                    [name, row["org_id"]],
                ).fetchone()
            assert ws is not None
            try:
                conn.execute(
                    "insert into memberships (user_id, org_id, workspace_id, role, status)"
                    " values (%s, %s, %s, 'admin', 'pending_approval')",
                    [p.user_id, row["org_id"], ws["id"]],
                )
            except psycopg.errors.UniqueViolation as exc:
                if exc.diag.constraint_name == "memberships_one_admin_per_workspace":
                    raise Conflict("This workspace still has an admin.") from exc
                raise Conflict("You already have a membership.") from exc
            self._count_use(conn, row)
            lmqa_audit.append(
                conn,
                org_id=row["org_id"],
                workspace_id=row["workspace_id"] if kind == "successor" else None,
                actor_id=p.user_id,
                action="admin.successor_join_requested"
                if kind == "successor"
                else "admin.join_requested",
                target_type="workspace",
                target_id=ws["id"],
                payload={"lookup_id": row["lookup_id"], "kind": kind},
            )
        self._provision_after(row["org_id"], ws["id"])
        return {"status": "pending", "organization": row["org_name"]}

    @staticmethod
    def _join_kind(conn: psycopg.Connection[Row], raw: str) -> codes.Kind:
        """The kind `join-admin` checks the code as, from its public lookup ID: an invite kind when an invite has
        that ID, else `org`, so an unknown ID fails exactly like a wrong Organization Code."""
        lookup_id = codes.lookup_of(raw)
        if lookup_id is None:
            return "org"
        found = conn.execute(
            "select kind from join_codes where lookup_id = %s and kind in ('admin_invite', 'successor')",
            [lookup_id],
        ).fetchone()
        return found["kind"] if found else "org"

    def _check_invite(
        self, conn: psycopg.Connection[Row], p: Principal, ip: str, row: Row, kind: codes.Kind
    ) -> None:
        """Invites are bound to the invitee's email (keyed blind index, constant-time compare); an Organization Code
        is refused while the organization accepts invites only. Same `CodeInvalid` either way (R-16.8)."""
        reason = None
        if kind == "org":
            org = conn.execute(
                "select approval_mode from organizations where id = %s", [row["org_id"]]
            ).fetchone()
            if org is not None and org["approval_mode"] == "invite_only":
                reason = "invite_only"
        else:
            me = conn.execute(
                "select email_blind_index from users where id = %s", [p.user_id]
            ).fetchone()
            mine = bytes(me["email_blind_index"]) if me and me["email_blind_index"] else b""
            bound = bytes(row["bound_email_blind_index"] or b"")
            if not bound or not hmac.compare_digest(mine, bound):
                reason = "email_mismatch"
        if reason is not None:
            self._limiter.record_failure(p.user_id, self._ip_hash(ip).hex(), row["lookup_id"])
            self._reject(p, ip, row["lookup_id"], reason, row)
            raise CodeInvalid

    # ------------------------------------------------------------------ path C
    def preview_tenant(self, p: Principal, ip: str, raw_code: str) -> dict[str, Any]:
        with self._db.as_service("identity", p) as conn:
            row = self._redeem(conn, p, ip, raw_code, "admin", consume=False)
            found = conn.execute(
                "select u.id as user_id, u.name_ct, u.email_ct from memberships m join users u on u.id = m.user_id"
                " where m.workspace_id = %s and m.role = 'admin' and m.status = 'active'",
                [row["workspace_id"]],
            ).fetchone()
            admin = self.open_people(conn, [found])[0] if found else None
        return {
            "organization": row["org_name"],
            "workspace": row["workspace_name"],
            "admin": (admin["name"] or admin["email"]) if admin else None,
        }

    def join_tenant(self, p: Principal, ip: str, raw_code: str) -> dict[str, Any]:
        self._require_no_membership(p)
        with self._db.as_service("identity", p) as conn:
            row = self._redeem(conn, p, ip, raw_code, "admin", consume=True)
            try:
                conn.execute(
                    "insert into memberships (user_id, org_id, workspace_id, role, status)"
                    " values (%s, %s, %s, 'tenant', 'pending_approval')",
                    [p.user_id, row["org_id"], row["workspace_id"]],
                )
            except psycopg.errors.UniqueViolation as exc:
                raise Conflict("You already have a membership.") from exc
            self._count_use(conn, row)
            lmqa_audit.append(
                conn,
                org_id=row["org_id"],
                workspace_id=row["workspace_id"],
                actor_id=p.user_id,
                action="tenant.join_requested",
                target_type="user",
                target_id=p.user_id,
                payload={"lookup_id": row["lookup_id"]},
            )
        if self._auto_approve(p, row):
            self._auth0_sync(p.user_id, row["org_id"], "tenant", "active")
            return {"status": "active", "workspace": row["workspace_name"]}
        return {"status": "pending", "workspace": row["workspace_name"]}

    def _auto_approve(self, p: Principal, row: Row) -> bool:
        """R-14.5: the workspace join policy. `manual` (the default for every new workspace, R-14.6) waits for the
        admin; `auto` and a matching `domain_allowlist` approve on submission. The request is created
        `pending_approval` first (6.2) and moved by the system actor (`membership.auto_approve`) in its own
        transaction: the member may never change their own row."""
        if not join_policy_allows(row.get("join_policy"), row.get("allowed_domains"), p.email):
            return False
        MEMBERSHIP.check("system", "pending_approval", "active", {"join_policy_allows": True})
        with self._db.as_service("identity", Claims(actor="identity:join_policy")) as conn:
            moved = conn.execute(
                "update memberships set status = 'active', state_reason = 'approved', decided_at = now()"
                " where user_id = %s and workspace_id = %s and role = 'tenant' and status = 'pending_approval'"
                " returning id",
                [p.user_id, row["workspace_id"]],
            ).fetchone()
            if moved is None:
                return False
            lmqa_audit.append(
                conn,
                org_id=row["org_id"],
                workspace_id=row["workspace_id"],
                action="tenant.auto_approved",
                target_type="membership",
                target_id=moved["id"],
                payload={"join_policy": row["join_policy"]},
            )
        return True

    def withdraw(self, p: Principal) -> None:
        m = p.membership
        if m is None or m.status != "pending_approval":
            raise NotFound("No pending request.")
        with self._db.as_service("identity", p) as conn:
            # Nobody changes their own membership (6.2, R-10.5), so a withdrawal is no state change: the request
            # that was never approved is deleted, with an admin's pending workspace (6.3 "removed on reject"). The
            # database allows the member this delete only while the row is pending_approval.
            conn.execute(
                "delete from memberships where id = %s and status = 'pending_approval'", [m.id]
            )
            if m.role == "admin":
                conn.execute(
                    "delete from workspaces where id = %s and status = 'pending'", [m.workspace_id]
                )
            lmqa_audit.append(
                conn,
                org_id=m.org_id,
                workspace_id=m.workspace_id if m.role == "tenant" else None,
                actor_id=p.user_id,
                action=f"{m.role}.request_withdrawn",
                target_type="membership",
                target_id=m.id,
            )

    # ------------------------------------------------------------------ Super Admin: Manage Admins
    def list_admins(self, p: Principal) -> list[dict[str, Any]]:
        """The Super Admin reads usage only from `workspace_usage` (R-3 criterion 3): tenant rows and content tables
        are outside its policy set. Document and question counts are the frozen `usage_counts` feature."""
        m = p.membership
        assert m is not None
        usage = (
            ", coalesce(wu.documents, 0) as documents, coalesce(wu.queries, 0) as queries"
            if feature_enabled("usage_counts")
            else ""
        )
        with self._db.as_service("identity", p) as conn:
            rows = conn.execute(
                f"""
                select m.id, m.user_id, m.status, m.created_at, m.decided_at, u.email_ct, u.name_ct,
                       u.last_seen_at, w.id as workspace_id, w.name as workspace_name, w.status as workspace_status,
                       coalesce(wu.tenants, 0) as tenants{usage}
                from memberships m join users u on u.id = m.user_id join workspaces w on w.id = m.workspace_id
                left join workspace_usage wu on wu.org_id = w.org_id and wu.workspace_id = w.id
                where m.org_id = %s and m.role = 'admin' and m.status in ('pending_approval', 'active', 'suspended')
                order by (m.status = 'pending_approval') desc, m.created_at
                """,  # noqa: S608 - `usage` is one of two constant strings; values bound
                [m.org_id],
            ).fetchall()
            people = self.open_people(conn, rows)
        return [{**jsonable(r), "status": wire_status(r["status"])} for r in people]

    def _decide(  # noqa: PLR0913, PLR0917 - one linear flow shared by both {action} routes
        self,
        conn: psycopg.Connection[Row],
        p: Principal,
        target: Row | None,
        route: str,
        action: str,
        what: str,
    ) -> tuple[Row, Transition]:
        """Check one {action} request against the route view and the `membership` machine (R-10.5, R-10.4)."""
        if route_step(route, action, "") is None:
            raise NotFound("Unknown action.")
        if target is None:
            raise NotFound(f"{what} not found.")
        t = route_step(route, action, target["status"])
        assert t is not None
        if target["status"] != t.from_status:
            raise Conflict(f"Cannot {action} a {what.lower()} whose status is {target['status']}.")
        assert p.membership is not None
        MEMBERSHIP.check(
            _actor(p, target), t.from_status, t.to_status, {"approver_active": p.membership.active}
        )
        reason = SUSPEND_REASON[route] if t.action == "suspend" else STATE_REASON[t.action]
        conn.execute(
            "update memberships set status = %s, state_reason = %s, decided_at = now(), approver_id = %s"
            " where id = %s",
            [t.to_status, reason, p.user_id, target["id"]],
        )
        return target, t

    def _check_owner_linked(self, conn: psycopg.Connection[Row], p: Principal, target: Row) -> None:
        """R-9.3 and R-9.4 for approving an admin declared owner-linked: while the organization has a co-owner only
        the co-owner may approve, and the identity must not share a verified email with the owner (the Super Admin
        who is not the co-owner). Authenticators are not compared: no authenticator registry exists yet."""
        org = conn.execute(
            "select exists (select 1 from memberships where org_id = %(org)s and role = 'super_admin'"
            "   and co_owner and status = 'active') as has_co_owner,"
            " exists (select 1 from memberships where org_id = %(org)s and user_id = %(me)s"
            "   and role = 'super_admin' and co_owner and status = 'active') as caller_co_owner,"
            " exists (select 1 from memberships o join users ou on ou.id = o.user_id"
            "   join users t on t.id = %(target)s"
            "   where o.org_id = %(org)s and o.role = 'super_admin' and not o.co_owner and o.status = 'active'"
            "   and ou.email_blind_index is not null and ou.email_blind_index = t.email_blind_index)"
            " as shares_email",
            {"org": target["org_id"], "me": p.user_id, "target": target["user_id"]},
        ).fetchone()
        assert org is not None
        if org["has_co_owner"] and not org["caller_co_owner"]:
            raise Forbidden("Only the co-owner can approve an owner-linked admin.")
        if org["shares_email"]:
            raise Conflict(
                "An owner-linked admin must use a different verified email from the Super Admin."
            )

    def _auth0_sync(self, user_id: Any, org_id: Any, role: str, status: str) -> None:
        """R-11.7, R-13.3, 8.6 step 3: after the database change commits, mirror it in the Auth0 Organization. Only
        when AUTH0_ORGANIZATIONS=on (`self._auth0` is set). Best effort: the database already grants or denies
        access, so an Auth0 failure is logged and picked up by role reconciliation (G2.11)."""
        if self._auth0 is None:
            return
        try:
            with self._db.as_service("identity", Claims(actor="identity:auth0")) as conn:
                row = conn.execute(
                    "select u.auth0_sub, o.auth0_org_id from users u, organizations o"
                    " where u.id = %s and o.id = %s",
                    [user_id, org_id],
                ).fetchone()
            if row is None or not row["auth0_org_id"]:
                return
            sub, auth0_org = str(row["auth0_sub"]), str(row["auth0_org_id"])
            if status == "active":
                self._auth0.add_member(auth0_org, sub)
                self._auth0.assign_role(auth0_org, sub, role)
                if role in {"admin", "super_admin"}:
                    self._auth0.set_app_metadata(sub, {"privileged": True})
            else:
                if status in {"suspended", "removed"}:
                    self._auth0.remove_member(auth0_org, sub)
                self._auth0.revoke_user_sessions(sub)
        except Auth0Error as exc:
            log.warning("Auth0 sync for membership change deferred: %s", type(exc).__name__)

    def _admin_cascade(
        self, conn: psycopg.Connection[Row], p: Principal, target: Row, step: Transition
    ) -> list[str]:
        """R-17 effects of an admin decision on the workspace's tenants, in the same transaction:
        - suspend or remove (workspace -> frozen): disable the Admin Code and suspend active tenants with reason
          `workspace_frozen` (R-17.1). Removal also starts the 30-day decision window (R-17.3): `frozen_at` is
          that window's start, read by `destruction.Lifecycle.tick` to seal (R-17.4). A suspension does not start
          it, so a suspended admin's workspace is never sealed on the clock.
        - reactivate (workspace frozen -> active): restore only the `workspace_frozen` tenants; the Admin Code stays
          disabled until the admin rotates it (R-17.2).
        Returns the user IDs whose membership changed, for the Auth0 mirror after commit."""
        ws = target["workspace_id"]
        if step.action in {"remove", "remove_suspended"}:
            conn.execute(
                "update workspaces set frozen_at = coalesce(frozen_at, now()) where id = %s", [ws]
            )
        if step.action == "reactivate":
            conn.execute("update workspaces set frozen_at = null where id = %s", [ws])
        if step.action not in {"suspend", "remove", "remove_suspended", "reactivate"}:
            return []
        with _system_step(conn, p.user_id):
            if step.action == "reactivate":
                changed = restore_cascade_suspended(conn, ws)
                audit_action = "workspace.tenants_restored"
            else:
                changed = cascade_suspend_tenants(conn, ws)
                audit_action = "workspace.tenants_suspended"
            if changed:
                lmqa_audit.append(
                    conn,
                    org_id=target["org_id"],
                    workspace_id=ws,
                    action=audit_action,
                    target_type="workspace",
                    target_id=ws,
                    payload={
                        "count": len(changed),
                        "state_reason": "workspace_frozen",
                        "admin_membership_id": str(target["id"]),
                    },
                )
        return changed

    def decide_admin(  # noqa: PLR0913 - the route's fields: action, owner-linked flag and the reason
        self,
        p: Principal,
        membership_id: str,
        action: str,
        *,
        owner_linked: bool = False,
        reason_code: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        sa = p.membership
        assert sa is not None
        # Task 23.4: the reason code goes to audit metadata, the note only to the sealed payload (R-60.5).
        sealed = check_reason(reason_code, note)
        if route_step("admin_membership", action, "") is None:
            raise NotFound("Unknown action.")
        if owner_linked and action != "approve":
            raise BadRequest("owner_linked is declared only when approving an admin.")
        with self._db.as_service("identity", p) as conn:
            target = conn.execute(
                "select m.id, m.user_id, m.org_id, m.workspace_id, m.role, m.status, w.status as workspace_status"
                " from memberships m join workspaces w on w.id = m.workspace_id"
                " where m.id = %s and m.org_id = %s and m.role = 'admin' for update of m",
                [membership_id, sa.org_id],
            ).fetchone()
            if owner_linked and target is not None:
                self._check_owner_linked(conn, p, target)
            if (
                target is not None
                and target["status"] == "pending_approval"
                and target["workspace_status"] == "frozen"
            ):
                # A successor request (task 23.1): it takes effect only through a two-person
                # `successor_transfer` governance request (R-18.3, R-18.4), never through approve or reject here.
                raise Conflict("A successor takes over the workspace through a successor transfer.")
            target, step = self._decide(conn, p, target, "admin_membership", action, "Admin")
            if owner_linked:
                conn.execute(
                    "update memberships set owner_linked = true where id = %s", [target["id"]]
                )
            assert step.workspace_status is not None
            _move_workspace(
                conn, target["workspace_id"], target["workspace_status"], step.workspace_status
            )
            cascaded = self._admin_cascade(conn, p, target, step)
            payload: dict[str, Any] = {"workspace_id": str(target["workspace_id"])}
            if action == "approve":
                payload["owner_linked"] = owner_linked  # R-9.1: the approval is linked to the flag
            if reason_code:
                payload["reason"] = reason_code
            lmqa_audit.append(
                conn,
                org_id=sa.org_id,
                actor_id=p.user_id,
                action=f"admin.{action}",
                target_type="membership",
                target_id=membership_id,
                payload=payload,
                content=sealed,
            )
        if action == "approve":
            self._provision_after(sa.org_id, target["workspace_id"])
        self._auth0_sync(target["user_id"], sa.org_id, "admin", step.to_status)
        tenant_status = "active" if step.workspace_status == "active" else "suspended"
        # 8.6 step 3 for every cascaded tenant; the database already decided
        for user_id in cascaded:
            self._auth0_sync(user_id, sa.org_id, "tenant", tenant_status)
        return {
            "id": membership_id,
            "status": step.to_status,
            "workspace_status": step.workspace_status,
        }

    # ------------------------------------------------------------------ Admin: Manage Tenants
    def list_members(self, p: Principal) -> list[dict[str, Any]]:
        """Membership and profile columns only. svc_identity has no grant on content tables, and the design defines
        no per-member usage source, so the frozen per-member counts (`usage_counts`) are not produced here."""
        m = p.membership
        assert m is not None
        with self._db.as_service("identity", p) as conn:
            rows = conn.execute(
                """
                select m.id, m.user_id, m.status, m.created_at, m.decided_at, u.email_ct, u.name_ct,
                       u.last_seen_at, u.job_title, u.department, u.phone_ct, u.profile_updated_at
                from memberships m join users u on u.id = m.user_id
                where m.workspace_id = %s and m.role = 'tenant'
                  and m.status in ('pending_approval', 'active', 'suspended')
                order by (m.status = 'pending_approval') desc, m.created_at
                """,
                [m.workspace_id],
            ).fetchall()
            people = self.open_people(conn, rows)
        return [{**jsonable(r), "status": wire_status(r["status"])} for r in people]

    def decide_member(
        self,
        p: Principal,
        membership_id: str,
        action: str,
        *,
        reason_code: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        admin = p.membership
        assert admin is not None
        # Task 23.4: the reason code goes to audit metadata, the note only to the sealed payload (R-60.5).
        sealed = check_reason(reason_code, note)
        with self._db.as_service("identity", p) as conn:
            target = conn.execute(
                "select id, user_id, org_id, workspace_id, role, status from memberships"
                " where id = %s and workspace_id = %s and role = 'tenant' for update",
                [membership_id, admin.workspace_id],
            ).fetchone()
            target, step = self._decide(conn, p, target, "tenant_membership", action, "Member")
            lmqa_audit.append(
                conn,
                org_id=admin.org_id,
                workspace_id=admin.workspace_id,
                actor_id=p.user_id,
                action=f"tenant.{action}",
                target_type="membership",
                target_id=membership_id,
                payload={"reason": reason_code} if reason_code else None,
                content=sealed,
            )
        self._auth0_sync(target["user_id"], admin.org_id, "tenant", step.to_status)
        return {"id": membership_id, "status": step.to_status}
