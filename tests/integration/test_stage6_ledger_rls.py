"""Task 13.3: generation reads the retrieval ledger and chunk text under the requester's RLS (R-31.2, R-31.4).

Core cases only (Property 22 is task 13.4): the asker loads their request's ledger with text opened under RLS and
the assembled prompt carries aliases only; another user in the same workspace and a member of another workspace
load zero rows; a recorded hash that no longer matches drops the chunk as `changed`.

Real dependencies: PostgreSQL and OpenBao in local key mode. Rows are written by the superuser inside a transaction
that is always rolled back; reads switch to `lmqa_app` with `SET LOCAL ROLE`, so FORCE RLS decides every row.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from generation.ledger import LedgerChunks, LedgerRef, load_chunks, load_ledger
from generation.prompts import answer_user_prompt, assert_alias_only
from lmqa_db import connect_role
from lmqa_db.migrate import drop_database, migrate
from lmqa_keys import Field, FieldCipher, KeyRing, OpenBaoProvider
from lmqa_models.infra import InfraConfigError
from lmqa_models.settings import load_settings

pytestmark = [pytest.mark.stage6, pytest.mark.integration]

TEXT = "Either party may terminate this Agreement upon thirty (30) days' prior written notice."
SHA = hashlib.sha256(TEXT.encode()).hexdigest()


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    existing = os.environ.get("LMQA_TEST_DATABASE")
    if existing:
        yield existing
        return
    cfg = load_settings()
    name = f"lmqa_scratch_ledger_{os.getpid()}"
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


@dataclass
class World:
    conn: psycopg.Connection[Any]
    cipher: FieldCipher
    org: UUID
    ws: UUID
    query: UUID
    chunk: UUID
    doc: UUID
    asker: UUID
    colleague: UUID  # same workspace, other user
    outsider: UUID  # other workspace

    def load(self, who: UUID) -> LedgerChunks:
        return self._as(who, lambda: load_ledger(self.conn, self.cipher, str(self.query)))

    def refs(self, who: UUID, refs: list[LedgerRef]) -> LedgerChunks:
        return self._as(who, lambda: load_chunks(self.conn, self.cipher, refs))

    def _as(self, who: UUID, fn: Any) -> LedgerChunks:
        self.conn.execute("set local role lmqa_app")
        try:
            self.conn.execute("select set_config('app.user_id', %s, true)", [str(who)])
            return fn()
        finally:
            self.conn.execute("reset role")


@pytest.fixture
def world(database: str, provider: OpenBaoProvider) -> Iterator[World]:
    ring = KeyRing(provider)
    cipher = FieldCipher(ring)
    org, ws, other_ws = uuid4(), uuid4(), uuid4()
    asker, colleague, outsider = uuid4(), uuid4(), uuid4()
    doc, chunk, query = uuid4(), uuid4(), uuid4()
    with (
        connect_role(load_settings(), "postgres", database=database, row_factory=dict_row) as conn,
        conn.transaction(force_rollback=True),
    ):
        conn.execute(
            "insert into organizations (id, name, kind, status) values (%s, 'Ledger org', 'legal', 'active')",
            [org],
        )
        for w in (ws, other_ws):
            conn.execute(
                "insert into workspaces (id, org_id, name, status) values (%s, %s, %s, 'active')",
                [w, org, f"Ledger {w}"],
            )
            ring.ensure_workspace_key(conn, org, w)
        for u, w in ((asker, ws), (colleague, ws), (outsider, other_ws)):
            conn.execute("insert into users (id, auth0_sub) values (%s, %s)", [u, f"test|{u}"])
            conn.execute(
                "insert into memberships (user_id, org_id, workspace_id, role, status)"
                " values (%s, %s, %s, 'tenant', 'active')",
                [u, org, w],
            )
        cipher.new_document(conn, org, ws, doc)
        title = cipher.seal(
            conn, Field.document("document.title", org, ws, doc), "Services Agreement"
        )
        conn.execute(
            "insert into documents (id, org_id, workspace_id, owner_id, title_ct, filename_ct, file_type,"
            " size_bytes, sha256, object_key, visibility, tier, status)"
            " values (%s, %s, %s, %s, %s, '\\x00', 'txt', 1, 'x', 'k', 'private', 1, 'ready')",
            [doc, org, ws, asker, title],
        )
        args = (org, ws, doc, chunk, 1)
        conn.execute(
            "insert into chunks (id, org_id, workspace_id, document_id, owner_id, visibility, tier, ordinal,"
            " kind, text_ct, section_ct, text_sha256, token_count, page_start, page_end)"
            " values (%s, %s, %s, %s, %s, 'private', 1, 0, 'paragraph', %s, %s, %s, 20, 4, 4)",
            [
                chunk,
                org,
                ws,
                doc,
                asker,
                cipher.seal(conn, Field.chunk("chunk.text", *args), TEXT),
                cipher.seal(conn, Field.chunk("chunk.section", *args), "Section 9.2 Termination"),
                SHA,
            ],
        )
        conn.execute(
            "insert into queries (id, org_id, workspace_id, user_id, question_ct, outcome, result_ct)"
            " values (%s, %s, %s, %s, '\\x00', 'refused', '\\x00')",
            [query, org, ws, asker],
        )
        conn.execute(
            "insert into retrieval_records (query_id, alias, chunk_id, chunk_sha256, rank, score)"
            " values (%s, 'chunk_1', %s, %s, 1, 0.9)",
            [query, chunk, SHA],
        )
        yield World(conn, cipher, org, ws, query, chunk, doc, asker, colleague, outsider)
    provider.destroy_now(f"lmqa-org-{org}")


def test_asker_loads_ledger_and_prompt_has_aliases_only(world: World) -> None:
    loaded = world.load(world.asker)
    assert [(s.alias, s.chunk_id, s.text) for s in loaded.sources] == [
        ("chunk_1", str(world.chunk), TEXT)
    ]
    assert loaded.sources[0].document_title == "Services Agreement" and loaded.dropped == []
    assert {str(world.org), str(world.ws), str(world.doc), str(world.chunk), str(world.query)} <= (
        loaded.identifiers
    )
    prompt = answer_user_prompt("How can the agreement be terminated?", loaded.sources)
    assert '<chunk alias="chunk_1" doc="Services Agreement" page="4"' in prompt
    assert_alias_only(prompt, loaded.sources, loaded.identifiers | {str(world.asker)})


def test_other_user_and_other_workspace_read_zero_ledger_rows(world: World) -> None:
    for who in (world.colleague, world.outsider):
        loaded = world.load(who)
        assert loaded.sources == [] and loaded.dropped == []


def test_chunk_refs_are_reread_under_rls(world: World) -> None:
    ref = LedgerRef("chunk_1", str(world.chunk), SHA, 1, 0.9)
    assert [s.text for s in world.refs(world.asker, [ref]).sources] == [TEXT]
    outsider = world.refs(world.outsider, [ref])
    assert outsider.sources == [] and [d.reason for d in outsider.dropped] == ["not_visible"]
    stale = world.refs(world.asker, [LedgerRef("chunk_1", str(world.chunk), "0" * 64, 1, 0.9)])
    assert stale.sources == [] and [d.reason for d in stale.dropped] == ["changed"]
