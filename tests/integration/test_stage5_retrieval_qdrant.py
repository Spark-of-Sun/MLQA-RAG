"""Task 11.3: retrieval on Qdrant, cross-checked under RLS, sole writer of the ledger (R-31.1, R-35.3, R-35.4, R-44).

Real dependencies: PostgreSQL, OpenBao (local key mode) and the Compose Qdrant with a throwaway collection that is
deleted afterwards. Rows are written by the superuser inside a transaction that is always rolled back; every
retrieval transaction runs as `lmqa_app` (`SET LOCAL ROLE`, savepoint per scope), so FORCE RLS decides each row.

The world: the asker owns a private document; a colleague in the same workspace owns another. The Qdrant payload of
the colleague's chunk is stale and names the asker as owner, so the vector filter lets it through and PostgreSQL
must refuse it. Only the dense-free sparse channel is used (one shared term), so no embedding model is loaded.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from lmqa_db import Scope, connect_role
from lmqa_db.migrate import drop_database, migrate
from lmqa_keys import Field, FieldCipher, KeyRing, OpenBaoProvider
from lmqa_models.errors import Forbidden
from lmqa_models.infra import InfraConfigError, load_infra_settings
from lmqa_models.principal import Membership, Principal
from lmqa_models.settings import load_settings
from lmqa_vectorstore import create_embedder
from lmqa_vectorstore.qdrant import ChunkPoint, NoFilter, VectorReader, VectorScope, VectorWriter
from lmqa_vectorstore.search import SearchQuery
from retrieval.service import RetrievalService
from retrieval.vector_search import cross_checked, qdrant_candidates

# The Compose Qdrant is plain HTTP on localhost; the client warns about the API key on it.
pytestmark = [
    pytest.mark.stage5,
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore:Api key is used with an insecure connection"),
]

MINE = "Either party may terminate this Agreement upon thirty (30) days' prior written notice."
THEIRS = (
    "The supplier shall indemnify the customer against third-party intellectual property claims."
)


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    existing = os.environ.get("LMQA_TEST_DATABASE")
    if existing:
        yield existing
        return
    cfg = load_settings()
    name = f"lmqa_scratch_retrieval_{os.getpid()}"
    try:
        migrate(cfg, name)
    except psycopg.OperationalError as exc:  # pragma: no cover - no Postgres running
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    yield name
    drop_database(cfg, name)


@pytest.fixture(scope="module")
def provider() -> OpenBaoProvider:
    try:
        bao = OpenBaoProvider()
        bao.ensure_mount()
    except (InfraConfigError, httpx.HTTPError) as exc:  # pragma: no cover - no OpenBao running
        pytest.skip(f"OpenBao unavailable: {exc}")
    return bao


@pytest.fixture(scope="module")
def collection() -> Iterator[tuple[VectorWriter, VectorReader]]:
    infra = load_infra_settings()
    name = f"lmqa_test_retrieval_{uuid.uuid4().hex[:12]}"
    writer = VectorWriter(
        infra.qdrant_url, infra.require("QDRANT_KEY_RW"), collection=name, dense_size=4
    )
    writer.ensure_collection()
    try:
        yield (
            writer,
            VectorReader(infra.qdrant_url, infra.require("QDRANT_KEY_RO"), collection=name),
        )
    finally:
        httpx.delete(
            f"{infra.qdrant_url}/collections/{name}",
            headers={"api-key": infra.require("QDRANT_KEY_RW")},
            timeout=10,
        ).raise_for_status()


class SharedConnection:
    """`Database.scoped` on the test's single rolled-back connection: each scope is a savepoint run as lmqa_app."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self.conn = conn

    @contextmanager
    def scoped(self, user_id: str) -> Iterator[Scope]:
        try:
            with self.conn.transaction():
                self.conn.execute("set local role lmqa_app")
                self.conn.execute("select set_config('app.user_id', %s, true)", [str(user_id)])
                yield Scope(self.conn, str(user_id))
        finally:
            self.conn.execute("reset role")


@dataclass
class World:
    conn: psycopg.Connection[Any]
    org: UUID
    ws: UUID
    asker: UUID
    suspended: UUID
    mine: UUID
    theirs: UUID
    query: UUID
    service: RetrievalService
    encoded: list[str]

    def principal(self, who: UUID) -> Principal:
        m = Membership(
            str(uuid4()),
            "tenant",
            "active",
            str(self.org),
            "Org",
            "legal",
            "active",
            str(self.ws),
            "WS",
            "active",
        )
        return Principal(str(who), f"test|{who}", None, None, m)

    def ledger(self) -> list[dict[str, Any]]:
        return self.conn.execute(
            "select alias, chunk_id, chunk_sha256, rank from retrieval_records where query_id = %s order by rank",
            [self.query],
        ).fetchall()


def _document(
    conn: psycopg.Connection[Any], cipher: FieldCipher, ids: tuple[UUID, ...], text: str
) -> None:
    org, ws, owner, doc, chunk = ids
    cipher.new_document(conn, org, ws, doc)
    conn.execute(
        "insert into documents (id, org_id, workspace_id, owner_id, title_ct, filename_ct, file_type,"
        " size_bytes, sha256, object_key, visibility, tier, status)"
        " values (%s, %s, %s, %s, %s, '\\x00', 'txt', 1, 'x', 'k', 'private', 1, 'ready')",
        [
            doc,
            org,
            ws,
            owner,
            cipher.seal(conn, Field.document("document.title", org, ws, doc), "Agreement"),
        ],
    )
    args = (org, ws, doc, chunk, 1)
    conn.execute(
        "insert into chunks (id, org_id, workspace_id, document_id, owner_id, visibility, tier, ordinal,"
        " kind, text_ct, section_ct, text_sha256, token_count, page_start, page_end)"
        " values (%s, %s, %s, %s, %s, 'private', 1, 0, 'paragraph', %s, %s, %s, 20, 1, 1)",
        [
            chunk,
            org,
            ws,
            doc,
            owner,
            cipher.seal(conn, Field.chunk("chunk.text", *args), text),
            cipher.seal(conn, Field.chunk("chunk.section", *args), "Section 1"),
            hashlib.sha256(text.encode()).hexdigest(),
        ],
    )


@pytest.fixture
def world(
    database: str, provider: OpenBaoProvider, collection: tuple[VectorWriter, VectorReader]
) -> Iterator[World]:
    writer, reader = collection
    ring = KeyRing(provider)
    cipher = FieldCipher(ring)
    org, ws = uuid4(), uuid4()
    asker, colleague, suspended = uuid4(), uuid4(), uuid4()
    doc_mine, doc_theirs, mine, theirs, query = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    settings = dataclasses.replace(load_settings(), rerank_model=None)
    with (
        connect_role(load_settings(), "postgres", database=database, row_factory=dict_row) as conn,
        conn.transaction(force_rollback=True),
    ):
        conn.execute(
            "insert into organizations (id, name, kind, status) values (%s, 'Retrieval org', 'legal', 'active')",
            [org],
        )
        conn.execute(
            "insert into workspaces (id, org_id, name, status) values (%s, %s, 'Retrieval', 'active')",
            [ws, org],
        )
        ring.ensure_workspace_key(conn, org, ws)
        for u, status in ((asker, "active"), (colleague, "active"), (suspended, "suspended")):
            conn.execute("insert into users (id, auth0_sub) values (%s, %s)", [u, f"test|{u}"])
            conn.execute(
                "insert into memberships (user_id, org_id, workspace_id, role, status)"
                " values (%s, %s, %s, 'tenant', %s)",
                [u, org, ws, status],
            )
        _document(conn, cipher, (org, ws, asker, doc_mine, mine), MINE)
        _document(conn, cipher, (org, ws, colleague, doc_theirs, theirs), THEIRS)
        conn.execute(
            "insert into queries (id, org_id, workspace_id, user_id, question_ct, outcome, result_ct, state)"
            " values (%s, %s, %s, %s, '\\x00', 'refused', '\\x00', 'streaming')",
            [query, org, ws, asker],
        )
        # The colleague's point carries a stale owner (the asker): the filter admits it, RLS must not.
        writer.upsert(
            [
                ChunkPoint(
                    str(chunk),
                    str(doc),
                    1,
                    str(org),
                    str(ws),
                    str(asker),
                    "private",
                    None,
                    1,
                    [1.0, 0.0, 0.0, 0.0],
                    [1],
                    [1.0],
                )
                for chunk, doc in ((mine, doc_mine), (theirs, doc_theirs))
            ]
        )
        encoded: list[str] = []

        def sparse(text: str) -> tuple[list[int], list[float]]:
            encoded.append(text)
            return [1], [1.0]

        service = RetrievalService(
            settings,
            SharedConnection(conn),  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
            create_embedder(settings, warm=False),
            cipher,
            vector_reader=reader,
            sparse_encoder=sparse,
        )
        yield World(conn, org, ws, asker, suspended, mine, theirs, query, service, encoded)
    provider.destroy_now(f"lmqa-org-{org}")


def test_refused_id_is_dropped_counted_and_ledger_written_by_retrieval(world: World) -> None:
    found = world.service.retrieve(
        world.principal(world.asker),
        "How can the agreement be terminated?",
        budget_tokens=4000,
        query_id=str(world.query),
    )
    assert [(s.alias, s.chunk_id, s.text) for s in found.sources] == [
        ("chunk_1", str(world.mine), MINE)
    ]
    assert [(d.chunk_id, d.reason) for d in found.dropped] == [(str(world.theirs), "not_visible")]
    assert found.stats["vector_store"] == "qdrant"
    assert found.stats["candidates"] == 2 and found.stats["rls_refused"] == 1
    assert [
        (r["alias"], str(r["chunk_id"]), r["chunk_sha256"], r["rank"]) for r in world.ledger()
    ] == [("chunk_1", str(world.mine), hashlib.sha256(MINE.encode()).hexdigest(), 1)]


def test_without_query_id_nothing_is_recorded(world: World) -> None:
    found = world.service.retrieve(
        world.principal(world.asker), "termination notice", budget_tokens=4000
    )
    assert [s.chunk_id for s in found.sources] == [str(world.mine)]
    assert world.ledger() == []


def test_no_filter_is_403_before_any_search(world: World) -> None:
    # A suspended member has no active workspace, so PostgreSQL resolves no vector scope.
    with pytest.raises(Forbidden) as exc:
        world.service.retrieve(
            world.principal(world.suspended),
            "termination notice",
            budget_tokens=4000,
            query_id=str(world.query),
        )
    assert exc.value.status == 403
    assert world.encoded == [] and world.ledger() == []


_ORG, _WS, _USER = (str(uuid4()), str(uuid4()), str(uuid4()))


@pytest.mark.parametrize(
    "vscope",
    [
        VectorScope(_ORG, _WS, _USER, "super_admin"),
        VectorScope(_ORG, _WS, _USER, "tenant", active=False),
        VectorScope(_ORG, "", _USER, "tenant"),
    ],
    ids=["operator-role", "inactive", "no-workspace"],
)
def test_no_filter_runs_no_search(
    vscope: VectorScope, collection: tuple[VectorWriter, VectorReader]
) -> None:
    reader = collection[1]
    encoded: list[str] = []

    def sparse(text: str) -> tuple[list[int], list[float]]:
        encoded.append(text)
        return [1], [1.0]

    queries = [SearchQuery("termination notice", {}, 1.0)]
    with pytest.raises(NoFilter):
        qdrant_candidates(reader, vscope, queries, prefetch=10, sparse=sparse)
    with pytest.raises(NoFilter):
        cross_checked(
            reader,
            vscope,
            queries,
            prefetch=10,
            want=5,
            visible_ids=set,
            sparse=sparse,
        )
    assert encoded == []
