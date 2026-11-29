"""Production ingestion: queue, worker steps, indexer, reconciler and crypto-erase (blueprint 9.3, 10.5, 10.6, 11.1,
12, G4.1 to G4.12). Entry points (each its own process in production, D18):

    python -m ingestion.production worker      Procrastinate worker on a direct connection (LISTEN/NOTIFY)
    python -m ingestion.production indexer     applies index_outbox to Qdrant (payload updates and deletes)
    python -m ingestion.production reconciler  compares PostgreSQL and Qdrant per workspace and repairs drift

Jobs are deferred with Procrastinate's SQL function inside the same transaction as the document row (G0.13), so a
job never exists without its document. Fair share: each workspace has N lock slots `ws:{id}:slot:{k}` (N = its
concurrency cap), so one workspace's 500-page uploads cannot starve another's (G4.8). The job carries a signed
envelope (lmqa_auth.sign_envelope); the worker verifies it, then re-reads the document, owner and workspace from
PostgreSQL and aborts if any is gone or changed (`pv` mismatch, G4.7).
"""

from __future__ import annotations

import argparse
import json
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol

import procrastinate

import lmqa_audit
from ingestion.jobs import QUEUE, TASK, slot_prefix
from ingestion.lifecycle import advance
from lmqa_auth.context import ContextTokenError, verify_envelope
from lmqa_db import Claims, Database, dsn
from lmqa_keys import FieldCipher, field_cipher_from_settings
from lmqa_keys.keyring import KeyRing
from lmqa_models.contracts import feature_enabled
from lmqa_models.infra import load_infra_settings
from lmqa_models.settings import Settings, load_settings
from lmqa_security.redact import configure_logging
from lmqa_vectorstore.qdrant import ChunkPoint, VectorWriter, point_id

log = logging.getLogger("ingestion.production")
MAX_ATTEMPTS = 5  # Procrastinate retries; on the last one the pipeline marks the document failed
ORPHAN_GRACE_SECONDS = 24 * 3600  # an orphan point is deleted only after this (R-36.4)
MISSING_GRACE_SECONDS = 600  # a document changed this recently may still be upserting
OUTBOX_LAG_SECONDS = 60  # oldest pending outbox row older than this raises `outbox_lag` (R-36.2)
OUTBOX_MAX_ATTEMPTS = 10  # then the row is `dead` (alerted by audit.alerts `outbox_dead`)
BACKOFF_CAP_SECONDS = 300
RECONCILE_EVERY_SECONDS = (
    24 * 3600
)  # nightly; `reconciler --workspace` runs one workspace on demand

# Re-upsert one document's points from PostgreSQL: (org_id, workspace_id, document_id, owner_id).
Reupsert = Callable[[str, str, str, str], None]


class ServiceDb(Protocol):
    """What the indexer and the reconciler need of `lmqa_db.Database`: one scoped transaction per call."""

    def as_service(self, name: str, claims: Any) -> AbstractContextManager[Any]: ...


# Deferring (signed envelope, slot lock, same transaction as the document) is in `ingestion.jobs`.


@dataclass
class WorkerDeps:
    settings: Settings
    db: Database
    keyring: KeyRing
    trust_bundle: list[tuple[str, bytes]]
    # Scan, parse, chunk, embed: `Ingestor.run_job(doc_id, final=...)`. It marks the document failed on a parse
    # error or on the final attempt, and re-raises other errors so Procrastinate retries them.
    run_pipeline: Callable[[str, bool], None]
    vectors: VectorWriter | None
    object_store: Any | None  # lmqa_objectstore.s3.S3ObjectStore
    sparse: Callable[[list[str]], list[tuple[list[int], list[float]]]] | None = None


def build_app(settings: Settings) -> procrastinate.App:
    # Direct connection: LISTEN/NOTIFY and the worker's session state do not survive transaction pooling (4.8).
    return procrastinate.App(
        connector=procrastinate.PsycopgConnector(conninfo=dsn(settings, "svc_ingestion"))
    )


def register_tasks(app: procrastinate.App, deps: WorkerDeps) -> None:
    @app.task(
        name=TASK,
        queue=QUEUE,
        pass_context=True,
        retry=procrastinate.RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=5),
    )
    def ingest(context: procrastinate.JobContext, envelope: dict[str, Any]) -> None:
        job = context.job
        IngestJob(deps).run(envelope, lock=job.lock, final=job.attempts >= MAX_ATTEMPTS)


class IngestJob:
    def __init__(self, deps: WorkerDeps) -> None:
        self.d = deps

    def run(self, envelope: dict[str, Any], *, lock: str | None = None, final: bool = True) -> None:
        """One attempt. `lock` is the job's slot lock; `final` is True on the last attempt Procrastinate makes."""
        try:
            body = verify_envelope(
                envelope, self.d.trust_bundle, identities=("gateway", "ingestion")
            )
        except ContextTokenError:
            log.warning("ingest job refused: envelope invalid or expired")
            return  # not retried: a tampered or expired envelope never becomes valid
        doc_id, ws, org, owner = (
            body["doc_id"],
            body["workspace_id"],
            body["org_id"],
            body["owner_user_id"],
        )
        if lock is not None and not lock.startswith(slot_prefix(ws)):
            log.warning("ingest job refused: its slot lock is not its workspace's")
            return  # the envelope is bound to one workspace; so is the slot the job runs in
        if not self._still_valid(body):
            log.warning("ingest job aborted: document, owner or workspace changed since enqueue")
            return
        # Scan, sanitize, parse, OCR, chunk and embed, walking `documents.lifecycle` (ingestion.lifecycle). An
        # unreachable scanner raises ScanRefusedError: the job is retried with the document in `scanning`, and the
        # final attempt marks it failed (fail closed: never indexed unscanned).
        self.d.run_pipeline(doc_id, final)
        owner_claims = Claims(user_id=uuid.UUID(owner))
        with self.d.db.as_service("ingestion", owner_claims) as conn:
            row = conn.execute(
                "select status, lifecycle from documents where id = %s", [doc_id]
            ).fetchone()
        if row is None or row["status"] != "ready":
            return  # quarantined, failed, waiting in ocr_review, or deleted: nothing to index
        if feature_enabled("qdrant_vectors") and self.d.vectors is not None:
            index_document_vectors(
                self.d.db,
                self.d.keyring,
                self.d.vectors,
                self.d.sparse,
                org=org,
                ws=ws,
                doc_id=doc_id,
                owner_id=owner,
            )
        with self.d.db.as_service("ingestion", owner_claims) as conn:
            moved = advance(conn, doc_id, "indexing", "indexed")
            if moved:
                lmqa_audit.append(
                    conn,
                    org_id=org,
                    workspace_id=ws,
                    actor_id=owner,
                    action="document.indexed",
                    target_type="document",
                    target_id=doc_id,
                    payload={"version": body["doc_version"], "vectors": "qdrant"},
                )

    def _still_valid(self, body: dict[str, Any]) -> bool:
        """R-30.3 and the envelope binding. Read as the uploader: RLS returns the document only while the owner's
        membership, workspace and organization are active. The row must then match the envelope's organization,
        workspace, owner and version, and the owner's principal version must not have moved since enqueue."""
        owner = Claims(user_id=uuid.UUID(str(body["owner_user_id"])))
        with self.d.db.as_service("ingestion", owner) as conn:
            row = conn.execute(
                "select d.org_id, d.workspace_id, d.owner_id, d.current_version,"
                " app_active_workspace() as active_ws, app_principal_version() as pv"
                " from documents d where d.id = %s",
                [body["doc_id"]],
            ).fetchone()
        return bool(
            row
            and str(row["org_id"]) == str(body["org_id"])
            and str(row["workspace_id"]) == str(body["workspace_id"])
            and str(row["active_ws"]) == str(body["workspace_id"])
            and str(row["owner_id"]) == str(body["owner_user_id"])
            and int(row["current_version"]) == int(body["doc_version"])
            and row["pv"] is not None
            and int(row["pv"]) == int(body["pv"])
        )


# --- indexer: index_outbox -> Qdrant (10.6, G4.10, R-36.2) ----------------------------------------------------


def scope_payload(row: Any) -> dict[str, Any]:
    """The scope fields of a document row as Qdrant stores them (`lmqa_vectorstore.qdrant.SCOPE_FIELDS`)."""
    return {
        "visibility": row["visibility"],
        "matter_id": str(row["matter_id"]) if row["matter_id"] else None,
        "tier": int(row["tier"]),
        "owner_id": str(row["owner_id"]),
    }


def backoff_seconds(attempts: int) -> int:
    """Delay before the next try after `attempts` failures: 2, 4, 8 ... seconds, capped at 5 minutes."""
    return int(min(BACKOFF_CAP_SECONDS, 2 ** max(1, attempts)))


def index_document_vectors(  # noqa: PLR0913 - the worker's dependencies, passed explicitly
    db: ServiceDb,
    keyring: KeyRing,
    vectors: VectorWriter,
    sparse: Callable[[list[str]], list[tuple[list[int], list[float]]]] | None,
    *,
    org: str,
    ws: str,
    doc_id: str,
    owner_id: str,
) -> int:
    """(Re-)upsert every embedded chunk of one document. Runs as the uploader (rule 3), so RLS decides which rows
    are read; returns the number of points written."""
    with db.as_service("ingestion", Claims(user_id=uuid.UUID(owner_id))) as conn:
        keys = FieldCipher(keyring)
        rows = [
            keys.open_chunk_row(conn, dict(r))
            for r in conn.execute(
                "select id, org_id, workspace_id, document_id, version, owner_id, visibility, matter_id, tier,"
                " embedding::text as emb, embedding_model, section_ct, text_ct from chunks"
                " where document_id = %s and embedding is not null and not quarantined"
                " and (ocr_confidence is null or ocr_confidence >= 0)",
                [doc_id],
            ).fetchall()
        ]
    encoded = sparse([f"{r['section'] or ''} {r['text']}" for r in rows]) if sparse else []
    points: list[ChunkPoint] = []
    for i, r in enumerate(rows):
        idx, val = encoded[i] if encoded else ([], [])
        points.append(
            ChunkPoint(
                chunk_id=str(r["id"]),
                document_id=str(r["document_id"]),
                version=int(r["version"]),
                org_id=org,
                workspace_id=ws,
                owner_id=str(r["owner_id"]),
                visibility=r["visibility"],
                matter_id=str(r["matter_id"]) if r["matter_id"] else None,
                tier=int(r["tier"]),
                dense=[float(x) for x in r["emb"].strip("[]").split(",")],
                sparse_indices=idx,
                sparse_values=val,
                embedding_version=str(r["embedding_model"] or ""),
            )
        )
    vectors.upsert(points)
    return len(points)


class Indexer:
    """Drains `index_outbox` as `svc_reconciler` (the only role with select and update on it).

    Each row applies PostgreSQL's current state, not the state at the time of the change, so rows for one document
    can be applied in any order: a document that is gone or `deleting` loses its points; otherwise its points get
    the document's scope fields. A failure is retried after `backoff_seconds` and the row is `dead` after
    `OUTBOX_MAX_ATTEMPTS`. A workspace whose oldest pending row is older than `OUTBOX_LAG_SECONDS` gets an
    `outbox_lag` alert.
    """

    def __init__(
        self, db: ServiceDb, vectors: VectorWriter, reupsert: Reupsert | None = None
    ) -> None:
        self._db = db
        self._vectors = vectors
        self._reupsert = reupsert

    def run_once(self, limit: int = 200) -> int:
        done = 0
        with self._db.as_service("reconciler", Claims(actor="reconciler:indexer")) as conn:
            rows = conn.execute(
                "select o.id, o.org_id, o.workspace_id, o.document_id, o.operation, o.attempts,"
                " d.id as doc, d.visibility, d.matter_id, d.tier, d.owner_id, d.lifecycle"
                " from index_outbox o left join documents d on d.id = o.document_id"
                " where o.state = 'pending' and o.next_attempt_at <= now()"
                " order by o.id limit %s for update of o skip locked",
                [limit],
            ).fetchall()
            for r in rows:
                try:
                    self._apply(r)
                except Exception as exc:  # any failure is retried with backoff
                    attempts = int(r["attempts"]) + 1
                    conn.execute(
                        "update index_outbox set attempts = %s, last_error = %s,"
                        " next_attempt_at = now() + make_interval(secs => %s),"
                        " state = case when %s >= %s then 'dead' else 'pending' end where id = %s",
                        [
                            attempts,
                            type(exc).__name__,
                            backoff_seconds(attempts),
                            attempts,
                            OUTBOX_MAX_ATTEMPTS,
                            r["id"],
                        ],
                    )
                    log.warning(
                        "outbox row %s failed (attempt %d): %s",
                        r["id"],
                        attempts,
                        type(exc).__name__,
                    )
                    continue
                conn.execute(
                    "update index_outbox set state = 'done', done_at = now(), last_error = null"
                    " where id = %s",
                    [r["id"]],
                )
                # A later change to the same document keeps the version stale until its own row is applied.
                conn.execute(
                    "update document_versions set index_state = 'in_sync' where document_id = %s"
                    " and not exists (select 1 from index_outbox o where o.document_id = %s"
                    " and o.state = 'pending' and o.id > %s)",
                    [r["document_id"], r["document_id"], r["id"]],
                )
                done += 1
            self._alert_lag(conn)
        return done

    def _apply(self, r: Any) -> None:
        org, ws, doc = str(r["org_id"]), str(r["workspace_id"]), str(r["document_id"])
        if (
            r["operation"] == "delete_vectors"
            or r["doc"] is None
            or r["lifecycle"] in ("deleting", "deleted")
        ):
            self._vectors.delete_by_filter(org, ws, document_id=doc)
        elif r["operation"] == "reindex":
            if self._reupsert is None:
                raise RuntimeError("this indexer has no re-upsert path")
            self._reupsert(org, ws, doc, str(r["owner_id"]))
        else:
            self._vectors.update_payload(org, ws, doc, scope_payload(r))

    def _alert_lag(self, conn: Any) -> None:
        lagging = conn.execute(
            "select org_id, workspace_id from index_outbox where state = 'pending'"
            " group by org_id, workspace_id having min(created_at) < now() - make_interval(secs => %s)",
            [OUTBOX_LAG_SECONDS],
        ).fetchall()
        for w in lagging:
            conn.execute(
                "insert into alerts (org_id, workspace_id, rule, severity, summary, dedup_key)"
                " values (%s, %s, 'outbox_lag', 'warning', %s, %s) on conflict do nothing",
                [
                    w["org_id"],
                    w["workspace_id"],
                    f"Vector index updates are more than {OUTBOX_LAG_SECONDS} seconds behind",
                    f"outbox_lag:{w['workspace_id']}",
                ],
            )


# --- reconciler: drift repair (10.6, G4.10, R-36.4) -----------------------------------------------------------


@dataclass
class DriftReport:
    missing: int = 0  # documents whose points were missing and were re-upserted
    orphans: int = 0  # points with no chunk in PostgreSQL, deleted after the grace period
    orphans_waiting: int = 0  # orphans still inside the grace period
    payload_fixed: int = (
        0  # documents whose scope fields disagreed and were corrected (one alert each)
    )


class Reconciler:
    """Compares one workspace's points with PostgreSQL as `svc_reconciler` and repairs drift (R-36.4).

    - A point whose scope fields disagree with the document is corrected with `update_payload` and raises one
      `vector_scope_corrected` alert. Documents with a pending outbox row are skipped: the indexer applies those.
    - A point with no embedded chunk in PostgreSQL is an orphan. It is deleted once its `indexed_at` is more than
      `ORPHAN_GRACE_SECONDS` (24 hours) old; a point without `indexed_at` predates the field and counts as old.
    - A chunk with no point is missing; its document is re-upserted through `reupsert`, unless the document
      changed in the last `MISSING_GRACE_SECONDS` (the worker may still be writing it).
    """

    def __init__(
        self,
        db: ServiceDb,
        vectors: VectorWriter,
        reupsert: Reupsert,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db = db
        self._vectors = vectors
        self._reupsert = reupsert
        self._clock = clock

    def run_workspace(self, org_id: str, workspace_id: str) -> DriftReport:
        report = DriftReport()
        with self._db.as_service("reconciler", Claims(actor="reconciler")) as conn:
            rows = conn.execute(
                "select c.id, c.version, c.document_id, d.visibility, d.matter_id, d.tier, d.owner_id,"
                " d.updated_at, exists (select 1 from index_outbox o where o.document_id = c.document_id"
                " and o.state = 'pending') as pending"
                " from chunks c join documents d on d.id = c.document_id"
                " where c.org_id = %s and c.workspace_id = %s and c.embedding_model is not null"
                " and d.status = 'ready' and d.lifecycle not in ('deleting', 'deleted')",
                [org_id, workspace_id],
            ).fetchall()
        expected = {point_id(str(r["id"]), int(r["version"])): r for r in rows}
        docs = {str(r["document_id"]): r for r in rows}
        seen: set[str] = set()
        orphans: list[str] = []
        wrong: set[str] = set()
        now = self._clock()
        for pid, payload in self._vectors.scroll_workspace(org_id, workspace_id):
            seen.add(pid)
            row = expected.get(pid)
            if row is None:
                if now - float(payload.get("indexed_at") or 0) > ORPHAN_GRACE_SECONDS:
                    orphans.append(pid)
                else:
                    report.orphans_waiting += 1
                continue
            if row["pending"]:
                continue
            if any(payload.get(k) != v for k, v in scope_payload(row).items()):
                wrong.add(str(row["document_id"]))
        for doc in sorted(wrong):
            self._vectors.update_payload(org_id, workspace_id, doc, scope_payload(docs[doc]))
        report.payload_fixed = len(wrong)
        if orphans:
            self._vectors.delete_by_filter(org_id, workspace_id, point_ids=orphans)
        report.orphans = len(orphans)
        missing = sorted(
            {
                str(r["document_id"])
                for pid, r in expected.items()
                if pid not in seen and now - r["updated_at"].timestamp() > MISSING_GRACE_SECONDS
            }
        )
        for doc in missing:
            self._reupsert(org_id, workspace_id, doc, str(docs[doc]["owner_id"]))
        report.missing = len(missing)
        if wrong:
            self._record_corrections(org_id, workspace_id, sorted(wrong), int(now))
        return report

    def _record_corrections(
        self, org_id: str, workspace_id: str, docs: list[str], now: int
    ) -> None:
        with self._db.as_service("reconciler", Claims(actor="reconciler")) as conn:
            for doc in docs:
                conn.execute(
                    "insert into alerts (org_id, workspace_id, rule, severity, summary, dedup_key)"
                    " values (%s, %s, 'vector_scope_corrected', 'page', %s, %s) on conflict do nothing",
                    [
                        org_id,
                        workspace_id,
                        "Vector payload scope fields disagreed with PostgreSQL and were corrected",
                        f"vector_scope_corrected:{doc}:{now}",
                    ],
                )
                conn.execute(
                    "update document_versions set index_state = 'in_sync' where document_id = %s",
                    [doc],
                )


# --- deletion and crypto-erase (12.9, G4.11) ------------------------------------------------------------------


def erase_document(  # noqa: PLR0913 - one linear flow; splitting it is a DEV-33 follow-up
    db: Database,
    keyring: KeyRing,
    vectors: VectorWriter | None,
    object_store: Any | None,
    *,
    org_id: str,
    workspace_id: str,
    document_id: str,
    actor_id: str,
) -> None:
    """Destroy the document key (chunk text and the encrypted original become undecryptable), then remove vectors
    and objects, then tombstone. The tombstone is mirrored to the Object Lock ledger outside backups."""
    with db.as_service("ingestion", Claims(actor="ingestion:worker")) as conn:
        held = conn.execute(
            "select legal_hold, object_key from documents where id = %s", [document_id]
        ).fetchone()
        if held is None:
            return
        if held["legal_hold"]:
            raise PermissionError("legal hold: the document cannot be deleted")
        conn.execute("update documents set lifecycle = 'deleting' where id = %s", [document_id])
        keyring.shred_document(conn, org_id, workspace_id, document_id, approvers=[actor_id])
        # The documents_outbox trigger queued `delete_vectors` in this transaction (R-36.1).
        lmqa_audit.append(
            conn,
            org_id=org_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            action="document.erased",
            target_type="document",
            target_id=document_id,
            payload={},
        )
    if vectors is not None:
        vectors.delete_by_filter(org_id, workspace_id, document_id=document_id)
    if object_store is not None:
        for key in object_store.list_prefix(f"org_{org_id}/ws_{workspace_id}/doc_{document_id}/"):
            object_store.delete_object(key)


def _reconcile(rec: Reconciler, db: Database, workspace: str | None) -> None:
    """One pass over every workspace that has documents, or over `workspace` only (on demand)."""
    with db.as_service("reconciler", Claims(actor="reconciler")) as conn:
        spaces = conn.execute(
            "select distinct org_id, workspace_id from documents"
            " where %s::uuid is null or workspace_id = %s::uuid",
            [workspace, workspace],
        ).fetchall()
    for ws in spaces:
        log.info(
            "reconciled %s: %s",
            ws["workspace_id"],
            rec.run_workspace(str(ws["org_id"]), str(ws["workspace_id"])),
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="production ingestion processes")
    parser.add_argument("role", choices=["worker", "indexer", "reconciler"])
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--workspace", help="reconciler: run once for this workspace id and exit")
    args = parser.parse_args()
    configure_logging(logging.INFO)
    settings = load_settings()
    infra = load_infra_settings()
    db = Database(settings, services=("identity", "ingestion", "audit", "reconciler"))
    db.open()
    vectors = VectorWriter(infra.qdrant_url, infra.require("QDRANT_KEY_RW"))
    vectors.ensure_collection()
    keys = field_cipher_from_settings()
    from lmqa_vectorstore.sparse import encode_documents

    def sparse(texts: list[str]) -> list[tuple[list[int], list[float]]]:
        return encode_documents(texts, settings.model_cache_dir)

    def reupsert(org: str, ws: str, doc: str, owner: str) -> None:
        index_document_vectors(
            db, keys.ring, vectors, sparse, org=org, ws=ws, doc_id=doc, owner_id=owner
        )

    if args.role == "indexer":
        indexer = Indexer(db, vectors, reupsert)
        while True:
            indexer.run_once()
            time.sleep(args.interval)
    if args.role == "reconciler":
        rec = Reconciler(db, vectors, reupsert)
        if args.workspace:
            _reconcile(rec, db, args.workspace)
            return 0
        while True:
            _reconcile(rec, db, None)
            time.sleep(RECONCILE_EVERY_SECONDS)
    from ingestion import create_ingestion

    _, ingestor = create_ingestion(settings, db, keys=keys)

    app = build_app(settings)
    keyring = keys.ring

    # The worker verifies envelopes against the trust bundle published by the gateway (LMQA_TRUST_BUNDLE_FILE).
    bundle_file = settings.data_dir / "trust" / "bundle.json"
    bundle = (
        [(k, v.encode()) for k, v in json.loads(bundle_file.read_text()).items()]
        if bundle_file.is_file()
        else []
    )
    if not bundle:
        log.error("no trust bundle at %s: every ingest job will be refused", bundle_file)

    def run_pipeline(doc_id: str, final: bool) -> None:
        ingestor.run_job(doc_id, final=final)

    register_tasks(
        app,
        WorkerDeps(
            settings,
            db,
            keyring,
            bundle,
            run_pipeline,
            vectors,
            None,
            sparse,
        ),
    )
    app.run_worker(queues=[QUEUE], concurrency=4)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
