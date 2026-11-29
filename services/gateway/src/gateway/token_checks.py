"""Token checks that need the database (R-20.7, R-22.4, DEV-30, Q-10).

After the guard resolves the principal from PostgreSQL, the verified token's `org_id` must equal the Auth0
Organization of the caller's membership, and a role claim that differs from the database role is denied with the
uniform 401 and raises an alert (`alerts` row, rule `token_role_mismatch`, delivered by `audit.alerts.Alerting`).
Roles are never taken from the token. Both checks run only when the token carries the claim, so tokens without
`org_id` or a role claim (AUTH0_ORGANIZATIONS=off today) pass unchanged.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

import psycopg

from lmqa_auth.verifier import Unauthorized, check_membership_org, role_claim_mismatch
from lmqa_db import Claims as DbClaims
from lmqa_models.principal import Principal

log = logging.getLogger("gateway")
ROLE_MISMATCH_RULE = "token_role_mismatch"


class TokenFacts(Protocol):
    @property
    def org_id(self) -> str | None: ...
    @property
    def role_claim(self) -> str | None: ...


class _Db(Protocol):
    def as_service(self, name: str, claims: Any) -> Any: ...


def _auth0_org(db: _Db, org_id: str) -> str | None:
    with db.as_service("identity", DbClaims(actor="gateway:token")) as conn:
        row = conn.execute(
            "select auth0_org_id from organizations where id = %s", [org_id]
        ).fetchone()
    return str(row["auth0_org_id"]) if row and row["auth0_org_id"] else None


def _alert_role_mismatch(db: _Db, p: Principal, role_claim: str) -> None:
    m = p.membership
    # No PHI: IDs and role names only. Deduplicated per user and role pair while the alert is open.
    try:
        with db.as_service("identity", DbClaims(actor="gateway:token")) as conn:
            conn.execute(
                "insert into alerts (org_id, workspace_id, rule, severity, summary, dedup_key)"
                " values (%s, %s, %s, 'page', 'token role claim differs from the database role', %s)"
                " on conflict do nothing",
                [
                    m.org_id if m else None,
                    m.workspace_id if m else None,
                    ROLE_MISMATCH_RULE,
                    f"{ROLE_MISMATCH_RULE}:{p.user_id}:{role_claim}:{p.role or 'none'}",
                ],
            )
    except psycopg.Error as exc:  # the request is denied either way; a lost alert is logged
        log.warning("role-mismatch alert not recorded: %s", type(exc).__name__)


def check_token_against_db(db: _Db, claims: TokenFacts, p: Principal) -> None:
    """Raise `Unauthorized` when the token's organization or role claim disagrees with the database."""
    if claims.org_id is not None:
        membership_org = _auth0_org(db, p.membership.org_id) if p.membership else None
        check_membership_org(claims.org_id, membership_org)
    if role_claim_mismatch(claims.role_claim, p.role):
        assert claims.role_claim is not None
        log.warning(
            "token role claim differs from the database role for user %s (claim %r, database %r)",
            p.user_id,
            claims.role_claim,
            p.role,
        )
        _alert_role_mismatch(db, p, claims.role_claim)
        raise Unauthorized("role claim mismatch")
