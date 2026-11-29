# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""build_filter against the §5.4 oracle on hand-built worlds (R-4.4, R-6.3, R-35.2, R-35.3, R-35.6).

Each world's documents are loaded as points into an in-process Qdrant (`:memory:`, the real filter engine, no
server), and the points matched by `build_filter` are compared with `oracle.can_read`. The scope is derived from the
world the way `app_vector_scope()` derives it from PostgreSQL.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from qdrant_client import QdrantClient, models

from lmqa_testing.oracle import Document, Principal, World, can_read
from lmqa_vectorstore.qdrant import (
    INLINE_MATTERS,
    OVERFETCH_CANDIDATES,
    OVERFETCH_CAP,
    NoFilter,
    VectorScope,
    build_filter,
    candidate_limits,
)

pytestmark = [pytest.mark.unit, pytest.mark.stage5]

NOW = datetime(2026, 3, 1, tzinfo=UTC)
LATER, EARLIER = NOW + timedelta(hours=1), NOW - timedelta(hours=1)
ORG = {"ws-1": "org-1", "ws-2": "org-1", "ws-3": "org-2"}
MATTERS = ("m-1", "m-2", "m-3", "m-4")
ME, OTHER = "me", "other"


def documents() -> tuple[Document, ...]:
    """Every owner, visibility, matter and tier combination in three workspaces."""
    docs: list[Document] = []
    combos = itertools.product(
        ORG, (ME, OTHER), (*MATTERS, None), ("matter", "private"), (1, 2, 3, 4)
    )
    for n, (ws, owner, matter, vis, tier) in enumerate(combos):
        if vis == "matter" and matter is None:
            continue  # the CHECK constraint forbids it (R-4.2)
        docs.append(Document(f"d-{n}", ws, owner, vis, matter, tier))
    return tuple(docs)


DOCS = documents()


def scope_of(w: World, p: Principal) -> VectorScope:
    """The Python twin of app_vector_scope() in db/policies/11_access.sql."""
    ws = p.workspace_id or ""
    return VectorScope(
        org_id=ORG.get(ws, ""),
        workspace_id=ws,
        user_id=p.user_id,
        role=p.role,
        walled_matters=frozenset(m for u, m in w.walls if u == p.user_id),
        grants=tuple(
            (m, t)
            for (u, m), (t, exp) in w.grants.items()
            if u == p.user_id and (exp is None or exp > w.now)
        ),
        emergency=tuple(
            (m, cap)
            for (u, m), (cap, exp) in w.emergency.items()
            if u == p.user_id
            and exp > w.now
            and w.emergency_enabled.get(ws, False)
            and p.org_kind in {"medical", "both"}
        ),
        break_glass=w.admin_can_read_private.get(ws, False)
        and w.break_glass.get(p.user_id, EARLIER) > w.now,
        active=p.membership_active and p.workspace_active and p.org_active,
    )


@pytest.fixture(scope="module")
def client() -> Iterator[QdrantClient]:
    c = QdrantClient(":memory:")
    c.create_collection(
        "t", vectors_config=models.VectorParams(size=1, distance=models.Distance.COSINE)
    )
    c.upsert(
        "t",
        points=[
            models.PointStruct(
                id=i,
                vector=[1.0],
                payload={
                    "doc": d.id,
                    "org_id": ORG[d.workspace_id],
                    "workspace_id": d.workspace_id,
                    "owner_id": d.owner_id,
                    "visibility": d.visibility,
                    "matter_id": d.matter_id,
                    "tier": d.tier,
                },
            )
            for i, d in enumerate(DOCS)
        ],
    )
    yield c
    c.close()


def matched(client: QdrantClient, flt: models.Filter) -> set[str]:
    points, _ = client.scroll("t", scroll_filter=flt, limit=len(DOCS) + 1, with_payload=True)
    return {str(p.payload["doc"]) for p in points if p.payload}


def allowed(w: World, p: Principal) -> set[str]:
    return {d.id for d in DOCS if can_read(w, p, d)}


def walled_docs(w: World, p: Principal) -> set[str]:
    return {d.id for d in DOCS if d.matter_id is not None and (p.user_id, d.matter_id) in w.walls}


TENANT = Principal(ME, "tenant", "ws-1", True, True, True, "medical")
ADMIN = Principal(ME, "admin", "ws-1", True, True, True, "legal")

WORLDS = {
    "tenant grants, expiry, wall on owned and granted matter, emergency": (
        TENANT,
        World(
            now=NOW,
            walls={(ME, "m-3"), (OTHER, "m-1")},
            grants={(ME, "m-1"): (2, None), (ME, "m-2"): (4, EARLIER), (ME, "m-3"): (4, None)},
            emergency={(ME, "m-4"): (4, LATER), (ME, "m-2"): (1, EARLIER)},
            emergency_enabled={"ws-1": True},
        ),
    ),
    "tenant emergency without the workspace flag": (
        TENANT,
        World(now=NOW, emergency={(ME, "m-4"): (2, LATER)}, grants={(ME, "m-1"): (1, LATER)}),
    ),
    "admin with a wall, no break-glass": (ADMIN, World(now=NOW, walls={(ME, "m-2")})),
    "admin with break-glass and the private flag": (
        ADMIN,
        World(
            now=NOW,
            walls={(ME, "m-4")},
            break_glass={ME: LATER},
            admin_can_read_private={"ws-1": True},
        ),
    ),
    "admin with break-glass but the flag off": (ADMIN, World(now=NOW, break_glass={ME: LATER})),
}


@pytest.mark.parametrize("name", WORLDS)
def test_inline_filter_equals_the_oracle(client: QdrantClient, name: str) -> None:
    p, w = WORLDS[name]
    flt = build_filter(scope_of(w, p))
    got, want = matched(client, flt), allowed(w, p)
    assert got == want, (sorted(got - want), sorted(want - got))
    assert not got & walled_docs(w, p)


@pytest.mark.parametrize("name", WORLDS)
def test_filter_always_constrains_org_and_workspace(name: str) -> None:
    p, w = WORLDS[name]
    must = build_filter(scope_of(w, p)).must
    assert isinstance(must, list)
    keys = {c.key: c.match for c in must if isinstance(c, models.FieldCondition)}
    assert keys["org_id"] == models.MatchValue(value="org-1")
    assert keys["workspace_id"] == models.MatchValue(value="ws-1")


def test_overfetch_is_a_superset_and_still_excludes_walls(client: QdrantClient) -> None:
    grants: dict[tuple[str, str], tuple[int, datetime | None]] = {
        (ME, f"x-{i}"): (4, None) for i in range(INLINE_MATTERS)
    }
    grants[(ME, "m-1")] = (2, None)
    w = World(now=NOW, walls={(ME, "m-3")}, grants=grants)
    scope = scope_of(w, TENANT)
    assert scope.overfetch
    got, want = matched(client, build_filter(scope)), allowed(w, TENANT)
    assert want <= got
    assert got - want  # wider than RLS: RLS removes the rest (R-35.6)
    assert not got & walled_docs(w, TENANT)
    assert all(d.workspace_id == "ws-1" for d in DOCS if d.id in got)


@pytest.mark.parametrize(
    "principal",
    [
        Principal(ME, "tenant", "ws-1", False, True, True),
        Principal(ME, "admin", "ws-1", True, False, True),
        Principal(ME, "tenant", "ws-1", True, True, False),
        Principal(ME, "super_admin", "ws-1", True, True, True),
        Principal(ME, "operator", None, True, True, True),
    ],
)
def test_no_filter_for_inactive_or_non_content_principals(principal: Principal) -> None:
    w = World(now=NOW)
    assert not allowed(w, principal)
    with pytest.raises(NoFilter):
        build_filter(scope_of(w, principal))


def test_candidate_limits() -> None:
    inline = VectorScope("org-1", "ws-1", ME, "tenant", grants=(("m-1", 2),))
    assert candidate_limits(inline, 100) == (100,)
    many = VectorScope(
        "org-1",
        "ws-1",
        ME,
        "tenant",
        grants=tuple((f"x-{i}", 1) for i in range(INLINE_MATTERS + 1)),
    )
    assert candidate_limits(many, 100) == (OVERFETCH_CANDIDATES, 1000, OVERFETCH_CAP)
    assert candidate_limits(many, 5000) == (5000,)
    with pytest.raises(ValueError, match="positive"):
        candidate_limits(many, 0)
