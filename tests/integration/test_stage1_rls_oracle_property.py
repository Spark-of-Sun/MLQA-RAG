"""Task 3.10: Property 1, RLS equals the access oracle (G1.4).

**Validates: Requirements 3.1, 3.4, 4.1, 4.5, 4.6, 5.4, 6.2, 6.9, 7, 8**

Each Hypothesis example draws one `lmqa_testing.strategies.worlds()` world (organizations, workspaces, members in
every state, matters, grants with tiers and expiries, walls, emergency exceptions, break-glass sessions, documents in
every visibility and tier, a super_admin and an operator), writes it to the real PostgreSQL as a superuser inside one
transaction that is always rolled back, and then reads `documents` and `chunks` for every principal and every
operation through `lmqa_db.scoped()` under the NOBYPASSRLS runtime roles that hold SELECT on content. The rows
returned must be exactly the rows `lmqa_testing.oracle.can_read` allows. One scenario is one (principal, document,
operation) triple checked on both tables; the test asserts at least 20,000 of them.

Database: LMQA_TEST_DATABASE, else the migrated dev database (`DB_NAME`). Nothing is committed. Time is mapped onto
the transaction's constant `now()`: an oracle instant `t` becomes `now() + (t - world.now)`, so every expiry keeps its
sign. Emergency exceptions and break-glass sessions may last at most one hour (CHECK constraints), so a live one is
capped at 59 minutes; the oracle only compares expiries with `now`, so the cap changes no decision. The exception's
`tier_cap` is stored as `min(cap, 3)` (CHECK tier_cap <= 3), which the oracle applies anyway (R-5.4).

`svc_reconciler` is not a principal-scoped reader: by design it reads index metadata of every row through its own
`reconciler_meta` policy (no content columns), so it is outside this property.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from psycopg import sql

from lmqa_db import Claims, connect_role, scoped
from lmqa_models.settings import load_settings
from lmqa_testing import strategies
from lmqa_testing.oracle import OPERATIONS, World, can_read, decide

pytestmark = [pytest.mark.stage1, pytest.mark.integration, pytest.mark.isolation]

# Runtime roles granted SELECT on documents and chunks (db/roles/grants.sql), all NOBYPASSRLS.
READERS = ("lmqa_app", "svc_retrieval", "svc_generation", "svc_validator", "svc_ingestion")
# Runtime roles that must not read content at all (operators and the control plane, R-4.6).
NO_CONTENT = ("svc_gateway", "svc_identity", "svc_audit_reader", "svc_ops", "ops_metadata_ro")
MIN_SCENARIOS = 20_000
EXAMPLES = 300
LIVE_CAP = timedelta(
    minutes=59
)  # expires_at <= created_at + 1 hour on exceptions and break-glass sessions
VISIBLE = (
    "select 'documents', id from documents where workspace_id = any(%(ws)s)"
    " union all select 'chunks', document_id from chunks where workspace_id = any(%(ws)s)"
)


@pytest.fixture(scope="module")
def conn() -> Iterator[psycopg.Connection[Any]]:
    cfg = load_settings()
    name = os.environ.get("LMQA_TEST_DATABASE") or cfg.db_name
    try:
        c = connect_role(cfg, "postgres", database=name, autocommit=True)
    except psycopg.OperationalError as exc:  # pragma: no cover - no Postgres running
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with c:
        # The strategies use readable UUIDs (kind << 96 | n); none may already exist, or a row could be shared.
        clash = c.execute(
            "select count(*) from users where id < '00000010-0000-0000-0000-000000000000'"
        ).fetchone()
        assert clash is not None and clash[0] == 0, (
            "generated user ids already exist in this database"
        )
        yield c


class _AsRole:
    """The pool side of `lmqa_db.scoped()`: lends the seeding connection switched to one NOBYPASSRLS role, so the
    uncommitted world is visible and FORCE RLS decides every row. `scoped()` itself opens the (nested) transaction
    and writes the claims transaction-locally."""

    def __init__(self, conn: psycopg.Connection[Any], role: str) -> None:
        self.conn, self.role = conn, role

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[Any]]:
        self.conn.execute(sql.SQL("set role {}").format(sql.Identifier(self.role)))
        try:
            yield self.conn
        finally:
            self.conn.execute("reset role")


def _seed(conn: psycopg.Connection[Any], w: World) -> list[UUID]:
    """Write `w` as rows; return its workspace ids."""
    now: datetime = conn.execute("select now()").fetchone()[0]

    def at(t: datetime, cap: timedelta | None = None) -> datetime:
        delta = t - w.now
        return now + (min(delta, cap) if cap is not None else delta)

    members = [p for p in w.principals if p.workspace_id is not None]
    by_ws: dict[str, list[Any]] = defaultdict(list)
    for p in members:
        by_ws[p.workspace_id].append(p)
    admin_of = {ws: next(p.user_id for p in ps if p.role == "admin") for ws, ps in by_ws.items()}
    # One organization per (kind, active) pair: several workspaces may share one, as in production.
    orgs: dict[tuple[str, bool], UUID] = {}
    org_of: dict[str, UUID] = {}
    for ws, ps in by_ws.items():
        key = (ps[0].org_kind, ps[0].org_active)
        org_of[ws] = orgs.setdefault(key, UUID(int=(6 << 96) | len(orgs) + 1))
    matter_ws: dict[str, str] = {}
    for d in w.documents:
        if d.matter_id:
            matter_ws[d.matter_id] = d.workspace_id
    ws_of_user = {p.user_id: p.workspace_id for p in members}
    for u, m in (*w.walls, *w.grants, *w.emergency):
        matter_ws.setdefault(m, ws_of_user[u])

    cur = conn.cursor()
    cur.executemany(
        "insert into users (id, auth0_sub) values (%s, %s)",
        [(p.user_id, f"test|{p.user_id}") for p in w.principals],
    )
    cur.executemany(
        "insert into organizations (id, name, kind, status) values (%s, %s, %s, %s)",
        [
            (o, f"Org {o}", kind, "active" if active else "suspended")
            for (kind, active), o in orgs.items()
        ],
    )
    cur.executemany(
        "insert into workspaces (id, org_id, name, status, emergency_access, admin_can_read_private)"
        " values (%s, %s, %s, %s, %s, %s)",
        [
            (
                ws,
                org_of[ws],
                f"Workspace {ws}",
                "active" if ps[0].workspace_active else "frozen",
                w.emergency_enabled.get(ws, False),
                w.admin_can_read_private.get(ws, False),
            )
            for ws, ps in by_ws.items()
        ],
    )
    memberships = [
        (
            p.user_id,
            org_of[p.workspace_id],
            p.workspace_id,
            p.role,
            "active" if p.membership_active else "suspended",
        )
        for p in members
    ]
    supers = [p for p in w.principals if p.role == "super_admin"]
    memberships += [
        (p.user_id, next(iter(orgs.values())), None, "super_admin", "active") for p in supers
    ]
    # The operator principal is a user with no membership: the operator plane has no content identity.
    cur.executemany(
        "insert into memberships (user_id, org_id, workspace_id, role, status) values (%s, %s, %s, %s, %s)",
        memberships,
    )
    cur.executemany(
        "insert into matters (id, org_id, workspace_id, label, kind, created_by)"
        " values (%s, %s, %s, %s, 'matter', %s)",
        [(m, org_of[ws], ws, f"Matter {m}", admin_of[ws]) for m, ws in matter_ws.items()],
    )
    cur.executemany(
        "insert into matter_grants (org_id, workspace_id, matter_id, user_id, max_tier, granted_by, expires_at)"
        " values (%s, %s, %s, %s, %s, %s, %s)",
        [
            (org_of[ws], ws, m, u, tier, admin_of[ws], None if exp is None else at(exp))
            for (u, m), (tier, exp) in w.grants.items()
            for ws in (matter_ws[m],)
        ],
    )
    cur.executemany(
        "insert into matter_walls (org_id, workspace_id, matter_id, user_id, reason_code, created_by)"
        " values (%s, %s, %s, %s, 'conflict_of_interest', %s)",
        [(org_of[ws], ws, m, u, admin_of[ws]) for u, m in w.walls for ws in (matter_ws[m],)],
    )
    cur.executemany(
        "insert into access_exceptions (org_id, workspace_id, matter_id, user_id, reason_code, tier_cap, state,"
        " expires_at, review_due_at) values (%s, %s, %s, %s, 'treatment_emergency', %s, 'active', %s, %s)",
        [
            (org_of[ws], ws, m, u, min(cap, 3), at(exp, LIVE_CAP), now + timedelta(hours=72))
            for (u, m), (cap, exp) in w.emergency.items()
            for ws in (matter_ws[m],)
        ],
    )
    cur.executemany(
        "insert into break_glass_sessions (org_id, workspace_id, admin_user_id, reason, step_up_at, state,"
        " expires_at) values (%s, %s, %s, 'property test incident', %s, 'active', %s)",
        [
            (org_of[ws_of_user[a]], ws_of_user[a], a, now, at(exp, LIVE_CAP))
            for a, exp in w.break_glass.items()
        ],
    )
    cur.executemany(
        "insert into documents (id, org_id, workspace_id, owner_id, title_ct, filename_ct, file_type, size_bytes,"
        " sha256, object_key, visibility, matter_id, tier, status)"
        " values (%s, %s, %s, %s, '\\x00', '\\x00', 'txt', 1, 'x', 'k', %s, %s, %s, 'ready')",
        [
            (
                d.id,
                org_of[d.workspace_id],
                d.workspace_id,
                d.owner_id,
                d.visibility,
                d.matter_id,
                d.tier,
            )
            for d in w.documents
        ],
    )
    cur.executemany(
        "insert into chunks (org_id, workspace_id, document_id, owner_id, visibility, matter_id, tier, ordinal,"
        " kind, text_ct, text_sha256, token_count)"
        " values (%s, %s, %s, %s, %s, %s, %s, 0, 'paragraph', '\\x00', 'x', 1)",
        [
            (
                org_of[d.workspace_id],
                d.workspace_id,
                d.id,
                d.owner_id,
                d.visibility,
                d.matter_id,
                d.tier,
            )
            for d in w.documents
        ],
    )
    return [UUID(ws) for ws in by_ws]


def test_runtime_roles_without_content_cannot_select_content(conn: psycopg.Connection[Any]) -> None:
    """Operator and control-plane roles hold no SELECT on documents or chunks (R-4.6); every reader is NOBYPASSRLS."""
    for role in NO_CONTENT:
        for table in ("documents", "chunks"):
            row = conn.execute(
                "select has_table_privilege(%s, %s, 'select')", [role, table]
            ).fetchone()
            assert row is not None and row[0] is False, (role, table)
    bypass = conn.execute(
        "select rolname from pg_roles where rolname = any(%s) and (rolbypassrls or rolsuper)",
        [list(READERS)],
    ).fetchall()
    assert bypass == []


def test_rls_equals_the_access_oracle(conn: psycopg.Connection[Any]) -> None:
    # Feature: legal-medical-qa, Property 1: RLS equals the access oracle
    checked = [0]

    @settings(
        max_examples=EXAMPLES,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(w=strategies.worlds())
    def check(w: World) -> None:
        mismatches: list[str] = []
        with conn.transaction(force_rollback=True):
            workspaces = _seed(conn, w)
            for i, p in enumerate(w.principals):
                for j, op in enumerate(OPERATIONS):
                    role = READERS[(i * len(OPERATIONS) + j) % len(READERS)]
                    claims = Claims(user_id=UUID(p.user_id), extra={"operation": op})
                    with scoped(cast("Any", _AsRole(conn, role)), claims) as c:
                        rows = c.execute(VISIBLE, {"ws": workspaces}).fetchall()
                    expected = {UUID(d.id) for d in w.documents if can_read(w, p, d, op)}
                    for table in ("documents", "chunks"):
                        got = {r[1] for r in rows if r[0] == table}
                        if got != expected:
                            wrong = {
                                d.id: decide(w, p, d, op)
                                for d in w.documents
                                if UUID(d.id) in got ^ expected
                            }
                            mismatches.append(
                                f"{role} {table} op={op} principal={p}: extra={sorted(map(str, got - expected))}"
                                f" missing={sorted(map(str, expected - got))} oracle(rule, allow)={wrong}"
                            )
        assert not mismatches, "\n".join(mismatches)
        checked[0] += len(w.principals) * len(w.documents) * len(OPERATIONS)

    check()
    assert checked[0] >= MIN_SCENARIOS, f"only {checked[0]} scenarios ran"
