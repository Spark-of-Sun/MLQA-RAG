"""Task 9.10: the `index_outbox` trigger, the indexer and the reconciler on Qdrant (R-36.1, R-36.2, R-36.4).

PostgreSQL is a scratch database migrated from scratch (never the dev database), and Qdrant is a throwaway collection
with a unique name on the running Qdrant, deleted at the end. Each test seeds its world as a superuser inside one
transaction that is rolled back. The indexer and the reconciler run their real SQL in that transaction as
`svc_reconciler` (`SET LOCAL ROLE`), so FORCE RLS, the policies and the column grants decide what they may do.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from qdrant_client import QdrantClient

from ingestion.production import Indexer, Reconciler, backoff_seconds
from lmqa_db import Claims, connect_role
from lmqa_db.migrate import drop_database, migrate
from lmqa_db.pool import SERVICE_ROLES
from lmqa_models.infra import load_infra_settings
from lmqa_models.settings import load_settings
from lmqa_vectorstore.qdrant import ChunkPoint, VectorWriter, point_id

pytestmark = [
    pytest.mark.stage4,
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore:Api key is used with an insecure connection"),  # loopback dev Qdrant
]

DIM = 4


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    cfg = load_settings()
    name = f"lmqa_scratch_outbox_{os.getpid()}"
    try:
        migrate(cfg, name)
    except psycopg.OperationalError as exc:  # pragma: no cover - no Postgres running
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    yield name
    drop_database(cfg, name)


@pytest.fixture(scope="module")
def qdrant() -> Iterator[tuple[VectorWriter, QdrantClient]]:
    infra = load_infra_settings()
    key = infra.require("QDRANT_KEY_RW")
    collection = f"lmqa_test_outbox_{uuid4().hex[:12]}"
    raw = QdrantClient(url=infra.qdrant_url, api_key=key, timeout=10, prefer_grpc=False)
    try:
        raw.get_collections()
    except Exception as exc:  # pragma: no cover - no Qdrant running
        pytest.skip(f"Qdrant unavailable: {exc}")
    writer = VectorWriter(infra.qdrant_url, key, collection=collection, dense_size=DIM)
    writer.ensure_collection()
    try:
        yield writer, raw
    finally:
        raw.delete_collection(collection)


class RoleDb:
    """`Database.as_service` on one superuser connection: each call is a savepoint run as the service's role."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self.conn = conn

    @contextmanager
    def as_service(self, name: str, claims: Claims) -> Iterator[psycopg.Connection[Any]]:
        try:
            with self.conn.transaction():
                self.conn.execute(
                    sql.SQL("set local role {}").format(sql.Identifier(SERVICE_ROLES[name]))
                )
                for key, value in claims.settings().items():
                    self.conn.execute("select set_config(%s, %s, true)", [f"app.{key}", value])
                yield self.conn
        finally:
            self.conn.execute("reset role")


@dataclass
class World:
    conn: psycopg.Connection[Any]
    org: str
    ws: str
    owner: str
    docs: dict[str, list[str]]  # document id -> chunk ids

    def point(self, doc: str, chunk: str, tier: int = 1) -> ChunkPoint:
        return ChunkPoint(
            chunk_id=chunk,
            document_id=doc,
            version=1,
            org_id=self.org,
            workspace_id=self.ws,
            owner_id=self.owner,
            visibility="private",
            matter_id=None,
            tier=tier,
            dense=[0.1, 0.2, 0.3, 0.4],
        )

    def outbox(self, doc: str) -> list[dict[str, Any]]:
        return self.conn.execute(
            "select operation, state, attempts, next_attempt_at > now() as deferred from index_outbox"
            " where document_id = %s order by id",
            [doc],
        ).fetchall()

    def index_state(self, doc: str) -> str | None:
        row = self.conn.execute(
            "select index_state from document_versions where document_id = %s", [doc]
        ).fetchone()
        return row["index_state"] if row else None


@pytest.fixture
def world(database: str) -> Iterator[World]:
    with (
        connect_role(load_settings(), "postgres", database=database, row_factory=dict_row) as conn,
        conn.transaction(force_rollback=True),
    ):
        org, ws, owner = uuid4(), uuid4(), uuid4()
        conn.execute("insert into users (id, auth0_sub) values (%s, %s)", [owner, f"test|{owner}"])
        conn.execute(
            "insert into organizations (id, name, kind, status) values (%s, 'Org', 'legal', 'active')",
            [org],
        )
        conn.execute(
            "insert into workspaces (id, org_id, name, status) values (%s, %s, 'WS', 'active')",
            [ws, org],
        )
        conn.execute(
            "insert into memberships (user_id, org_id, workspace_id, role, status)"
            " values (%s, %s, %s, 'tenant', 'active')",
            [owner, org, ws],
        )
        docs: dict[str, list[str]] = {}
        for _ in range(3):
            did = uuid4()
            conn.execute(
                "insert into documents (id, org_id, workspace_id, owner_id, title_ct, filename_ct, file_type,"
                " size_bytes, sha256, object_key, visibility, tier, status, updated_at)"
                " values (%s, %s, %s, %s, '\\x00', '\\x00', 'txt', 1, 'x', 'k', 'private', 1, 'ready',"
                " now() - interval '1 hour')",
                [did, org, ws, owner],
            )
            conn.execute(
                "insert into document_versions (org_id, workspace_id, document_id, version, text_source,"
                " object_key) values (%s, %s, %s, 1, 'text_layer', 'k')",
                [org, ws, did],
            )
            chunks = []
            for ordinal in range(2):
                cid = uuid4()
                conn.execute(
                    "insert into chunks (id, org_id, workspace_id, document_id, owner_id, visibility, tier,"
                    " ordinal, kind, text_ct, text_sha256, token_count, embedding_model)"
                    " values (%s, %s, %s, %s, %s, 'private', 1, %s, 'paragraph', '\\x00', 'x', 1, 'test')",
                    [cid, org, ws, did, owner, ordinal],
                )
                chunks.append(str(cid))
            docs[str(did)] = chunks
        yield World(conn, str(org), str(ws), str(owner), docs)


def _payloads(raw: QdrantClient, collection: str, w: World, doc: str) -> list[dict[str, Any]]:
    ids = [point_id(c, 1) for c in w.docs[doc]]
    return [dict(p.payload or {}) for p in raw.retrieve(collection, ids=ids)]


def test_trigger_writes_outbox_rows_in_the_same_transaction(world: World) -> None:
    a, b, c = list(world.docs)
    conn = world.conn
    with conn.transaction(
        force_rollback=True
    ):  # the scope change and its outbox row commit or vanish together
        conn.execute("update documents set tier = 2 where id = %s", [a])
        assert [r["operation"] for r in world.outbox(a)] == ["upsert_payload"]
        assert world.index_state(a) == "stale"
    assert world.outbox(a) == []
    assert world.index_state(a) == "in_sync"

    conn.execute("update documents set notes = 'x' where id = %s", [a])  # not a scope field
    assert world.outbox(a) == []
    conn.execute("update documents set lifecycle = 'deleting' where id = %s", [b])
    assert [r["operation"] for r in world.outbox(b)] == ["delete_vectors"]
    assert world.index_state(b) == "stale"
    conn.execute("delete from documents where id = %s", [c])
    assert [r["operation"] for r in world.outbox(c)] == ["delete_vectors"]


def test_indexer_applies_payload_updates_and_deletes(
    world: World, qdrant: tuple[VectorWriter, QdrantClient]
) -> None:
    writer, raw = qdrant
    a, b, _ = list(world.docs)
    writer.upsert([world.point(d, ch) for d in (a, b) for ch in world.docs[d]])
    world.conn.execute("update documents set tier = 3 where id = %s", [a])
    world.conn.execute("delete from documents where id = %s", [b])

    assert Indexer(RoleDb(world.conn), writer).run_once() == 2

    assert {p["tier"] for p in _payloads(raw, writer.collection, world, a)} == {3}
    assert _payloads(raw, writer.collection, world, b) == []
    assert [r["state"] for r in world.outbox(a)] == ["done"]
    assert world.index_state(a) == "in_sync"


def test_indexer_retries_with_backoff_and_alerts_on_lag(
    world: World, qdrant: tuple[VectorWriter, QdrantClient]
) -> None:
    writer, _ = qdrant
    a = next(iter(world.docs))
    world.conn.execute(
        "insert into index_outbox (org_id, workspace_id, document_id, version, operation, created_at)"
        " values (%s, %s, %s, 1, 'reindex', now() - interval '2 minutes')",
        [world.org, world.ws, a],
    )
    indexer = Indexer(RoleDb(world.conn), writer)  # no re-upsert path: the row fails

    assert indexer.run_once() == 0
    row = world.outbox(a)[0]
    assert (row["state"], row["attempts"], row["deferred"]) == ("pending", 1, True)
    assert indexer.run_once() == 0  # not picked again before its next attempt
    assert world.outbox(a)[0]["attempts"] == 1
    alerts = world.conn.execute(
        "select count(*) as n from alerts where rule = 'outbox_lag' and workspace_id = %s",
        [world.ws],
    ).fetchone()
    assert alerts is not None and alerts["n"] == 1
    assert [backoff_seconds(n) for n in (1, 2, 3, 20)] == [2, 4, 8, 300]


def test_reconciler_fixes_scope_deletes_old_orphans_and_reupserts_missing(
    world: World, qdrant: tuple[VectorWriter, QdrantClient]
) -> None:
    writer, raw = qdrant
    a, b, c = list(world.docs)
    writer.upsert(
        [world.point(a, ch, tier=4) for ch in world.docs[a]]
    )  # payload wider than PostgreSQL
    writer.upsert([world.point(b, ch) for ch in world.docs[b]])  # in sync
    old, young = str(uuid4()), str(uuid4())  # chunks PostgreSQL does not have
    writer.upsert([world.point(b, old), world.point(b, young)])
    raw.set_payload(
        writer.collection,
        payload={"indexed_at": int(time.time()) - 25 * 3600},
        points=[point_id(old, 1)],
        wait=True,
    )
    reupserted: list[tuple[str, str, str, str]] = []

    def reupsert(org: str, ws: str, doc: str, owner: str) -> None:
        reupserted.append((org, ws, doc, owner))
        writer.upsert([world.point(doc, ch) for ch in world.docs[doc]])

    report = Reconciler(RoleDb(world.conn), writer, reupsert).run_workspace(world.org, world.ws)

    assert (report.payload_fixed, report.orphans, report.orphans_waiting, report.missing) == (
        1,
        1,
        1,
        1,
    )
    assert {p["tier"] for p in _payloads(raw, writer.collection, world, a)} == {1}
    left = {
        str(p.id)
        for p in raw.retrieve(writer.collection, ids=[point_id(old, 1), point_id(young, 1)])
    }
    assert left == {point_id(young, 1)}
    assert reupserted == [(world.org, world.ws, c, world.owner)]
    alerts = world.conn.execute(
        "select count(*) as n from alerts where rule = 'vector_scope_corrected' and workspace_id = %s",
        [world.ws],
    ).fetchone()
    assert alerts is not None and alerts["n"] == 1


def test_reconciler_leaves_documents_with_pending_outbox_rows_to_the_indexer(
    world: World, qdrant: tuple[VectorWriter, QdrantClient]
) -> None:
    writer, raw = qdrant
    a = next(iter(world.docs))
    writer.upsert([world.point(d, ch) for d in world.docs for ch in world.docs[d]])
    world.conn.execute("update documents set tier = 2 where id = %s", [a])

    report = Reconciler(RoleDb(world.conn), writer, lambda *_: None).run_workspace(
        world.org, world.ws
    )

    assert report.payload_fixed == 0
    assert {p["tier"] for p in _payloads(raw, writer.collection, world, a)} == {1}


def test_writer_refuses_unscoped_or_non_scope_changes(
    qdrant: tuple[VectorWriter, QdrantClient],
) -> None:
    writer, _ = qdrant
    org, ws, doc = str(uuid4()), str(uuid4()), str(UUID(int=1))
    with pytest.raises(ValueError, match="may change in place"):
        writer.update_payload(org, ws, doc, {"chunk_id": "x"})
    with pytest.raises(ValueError, match="document_id or point ids"):
        writer.delete_by_filter(org, ws)
    with pytest.raises(ValueError, match="org_id and workspace_id"):
        writer.delete_by_filter("", ws, document_id=doc)
