"""Citation side panel: one request-local alias resolved through the ledger (task 23.6; §15.7; R-6.5, R-43.3, R-43.4,
R-81.1).

`GET /v1/citations/{request_id}/{alias}` reads, in the asker's own RLS transaction (`Database.scoped`):

1. the query row (policy `queries_own`: only the asker, in their active workspace; anyone else gets 404);
2. the ledger row `retrieval_records(query_id, alias)`; `alias` is the request-local `chunk_N`, or the answer's
   citation number `N`, which is mapped to its ledger alias through the stored answer;
3. the chunk and its document, re-read under RLS now (R-43.4): a permission change after the answer (grant removed,
   wall created, document deleted) applies, and the panel gets `available: false` with no title, text or span. A
   chunk whose text no longer matches the ledger hash is `changed`, never shown.

An available citation carries the document title and version, page range, section path or clause label, the chunk
text and the highlighted spans the validator recorded (character offsets into the chunk text). The asker could
already read every one of these under RLS; nothing comes from the request except the two IDs.
"""

from __future__ import annotations

import uuid
from typing import Any, Protocol

from lmqa_db import Database
from lmqa_models import citations
from lmqa_models.errors import NotFound
from lmqa_models.principal import Principal

CHUNK_SQL = (
    "select c.id, c.org_id, c.workspace_id, c.document_id, c.version, c.page_start, c.page_end, c.section_ct,"
    " c.text_ct, c.text_sha256, c.heading_path, c.clause_label, c.spans, d.title_ct, d.current_version"
    " from chunks c join documents d on d.id = c.document_id and d.status = 'ready' where c.id = %s"
)


class CitationOpener(Protocol):
    """The parts of lmqa_keys.FieldCipher the panel uses, wrapped by the composition root (retrieval imports no key
    provider, blueprint 18)."""

    def open_chunk_row(self, conn: Any, row: dict[str, Any]) -> dict[str, Any]: ...

    def open_query_result(self, conn: Any, row: dict[str, Any]) -> dict[str, Any]: ...


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise NotFound("Not found") from None


class CitationResolver:
    def __init__(self, db: Database, keys: CitationOpener) -> None:
        self._db = db
        self._keys = keys

    def resolve(self, p: Principal, request_id: str, alias: str) -> dict[str, Any]:
        qid = _uuid(request_id)
        if not (citations.is_alias(alias) or (alias.isdigit() and 0 < int(alias) < 10_000)):
            raise NotFound("Not found")
        with self._db.scoped(p.user_id) as scope:
            query = scope.execute(
                "select id, org_id, workspace_id, result_ct from queries where id = %s", [qid]
            ).fetchone()
            if query is None:
                raise NotFound("Not found")
            result = self._keys.open_query_result(scope, dict(query)) or {}
            stored = list(result.get("citations") or [])
            if citations.is_alias(alias):
                record = scope.execute(
                    "select alias, chunk_id, chunk_sha256 from retrieval_records where query_id = %s and alias = %s",
                    [qid, alias],
                ).fetchone()
            else:
                cited = next((c for c in stored if str(c.get("n")) == alias), None)
                record = (
                    None
                    if cited is None
                    else scope.execute(
                        "select alias, chunk_id, chunk_sha256 from retrieval_records"
                        " where query_id = %s and chunk_id = %s order by rank limit 1",
                        [qid, cited["chunk_id"]],
                    ).fetchone()
                )
            if record is None:
                raise NotFound("Not found")
            chunk_id = str(record["chunk_id"])
            number = next((c.get("n") for c in stored if str(c.get("chunk_id")) == chunk_id), None)
            base = {"request_id": qid, "alias": record["alias"], "n": number}
            row = scope.execute(CHUNK_SQL, [chunk_id]).fetchone()
            if row is None:
                return {**base, "available": False, "reason": "not_visible"}
            if row["text_sha256"] != record["chunk_sha256"]:
                return {**base, "available": False, "reason": "changed"}
            opened = self._keys.open_chunk_row(scope, dict(row))
        highlights = next(
            (c.get("highlights") or [] for c in stored if str(c.get("chunk_id")) == chunk_id), []
        )
        return {
            **base,
            "available": True,
            "document_id": str(opened["document_id"]),
            "title": opened.get("title"),
            "version": int(opened.get("version") or 1),
            "current_version": int(opened.get("current_version") or 1),
            "page_start": opened.get("page_start"),
            "page_end": opened.get("page_end"),
            "section": opened.get("section"),
            "heading_path": list(opened.get("heading_path") or []),
            "clause": opened.get("clause_label"),
            "text": opened.get("text"),
            "highlights": [list(h) for h in highlights],
            "spans": opened.get("spans") or [],
        }
