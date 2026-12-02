"""Background ingestion worker: parse -> chunk -> embed -> store -> audit (blueprint 11.1 steps 4 to 10).

Each passage is embedded with its document title and section path in front (contextual chunk headers), so a
passage that only says "within 30 days" is still found by a question about the agreement and section it belongs
to. Embeddings already computed for the same text and model in the same workspace are reused from
`embedding_cache` (keyed by org, workspace, model and text hash; DEV-04) instead of being computed again. The
embedding provider is the organization's (self-hosted unless it is configured for a third-party one; R-50).

A document becomes searchable only when all its chunks and vectors are written in one transaction, so a
failure never leaves a partial chunk set (step 8). Re-running a job replaces its chunks (idempotent, G4.7).
Jobs left `processing` by a restart are resumed at startup.

Chunk text and section are stored sealed with the document's key (text_ct, section_ct; lmqa_keys, R-51.3). The
full-text columns are computed from the plaintext in the insert and stored stripped of positions (0012).

With `malware_scan_ocr` on (task 9.6, `ingestion.lifecycle`), the job also walks `documents.lifecycle`: ClamAV scans
the file before the parser sees it (malware -> `quarantined`, bytes deleted; scanner unreachable -> the document
stays `scanning` and is retried), PDF active content is removed, pages without a text layer are OCR'd, and a page
below the OCR threshold makes its chunks quarantined (stored, never embedded, never in the full-text index) and
parks the document in `ocr_review` until `accept_ocr_review`. Otherwise the document goes `indexing` -> `indexed`;
with `qdrant_vectors` on, `indexed` is set by the production worker after the Qdrant upsert.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg

import lmqa_audit
from ingestion.chunker import build_chunks, count_tokens, sha256_text
from ingestion.lifecycle import (
    OcrOutcome,
    Scanner,
    advance,
    chunk_sources,
    clamav_scanner,
    run_ocr,
    screen,
)
from ingestion.ocr import DEFAULT_THRESHOLD, Recognizer
from ingestion.parsers import ParseError, parse
from ingestion.scan import ScanRefusedError
from lmqa_db import Claims, Database
from lmqa_keys import Field, FieldCipher
from lmqa_models.contracts import feature_enabled
from lmqa_objectstore import ObjectStore
from lmqa_vectorstore import EmbeddingError, EmbeddingRouter, vector_literal

log = logging.getLogger(__name__)
EMBED_BATCH = 50  # passages per embedding request, and per cache write


def embedding_input(title: str, section: str | None, text: str) -> str:
    """The text that is embedded for a passage: its document and section path, then the passage itself."""
    return "\n".join(x for x in (title, section, text) if x)


def _access(conn: psycopg.Connection[Any], doc: dict[str, Any]) -> dict[str, Any]:
    """Who may see the document. The title stays out of audit metadata (R-60.5). Named shares are a frozen
    MVP-only feature (DEV-21): `document_shares` is read only while `named_shares` is on."""
    rows = (
        conn.execute(
            "select user_id from document_shares where document_id = %s order by created_at",
            [doc["id"]],
        ).fetchall()
        if feature_enabled("named_shares")
        else []
    )
    return {
        "visibility": doc["visibility"],
        "shared_with": [str(r["user_id"]) for r in rows],
    }


# A quarantined chunk (low OCR confidence, R-42.3) gets no embedding and an empty full-text vector, so neither
# search path can return it.
CHUNK_INSERT = (
    "insert into chunks (id, org_id, workspace_id, document_id, owner_id, visibility, ordinal, kind,"
    " section_ct, page_start, page_end, char_start, char_end, clause_label, spans, overlap_tokens, text_ct,"
    " text_sha256, token_count, embedding, embedding_model, quarantined, ocr_confidence, tsv, tsv_simple)"
    " values (%(id)s, %(org_id)s, %(workspace_id)s, %(document_id)s, %(owner_id)s, %(visibility)s, %(ordinal)s,"
    " %(kind)s, %(section_ct)s, %(page_start)s, %(page_end)s, %(char_start)s, %(char_end)s, %(clause_label)s,"
    " %(spans)s::jsonb, %(overlap_tokens)s, %(text_ct)s, %(text_sha256)s, %(token_count)s,"
    " %(embedding)s::vector, %(embedding_model)s, %(quarantined)s, %(ocr_confidence)s,"
    " case when %(quarantined)s then ''::tsvector"
    " else strip(to_tsvector('english', coalesce(%(section)s, '') || ' ' || %(text)s)) end,"
    " case when %(quarantined)s then ''::tsvector"
    " else strip(to_tsvector('simple', coalesce(%(section)s, '') || ' ' || %(text)s)) end)"
)
# The same insert with the chunk's document version (task 23.5: a reviewed OCR page creates version n + 1, R-42.4).
CHUNK_INSERT_VERSIONED = (
    CHUNK_INSERT.replace(" tsv, tsv_simple)", " tsv, tsv_simple, version)", 1)[:-1]
    + ", %(version)s)"
)
MAX_CORRECTION_CHARS = 20_000
MALWARE_MESSAGE = "The file was rejected by the malware scan and deleted."
SCAN_UNAVAILABLE_MESSAGE = "The malware scan could not check the file. Upload it again later."


def _audit_token(value: str) -> str:
    """A scanner signature or PDF key as one audit-metadata token (R-60.5 refuses free text): `/Page/AA` becomes
    `Page.AA`, and any character outside the token alphabet becomes `_`."""
    token = re.sub(r"[^A-Za-z0-9_.:+-]", "_", value.strip().strip("/").replace("/", "."))[:120]
    return token if token[:1].isalnum() else f"x{token}"[:120]


_REINSERT = (
    "id", "org_id", "workspace_id", "document_id", "owner_id", "visibility", "ordinal", "kind", "section",
    "section_ct", "page_start", "page_end", "char_start", "char_end", "clause_label", "overlap_tokens",
    "text_ct", "text_sha256", "token_count", "ocr_confidence",
)  # fmt: skip


def _notes(pages_without_text: list[int], outcome: OcrOutcome) -> str | None:
    """The uploader-facing note: pages that are still unsearchable, and pages held for OCR review."""
    parts: list[str] = []
    if pages_without_text:
        listed = ", ".join(str(n) for n in pages_without_text[:20])
        more = "…" if len(pages_without_text) > 20 else ""
        why = (
            f"OCR unavailable: {outcome.unavailable}"
            if outcome.unavailable
            else "OCR is a later stage"
        )
        parts.append(
            f"{len(pages_without_text)} page(s) have no text layer and are not searchable ({why}): {listed}{more}"
        )
    if held := outcome.quarantined_pages:
        parts.append(
            f"{len(held)} page(s) were read by OCR with low confidence and wait for review: "
            + ", ".join(str(n) for n in held[:20])
        )
    return " ".join(parts) or None


class Ingestor:
    def __init__(  # noqa: PLR0913 - the pipeline's collaborators, passed explicitly
        self,
        db: Database,
        store: ObjectStore,
        embedder: EmbeddingRouter,
        keys: FieldCipher,
        *,
        workers: int = 2,
        scanner: Scanner | None = None,
        recognize: Recognizer | None = None,
        ocr_threshold: float = DEFAULT_THRESHOLD,
        screening: bool | None = None,
    ) -> None:
        self._db = db
        self._store = store
        self._embedder = embedder
        self._keys = keys
        # workers=0: no thread pool; jobs run in the Procrastinate worker (`ingest_queue`, task 9.4) via run_job.
        self._pool = (
            ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ingest")
            if workers > 0
            else None
        )
        self._scanner = scanner
        self._recognize = recognize
        self._ocr_threshold = ocr_threshold
        self._screening = screening  # None: follow the `malware_scan_ocr` flag at run time

    @property
    def screening(self) -> bool:
        return feature_enabled("malware_scan_ocr") if self._screening is None else self._screening

    def submit(self, doc_id: str) -> None:
        if self._pool is None:
            raise RuntimeError(
                "the ingestion thread pool is off: jobs go through the Procrastinate queue"
            )
        self._pool.submit(self.run_safely, str(doc_id))

    def resume_pending(self) -> int:
        if self._pool is None:
            return 0  # the queue keeps and retries its own jobs
        # Cross-workspace by nature: only the ids, through the narrow definer helper (17_ingestion.sql).
        with self._db.as_service("ingestion", Claims(actor="ingestion:worker")) as conn:
            rows = conn.execute("select id from app_ingest_pending() as id").fetchall()
        for row in rows:
            self.submit(str(row["id"]))
        return len(rows)

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    def run_safely(self, doc_id: str) -> None:
        try:
            self.run(doc_id)
        except ScanRefusedError as exc:
            # Fail closed (R-41.3): the scanner could not give a clean answer, so nothing is parsed or indexed.
            # The document stays `scanning` and is scanned again on the next resume (or Procrastinate retry).
            log.warning("scan of %s refused (%s); left in scanning", doc_id, exc.reason)
        except Exception as exc:
            self._settle(doc_id, exc)

    def run_job(self, doc_id: str, *, final: bool) -> None:
        """One Procrastinate attempt (task 9.4). A parse error is permanent: the document is marked failed and the
        job ends. Any other error is re-raised so the queue retries it, except on the final attempt, where the
        document is marked failed instead of staying `processing` (or `scanning`) for ever."""
        try:
            self.run(doc_id)
        except ParseError as exc:
            self._settle(doc_id, exc)
        except Exception as exc:
            if not final:
                log.warning("ingestion of %s failed (%s); retried", doc_id, type(exc).__name__)
                raise
            self._settle(doc_id, exc)

    def _settle(self, doc_id: str, exc: Exception) -> None:
        """Mark the document failed with the uploader-facing message for `exc`."""
        if isinstance(exc, ScanRefusedError):
            log.warning("scan of %s refused (%s) on the last attempt", doc_id, exc.reason)
            self._fail(doc_id, SCAN_UNAVAILABLE_MESSAGE, reason="scan_unavailable")
        elif isinstance(exc, ParseError):
            self._fail(doc_id, str(exc), reason="parse")
        elif isinstance(exc, EmbeddingError):
            self._fail(doc_id, f"Indexing failed: {exc}", reason="embedding")
        else:
            log.error("ingestion of %s failed", doc_id, exc_info=exc)
            self._fail(doc_id, "Unexpected error while processing the document.", reason="internal")

    def _uploader(self, doc_id: str) -> Claims | None:
        """The job acts as the uploader (the policies admit nothing else); None once the document left processing."""
        with self._db.as_service("ingestion", Claims(actor="ingestion:worker")) as conn:
            row = conn.execute("select app_ingest_principal(%s) as owner", [doc_id]).fetchone()
        return Claims(user_id=row["owner"]) if row and row["owner"] else None

    def run(self, doc_id: str) -> None:  # noqa: C901, PLR0912, PLR0915 - one linear flow; splitting it is a DEV-33 follow-up
        claims = self._uploader(doc_id)
        if claims is None:
            return
        with self._db.as_service("ingestion", claims) as conn:
            doc = conn.execute("select * from documents where id = %s", [doc_id]).fetchone()
            if (
                doc is None
                or doc["status"] != "processing"
                or doc["lifecycle"] in ("ocr_review", "uploading")
            ):
                return  # gone, finished, waiting for OCR review, or a presigned upload not yet completed (9.3)
            doc["title"] = (
                self._keys.open(
                    conn,
                    Field.document("document.title", doc["org_id"], doc["workspace_id"], doc["id"]),
                    doc["title_ct"],
                )
                or ""
            )
        data = self._store.get(doc["object_key"])
        screening = self.screening
        outcome = OcrOutcome()
        if screening:
            data = self._screen(doc, claims, data)
            if data is None:
                return  # quarantined
        else:  # `malware_scan_ocr` off: a completed presigned upload (9.3) moves on unscanned, as in the MVP
            with self._db.as_service("ingestion", claims) as conn:
                advance(conn, doc_id, "scanning", "parsing")
        parsed = parse(doc["file_type"], data, ocr=screening)
        if screening:
            outcome = run_ocr(
                parsed,
                data,
                doc["file_type"],
                threshold=self._ocr_threshold,
                recognize=self._recognize,
            )
        chunks, structure = build_chunks(parsed.blocks)
        if not chunks:
            raise ParseError("No text found in the file.")
        sources = chunk_sources(chunks, outcome)
        review = any(s.quarantined for s in sources)
        self._store.promote(
            doc["object_key"]
        )  # parsed: encrypt into the final prefix (R-52.2; no-op on disk)
        embed_at = [i for i, s in enumerate(sources) if not s.quarantined]
        inputs = [
            embedding_input(doc["title"], chunks[i].section, chunks[i].text) for i in embed_at
        ]
        model: str | None = None
        reused = 0
        vectors: list[list[float] | None] = [None] * len(chunks)
        if inputs:
            model, fresh, reused = self._embed_cached(
                claims, str(doc["org_id"]), str(doc["workspace_id"]), inputs
            )
            for i, v in zip(embed_at, fresh, strict=True):
                vectors[i] = v
        notes = _notes(parsed.pages_without_text, outcome)
        with self._db.as_service("ingestion", claims) as conn:
            current = conn.execute(
                "select status from documents where id = %s for update", [doc_id]
            ).fetchone()
            if current is None or current["status"] != "processing":
                return  # deleted while we worked
            conn.execute("delete from chunks where document_id = %s", [doc_id])
            # Normally created at upload; idempotent, so a document from another path gets its key here.
            self._keys.new_document(conn, doc["org_id"], doc["workspace_id"], doc["id"])
            rows = []
            for c, v, src in zip(chunks, vectors, sources, strict=True):
                chunk_id = str(uuid.uuid4())
                scope = (doc["org_id"], doc["workspace_id"], doc["id"], chunk_id, 1)
                rows.append(
                    {
                        "id": chunk_id,
                        "org_id": doc["org_id"],
                        "workspace_id": doc["workspace_id"],
                        "document_id": doc["id"],
                        "owner_id": doc["owner_id"],
                        "visibility": doc["visibility"],
                        "ordinal": c.ordinal,
                        "kind": c.kind,
                        "section": c.section,
                        "section_ct": self._keys.seal(
                            conn, Field.chunk("chunk.section", *scope), c.section
                        ),
                        "page_start": c.page_start,
                        "page_end": c.page_end,
                        "char_start": c.char_start,
                        "char_end": c.char_end,
                        "clause_label": c.clause_no,
                        "spans": json.dumps(c.spans_json()),
                        "overlap_tokens": c.overlap_tokens,
                        "text": c.text,
                        "text_ct": self._keys.seal(conn, Field.chunk("chunk.text", *scope), c.text),
                        "text_sha256": c.sha256,
                        "token_count": c.token_count,
                        "embedding": vector_literal(v) if v is not None else None,
                        "embedding_model": model if v is not None else None,
                        "quarantined": src.quarantined,
                        "ocr_confidence": src.ocr_confidence,
                    }
                )
            with conn.cursor() as cur:
                cur.executemany(CHUNK_INSERT, rows)
            ocr = {
                "ocr_pages": sorted(outcome.pages),
                "quarantined_pages": outcome.quarantined_pages,
                "ocr_min_confidence": outcome.min_confidence,
            }
            if review:
                # R-42.3: the document waits for its owner; status stays `processing`, so nothing of it is
                # searchable (retrieval reads only `ready` documents) and quarantined chunks have no embedding.
                advance(conn, doc_id, "parsing", "ocr_review")
                conn.execute(
                    "update documents set error = null, notes = %s, page_count = %s, chunk_count = %s,"
                    " structure = %s, updated_at = now() where id = %s",
                    [notes, parsed.page_count, len(chunks), structure, doc_id],
                )
                lmqa_audit.append(
                    conn,
                    org_id=doc["org_id"],
                    workspace_id=doc["workspace_id"],
                    actor_id=doc["owner_id"],
                    action="document.ocr_review",
                    target_type="document",
                    target_id=doc_id,
                    payload={
                        "chunks": len(chunks),
                        "quarantined_chunks": sum(s.quarantined for s in sources),
                        **ocr,
                    },
                )
                log.info(
                    "document %s needs OCR review: pages %s", doc_id, outcome.quarantined_pages
                )
                return
            advance(conn, doc_id, "parsing", "indexing")
            conn.execute(
                "update documents set status = 'ready', error = null, notes = %s, page_count = %s,"
                " chunk_count = %s, structure = %s, updated_at = now() where id = %s",
                [notes, parsed.page_count, len(chunks), structure, doc_id],
            )
            if not feature_enabled("qdrant_vectors"):
                advance(conn, doc_id, "indexing", "indexed")  # else after the Qdrant upsert
            lmqa_audit.append(
                conn,
                org_id=doc["org_id"],
                workspace_id=doc["workspace_id"],
                actor_id=doc["owner_id"],
                action="document.indexed",
                target_type="document",
                target_id=doc_id,
                payload={
                    "chunks": len(chunks),
                    "structure": structure,
                    "pages": parsed.page_count,
                    "embedding_model": model,
                    **(ocr if screening else {}),
                    **_access(conn, doc),
                },
            )
        log.info(
            "indexed document %s: %d chunks (%s) with %s, %d embeddings reused",
            doc_id,
            len(chunks),
            structure,
            model,
            reused,
        )

    def _screen(self, doc: dict[str, Any], claims: Claims, data: bytes) -> bytes | None:
        """ClamAV, then PDF active-content removal, then `scanning -> parsing`. None when the file was quarantined.

        A ScanRefusedError other than `malware_detected` propagates: the document stays `scanning` (fail closed)."""
        doc_id = str(doc["id"])
        try:
            screened = screen(data, doc["file_type"], self._scanner or clamav_scanner())
        except ScanRefusedError as exc:
            if exc.reason != "malware_detected":
                raise
            self._quarantine(doc, claims, exc.detail)
            return None
        if screened.removed:
            self._store.put(doc["object_key"], screened.data)
        with self._db.as_service("ingestion", claims) as conn:
            advance(conn, doc_id, "scanning", "parsing")
            if screened.removed:
                lmqa_audit.append(
                    conn,
                    org_id=doc["org_id"],
                    workspace_id=doc["workspace_id"],
                    actor_id=doc["owner_id"],
                    action="document.sanitized",
                    target_type="document",
                    target_id=doc_id,
                    payload={"removed": [_audit_token(k) for k in screened.removed]},
                )
        return screened.data

    def _quarantine(self, doc: dict[str, Any], claims: Claims, signature: str) -> None:
        """Malware (R-41.3): `scanning -> quarantined`, status `failed`, and the stored bytes are deleted."""
        doc_id = str(doc["id"])
        with self._db.as_service("ingestion", claims) as conn:
            advance(conn, doc_id, "scanning", "quarantined")
            conn.execute(
                "update documents set status = 'failed', error = %s, updated_at = now()"
                " where id = %s and status = 'processing'",
                [MALWARE_MESSAGE, doc_id],
            )
            lmqa_audit.append(
                conn,
                org_id=doc["org_id"],
                workspace_id=doc["workspace_id"],
                actor_id=doc["owner_id"],
                action="document.quarantined",
                target_type="document",
                target_id=doc_id,
                payload={"reason": "malware_detected", "signature": _audit_token(signature)},
            )
        self._store.delete(doc["object_key"])
        log.warning("document %s quarantined: %s", doc_id, signature)

    def accept_ocr_review(  # noqa: C901, PLR0912 - one linear flow, like `run`
        self, doc_id: str, reviewer_id: str, corrections: dict[str, str] | None = None
    ) -> int:
        """The owner or an admin reviewed the quarantined pages (`ocr_review -> indexing -> indexed`, R-42.3).

        The caller has already checked that `reviewer_id` may review this document. Without `corrections` the OCR
        text is accepted as it is: the quarantined chunks are embedded and written back with their full-text
        vectors. With `corrections` (quarantined chunk ID -> corrected text) the reviewed chunks become document
        version n + 1 with `text_source = human_corrected` (R-42.4, task 23.5): new chunk rows sealed for that
        version, with the page range, character offsets and spans of the chunk they replace. Returns how many
        chunks were released. Raises ValueError when a correction names a chunk that is not quarantined."""
        claims = self._uploader(doc_id)
        if claims is None:
            return 0
        with self._db.as_service("ingestion", claims) as conn:
            doc = conn.execute("select * from documents where id = %s", [doc_id]).fetchone()
            if doc is None or doc["lifecycle"] != "ocr_review":
                return 0
            title = (
                self._keys.open(
                    conn,
                    Field.document("document.title", doc["org_id"], doc["workspace_id"], doc["id"]),
                    doc["title_ct"],
                )
                or ""
            )
            held = [
                dict(r)
                for r in conn.execute(
                    "select * from chunks where document_id = %s and quarantined order by ordinal",
                    [doc_id],
                ).fetchall()
            ]
            for r in held:
                scope = (
                    doc["org_id"],
                    doc["workspace_id"],
                    doc["id"],
                    str(r["id"]),
                    int(r["version"] or 1),
                )
                r["text"] = self._keys.open(conn, Field.chunk("chunk.text", *scope), r["text_ct"])
                r["section"] = self._keys.open(
                    conn, Field.chunk("chunk.section", *scope), r["section_ct"]
                )
        corrections = {str(k): v for k, v in (corrections or {}).items()}
        if unknown := set(corrections) - {str(r["id"]) for r in held}:
            raise ValueError(f"{len(unknown)} correction(s) name no quarantined chunk")
        for r in held:
            if (text := corrections.get(str(r["id"]))) is not None:
                r["text"] = text
        new_version = int(doc["current_version"] or 1) + 1 if corrections else None
        model: str | None = None
        vectors: list[list[float]] = []
        if held:
            model, vectors, _ = self._embed_cached(
                claims,
                str(doc["org_id"]),
                str(doc["workspace_id"]),
                [embedding_input(title, r["section"], r["text"] or "") for r in held],
            )
        with self._db.as_service("ingestion", claims) as conn:
            if not advance(conn, doc_id, "ocr_review", "indexing"):
                return 0  # reviewed or deleted concurrently
            rows = []
            for r, v in zip(held, vectors, strict=True):
                conn.execute("delete from chunks where id = %s", [r["id"]])
                row = {
                    **{k: r[k] for k in _REINSERT},
                    "spans": json.dumps(r["spans"]) if r["spans"] is not None else None,
                    "text": r["text"] or "",
                    "embedding": vector_literal(v),
                    "embedding_model": model,
                    "quarantined": False,
                    "version": int(r["version"] or 1),
                }
                if new_version is not None:
                    # A new chunk row of version n + 1 (chunks never change, R-43.2): new ID, text sealed for that
                    # version, offsets, pages and spans copied from the quarantined chunk it replaces.
                    chunk_id = str(uuid.uuid4())
                    scope = (doc["org_id"], doc["workspace_id"], doc["id"], chunk_id, new_version)
                    row.update(
                        {
                            "id": chunk_id,
                            "version": new_version,
                            "section_ct": self._keys.seal(
                                conn, Field.chunk("chunk.section", *scope), r["section"]
                            ),
                            "text_ct": self._keys.seal(
                                conn, Field.chunk("chunk.text", *scope), r["text"] or ""
                            ),
                            "text_sha256": sha256_text(r["text"] or ""),
                            "token_count": count_tokens(r["text"] or ""),
                        }
                    )
                rows.append(row)
            if rows:
                with conn.cursor() as cur:
                    cur.executemany(CHUNK_INSERT_VERSIONED, rows)
            if new_version is not None:
                conn.execute(
                    "insert into document_versions (org_id, workspace_id, document_id, version, text_source,"
                    " object_key, ocr_min_confidence) values (%s, %s, %s, %s, 'human_corrected', %s, %s)",
                    [
                        doc["org_id"],
                        doc["workspace_id"],
                        doc_id,
                        new_version,
                        doc["object_key"],
                        min(
                            (r["ocr_confidence"] for r in held if r["ocr_confidence"] is not None),
                            default=None,
                        ),
                    ],
                )
                conn.execute(
                    "update documents set current_version = %s where id = %s", [new_version, doc_id]
                )
            conn.execute(
                "update documents set status = 'ready', updated_at = now() where id = %s", [doc_id]
            )
            if not feature_enabled("qdrant_vectors"):
                advance(conn, doc_id, "indexing", "indexed")
            lmqa_audit.append(
                conn,
                org_id=doc["org_id"],
                workspace_id=doc["workspace_id"],
                actor_id=reviewer_id,
                action="document.ocr_reviewed",
                target_type="document",
                target_id=doc_id,
                payload={
                    "released_chunks": len(rows),
                    "corrected_chunks": len(corrections),
                    "version": new_version or int(doc["current_version"] or 1),
                    "text_source": "human_corrected" if new_version is not None else "ocr",
                    "embedding_model": model,
                },
            )
        return len(rows)

    def _embed_cached(
        self, claims: Claims, org_id: str, workspace_id: str, inputs: list[str]
    ) -> tuple[str, list[list[float]], int]:
        """(model, vectors, reused) for `inputs`, all from one embedding model.

        Models are tried in preference order. Vectors already in `embedding_cache` are reused; new ones are written
        to the cache batch by batch as they arrive, so quota spent on a document is never lost, even if the model's
        daily quota runs out halfway and the document moves to the next model."""
        hashes = [sha256_text(t) for t in inputs]
        texts = dict(zip(hashes, inputs, strict=True))
        embedder = self._embedder.for_org(org_id)
        models = embedder.available() or embedder.models
        last: EmbeddingError | None = None
        for model in models:
            with self._db.as_service("ingestion", claims) as conn:
                rows = conn.execute(
                    "select text_sha256, embedding::text as v from embedding_cache"
                    " where org_id = %s and workspace_id = %s and model = %s and text_sha256 = any(%s)",
                    [org_id, workspace_id, model, list(texts)],
                ).fetchall()
            vectors = {r["text_sha256"]: [float(x) for x in json.loads(r["v"])] for r in rows}
            reused = len(vectors)
            todo = [h for h in texts if h not in vectors]
            try:
                for start in range(0, len(todo), EMBED_BATCH):
                    batch = todo[start : start + EMBED_BATCH]
                    fresh = embedder.embed_documents([texts[h] for h in batch], model)
                    with (
                        self._db.as_service("ingestion", claims) as conn,
                        conn.cursor() as cur,
                    ):
                        cur.executemany(
                            "insert into embedding_cache"
                            " (org_id, workspace_id, model, text_sha256, embedding)"
                            " values (%s, %s, %s, %s, %s::vector) on conflict do nothing",
                            [
                                (org_id, workspace_id, model, h, vector_literal(v))
                                for h, v in zip(batch, fresh, strict=True)
                            ],
                        )
                    vectors.update(zip(batch, fresh, strict=True))
            except EmbeddingError as exc:
                last = exc
                if len(models) > 1:
                    log.warning(
                        "embedding with %s failed (%s); trying the next embedding model", model, exc
                    )
                embedder.mark_down(model)
                continue
            return model, [vectors[h] for h in hashes], reused
        raise last or EmbeddingError("no embedding model is configured")

    def _fail(self, doc_id: str, message: str, *, reason: str) -> None:
        claims = self._uploader(doc_id)
        if claims is None:
            return
        with self._db.as_service("ingestion", claims) as conn:
            # The lifecycle takes its declared failure exit from scanning, parsing or indexing; any other state
            # (an MVP row created as `indexed`) keeps its lifecycle and only the status fails.
            doc = conn.execute(
                "update documents set status = 'failed', error = %s, updated_at = now(),"
                " lifecycle = case when lifecycle in ('scanning', 'parsing', 'indexing') then 'failed'"
                " else lifecycle end"
                " where id = %s and status = 'processing'"
                " returning id, org_id, workspace_id, owner_id, visibility",
                [message[:500], doc_id],
            ).fetchone()
            if doc:
                lmqa_audit.append(
                    conn,
                    org_id=doc["org_id"],
                    workspace_id=doc["workspace_id"],
                    actor_id=doc["owner_id"],
                    action="document.failed",
                    target_type="document",
                    target_id=doc_id,
                    payload={"reason": reason, **_access(conn, doc)},
                )
