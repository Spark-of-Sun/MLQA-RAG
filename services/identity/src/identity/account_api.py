"""Account: authenticators, onboarding status and "sign out everywhere" (task 23.3; R-10.7, R-13.5, R-20.4, R-21.3,
R-21.4, R-23, R-71, R-81.5).

`AccountService` is the logic; the in-process gateway (`gateway_inprocess.account`) calls it directly and the HTTP
edge (`gateway.clients.account`) through the internal routes below, which `identity.api` mounts with one line:

    GET  /internal/v1/account/authenticators     {count, phishing_resistant, has_backup_authenticator, types, synced_at}
    GET  /internal/v1/account/me                 {has_backup_authenticator, capabilities} for `GET /v1/me`
    GET  /internal/v1/account/onboarding-status  membership, organization and workspace state only
    POST /internal/v1/account/sessions/revoke    bump principal_version, notify, end Auth0 sessions

Authenticator counts come only from `user_authenticators` (db/migrations/0031), which `sync_authenticators` fills
read-only from the Auth0 Management API in the identity worker. Nothing here stores or returns an authenticator ID,
name, key or contact value; a user never synced has `has_backup_authenticator` null (unknown), never false.
"""

# No `from __future__ import annotations`: route signatures use the local alias `Who`, which FastAPI must resolve.

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb

import lmqa_audit
from identity.auth0_mgmt import Auth0Error, Auth0Management
from lmqa_models.principal import Principal, wire_status

log = logging.getLogger("identity.account")

ConnFactory = Callable[[], AbstractContextManager[Any]]

# Auth0 authentication-method types -> the names stored and shown (db/migrations/0031 CHECK). Passwords and email
# verification are not authenticators a person can fall back on, so they are not counted.
TYPES: dict[str, str] = {
    "passkey": "passkey",
    "webauthn-roaming": "security_key",
    "webauthn-platform": "platform_authenticator",
    "totp": "totp",
    "push-notification": "push",
    "guardian": "push",
    "phone": "phone",
    "sms": "phone",
    "voice": "phone",
    "email": "email",
    "recovery-code": "recovery_code",
}
PHISHING_RESISTANT = frozenset({"passkey", "security_key", "platform_authenticator"})
BACKUP_MINIMUM = 2  # R-21.3: privileged users hold at least two phishing-resistant authenticators
PRIVILEGED = frozenset({"super_admin", "admin"})
SYNC_MAX_AGE = 900  # seconds before a user's counts are read again
SYNC_BATCH = 50  # users per worker cycle
REVOCATION_CHANNEL = (
    "lmqa_revocation"  # the principal_version_bump trigger's NOTIFY (db/policies/11_access.sql)
)
LIVE_STATUSES = ("pending_approval", "active", "suspended")


def counts_of(methods: list[dict[str, Any]]) -> dict[str, int]:
    """{type: count} of confirmed methods; an unknown type or an unconfirmed enrollment is not counted."""
    out: dict[str, int] = {}
    for method in methods:
        name = TYPES.get(str(method.get("type") or ""))
        if name is None or method.get("confirmed") is False:
            continue
        out[name] = min(out.get(name, 0) + 1, 20)
    return out


def _view(row: Any | None) -> dict[str, Any]:
    if row is None:
        return {
            "count": None,
            "phishing_resistant": None,
            "has_backup_authenticator": None,
            "types": [],
            "synced_at": None,
        }
    counts = dict(row["counts"] or {})
    synced: datetime = row["synced_at"]
    return {
        "count": int(row["total"]),
        "phishing_resistant": int(row["phishing_resistant"]),
        "has_backup_authenticator": int(row["phishing_resistant"]) >= BACKUP_MINIMUM,
        "types": [
            {"type": t, "count": int(n), "phishing_resistant": t in PHISHING_RESISTANT}
            for t, n in sorted(counts.items())
        ],
        "synced_at": synced.isoformat(),
    }


class AccountService:
    def __init__(self, conn: ConnFactory, auth0: Auth0Management | None) -> None:
        self._conn = conn
        self._auth0 = (
            auth0  # None unless AUTH0_ORGANIZATIONS=on (identity.auth0_mgmt.management_from_env)
        )

    # ------------------------------------------------------------------ authenticators (R-21.4, R-71.2)
    def authenticators(self, p: Principal) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "select counts, total, phishing_resistant, synced_at from user_authenticators where user_id = %s",
                [p.user_id],
            ).fetchone()
        view = _view(row)
        view["backup_required"] = p.role in PRIVILEGED
        return view

    def me_extra(self, p: Principal) -> dict[str, Any]:
        """The `GET /v1/me` fields identity owns: `has_backup_authenticator` and the capabilities (R-10.7, R-71.2)."""
        view = self.authenticators(p)
        return {
            "has_backup_authenticator": view["has_backup_authenticator"],
            "capabilities": capabilities(p),
        }

    # ------------------------------------------------------------------ onboarding status (R-13.5, R-71.1)
    @staticmethod
    def onboarding_status(p: Principal) -> dict[str, Any]:
        return onboarding_status(p)

    # ------------------------------------------------------------------ sign out everywhere (R-20.4, R-23)
    def revoke_sessions(self, p: Principal) -> dict[str, Any]:
        """Bump the caller's principal_version and NOTIFY in one transaction (cached principals drop and open
        streams are cut by every gateway's RevocationConsumer), then end the Auth0 sessions and refresh tokens."""
        m = p.membership
        pv: int | None = None
        with self._conn() as conn:
            rows = conn.execute(
                "update memberships set principal_version = principal_version + 1"
                " where user_id = %s and status = any(%s) returning principal_version",
                [p.user_id, list(LIVE_STATUSES)],
            ).fetchall()
            if rows:
                pv = max(int(r["principal_version"]) for r in rows)
                conn.execute("select pg_notify(%s, %s)", [REVOCATION_CHANNEL, f"{p.user_id}:{pv}"])
            if m is not None:
                lmqa_audit.append(
                    conn,
                    org_id=m.org_id,
                    workspace_id=m.workspace_id,
                    actor_id=p.user_id,
                    action="account.sessions_revoked",
                    target_type="user",
                    target_id=p.user_id,
                    payload={"reason_code": "sign_out_everywhere"},
                )
        ended = False
        if self._auth0 is not None:
            try:
                self._auth0.revoke_user_sessions(p.sub)
                ended = True
            except Auth0Error as exc:
                # The database change already cuts streams; the BFF deletes its sessions either way.
                log.warning("Auth0 session revocation failed: %s", type(exc).__name__)
        return {"status": "revoked", "auth0_sessions_ended": ended, "principal_version": pv}


def capabilities(p: Principal) -> dict[str, bool]:
    """While the organization is `pending`, only signing in, enrolling authenticators and the status page (R-10.7)."""
    m = p.membership
    pending_org = m is not None and m.org_status == "pending"
    return {
        "enroll_authenticators": True,
        "onboarding_status": True,
        "limited_to_enrollment": pending_org,
        "workspace": bool(m is not None and m.active and not pending_org),
    }


def onboarding_status(p: Principal) -> dict[str, Any]:
    """Membership and organization state only (no names, IDs or other data), for the awaiting-approval page."""
    m = p.membership
    if m is None:
        return {"membership": None, "organization": None, "workspace": None}
    return {
        "membership": {"role": m.role, "status": wire_status(m.status), "active": m.active},
        "organization": {"status": m.org_status},
        "workspace": None if m.workspace_id is None else {"status": m.workspace_status},
    }


# ---------------------------------------------------------------------------------------------------- worker sync
def sync_authenticators(
    conn: ConnFactory,
    auth0: Auth0Management | None,
    *,
    batch: int = SYNC_BATCH,
    max_age: int = SYNC_MAX_AGE,
) -> dict[str, int]:
    """Read-only sync of authenticator counts from the Management API (R-21.4) for people with a live membership
    whose counts are missing or older than `max_age`. Idempotent; a failed read leaves the old row in place."""
    if auth0 is None:
        return {"synced": 0, "failed": 0}
    with conn() as c:
        due = c.execute(
            "select u.id, u.auth0_sub from users u"
            " left join user_authenticators a on a.user_id = u.id"
            " where exists (select 1 from memberships m where m.user_id = u.id and m.status = any(%s))"
            " and (a.synced_at is null or a.synced_at < now() - make_interval(secs => %s))"
            " order by a.synced_at nulls first limit %s",
            [list(LIVE_STATUSES[:2]), max_age, batch],
        ).fetchall()
    synced = failed = 0
    for row in due:
        try:
            counts = counts_of(auth0.authentication_methods(str(row["auth0_sub"])))
        except Auth0Error as exc:
            failed += 1
            # 401 or 403: the grant lacks `read:authentication_methods`, so no other user would work either.
            if exc.status in {401, 403}:
                log.warning(
                    "authenticator sync refused by Auth0 (%s): grant read:authentication_methods",
                    exc.status,
                )
                break
            continue
        resistant = sum(n for t, n in counts.items() if t in PHISHING_RESISTANT)
        with conn() as c:
            c.execute(
                "insert into user_authenticators (user_id, counts, total, phishing_resistant, synced_at)"
                " values (%s, %s, %s, %s, now())"
                " on conflict (user_id) do update set counts = excluded.counts, total = excluded.total,"
                " phishing_resistant = excluded.phishing_resistant, synced_at = excluded.synced_at",
                [row["id"], Jsonb(counts), sum(counts.values()), resistant],
            )
        synced += 1
    return {"synced": synced, "failed": failed}


# ---------------------------------------------------------------------------------------------------- routes
def account_router(caller: Callable[..., Principal], account: AccountService) -> APIRouter:
    """The internal routes for `gateway.clients.account`; `caller` is identity.api's context-token dependency."""
    router = APIRouter()
    Who = Annotated[Principal, Depends(caller)]

    @router.get("/internal/v1/account/authenticators")
    def account_authenticators(p: Who) -> dict[str, Any]:
        return account.authenticators(p)

    @router.get("/internal/v1/account/me")
    def account_me(p: Who) -> dict[str, Any]:
        return account.me_extra(p)

    @router.get("/internal/v1/account/onboarding-status")
    def account_onboarding_status(p: Who) -> dict[str, Any]:
        return account.onboarding_status(p)

    @router.post("/internal/v1/account/sessions/revoke")
    def account_revoke_sessions(p: Who) -> dict[str, Any]:
        return account.revoke_sessions(p)

    return router
