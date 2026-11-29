"""Generation reads the retrieval ledger and chunk text under the requester's RLS (R-31.2, R-31.4, R-31.5; §9.4).

The prompt is built from rows PostgreSQL returns to the requesting principal's scoped transaction, never from chunk
text handed over in memory:

* `load_ledger(scope, opener, query_id)` reads `retrieval_records` for a request (the policy
  `retrieval_records_own` follows `queries_own`: only the asker, in the asker's active workspace, sees a row) and
  re-reads each recorded chunk under the same RLS. Another user or workspace gets zero rows.
* `load_chunks(scope, opener, refs)` does the same for (alias, chunk ID, hash) references when the ledger row is not
  committed yet (the buffered MVP flow, which writes the ledger at release until task 11.x moves it to retrieval).

A recorded chunk that the scope can no longer read is dropped as `not_visible`; one whose current text hash differs
from the recorded hash is dropped as `changed` (the model is never shown text the ledger does not describe).
`identifiers` collects every global ID the rows carried (chunk, document, organization, workspace, request), which
`prompts.assert_alias_only` checks are absent from the assembled prompt.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from lmqa_models import citations
from lmqa_models.rag import Dropped, Source


class Conn(Protocol):
    def execute(self, query: Any, params: Any = None) -> Any: ...


class ChunkOpener(Protocol):
    """The part of lmqa_keys.FieldCipher generation uses to open sealed chunk text, section and title."""

    def open_chunk_row(self, conn: Any, row: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class LedgerRef:
    """One ledger entry as retrieval recorded it: request-local alias, global chunk ID, content hash."""

    alias: str
    chunk_id: str
    sha256: str
    rank: int
    score: float

    @staticmethod
    def of(sources: Sequence[Source]) -> list[LedgerRef]:
        return [
            LedgerRef(s.alias, s.chunk_id, s.sha256, i, s.score)
            for i, s in enumerate(sources, start=1)
        ]


@dataclass(frozen=True)
class LedgerChunks:
    sources: list[Source]  # rank order; alias from the ledger, text read under RLS now
    dropped: list[Dropped]  # not_visible | changed
    identifiers: frozenset[str]  # global IDs that must never appear in a prompt


# Chunk and document columns are left-joined so a ledger row whose chunk the scope cannot read is reported, not lost.
_CHUNK_COLUMNS = (
    "c.id, c.org_id, c.workspace_id, c.document_id, c.version, d.title_ct, d.page_count, c.section_ct, c.page_start,"
    " c.page_end, c.text_ct, c.text_sha256, c.token_count"
)
_JOIN = (
    " left join chunks c on c.id = r.chunk_id"
    " left join documents d on d.id = c.document_id and d.status = 'ready'"
)

LEDGER_SQL = (
    f"select r.alias, r.chunk_id as ledger_chunk_id, r.chunk_sha256 as ledger_sha256, r.rank, r.score,"  # noqa: S608 - constants
    f" {_CHUNK_COLUMNS} from retrieval_records r{_JOIN} where r.query_id = %s order by r.rank"
)

REFS_SQL = (
    f"select r.alias, r.chunk_id as ledger_chunk_id, r.chunk_sha256 as ledger_sha256, r.rank, r.score,"  # noqa: S608 - constants
    f" {_CHUNK_COLUMNS} from unnest(%s::text[], %s::uuid[], %s::text[], %s::int[], %s::float8[])"
    f" as r(alias, chunk_id, chunk_sha256, rank, score){_JOIN} order by r.rank"
)


def load_ledger(scope: Conn, opener: ChunkOpener, query_id: str) -> LedgerChunks:
    """The request's ledger and its chunk text as the scope's principal may read them now."""
    rows = scope.execute(LEDGER_SQL, [query_id]).fetchall()
    return _build(scope, opener, rows, {str(query_id)})


def load_chunks(scope: Conn, opener: ChunkOpener, refs: Sequence[LedgerRef]) -> LedgerChunks:
    """Chunk text for ledger references, re-read under the scope's RLS (nothing is taken from the caller but IDs)."""
    if not refs:
        return LedgerChunks([], [], frozenset())
    rows = scope.execute(
        REFS_SQL,
        [
            [r.alias for r in refs],
            [r.chunk_id for r in refs],
            [r.sha256 for r in refs],
            [r.rank for r in refs],
            [float(r.score) for r in refs],
        ],
    ).fetchall()
    return _build(scope, opener, rows, set())


def _build(
    scope: Conn, opener: ChunkOpener, rows: Sequence[Any], identifiers: set[str]
) -> LedgerChunks:
    sources: list[Source] = []
    dropped: list[Dropped] = []
    for raw in rows:
        r = dict(raw)
        alias = str(r["alias"])
        chunk_id = str(r["ledger_chunk_id"])
        score = float(r["score"])
        identifiers.add(chunk_id)
        if not citations.is_alias(alias):
            raise ValueError(f"ledger alias is not request-local: {alias!r}")
        if r["id"] is None or r["title_ct"] is None:
            dropped.append(Dropped(chunk_id, "not_visible", score))
            continue
        identifiers.update(str(r[k]) for k in ("document_id", "org_id", "workspace_id"))
        if r["text_sha256"] != r["ledger_sha256"]:
            dropped.append(Dropped(chunk_id, "changed", score))
            continue
        opened = opener.open_chunk_row(scope, r)
        text = str(opened["text"])
        if hashlib.sha256(text.encode()).hexdigest() != r["ledger_sha256"]:
            dropped.append(Dropped(chunk_id, "changed", score))
            continue
        sources.append(
            Source(
                chunk_id=chunk_id,
                document_id=str(r["document_id"]),
                document_title=str(opened.get("title") or ""),
                section=opened.get("section") or None,
                page_start=r["page_start"],
                page_end=r["page_end"],
                text=text,
                sha256=str(r["ledger_sha256"]),
                token_count=int(r["token_count"] or 0),
                score=score,
                alias=alias,
                paginated=r["page_count"] is not None,
            )
        )
    return LedgerChunks(sources, dropped, frozenset(identifiers))
