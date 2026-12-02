"""ingestion-retention worker (task 19.7; blueprint 12.9, 13.8; R-56.5, R-58.1, R-61.6).

Two jobs, each idempotent and safe to run on any number of workers:

* Document retention: every document whose `retention_until` has passed, with no legal hold on it, its workspace or
  its organization, is crypto-shredded by `app_retention_shred` (db/policies/45_retention.sql): `deleting`, the
  document key overwritten, a tombstone, all in one transaction with the `document.retention_shredded` audit event.
  The outbox trigger queues `delete_vectors` for the indexer in that transaction; this job then deletes the original
  objects and moves the document to `deleted`. A crash between the steps is retried: a shredded `deleting` document
  stays due until its objects are gone.
* Organization purge (R6): for every organization identity moved to `destroyed` (destruction.Lifecycle.finalize,
  after KeyGuard confirmed the keys are gone), delete its vectors and objects, then mark it purged.

Nothing here touches an organization or workspace key; those are KeyGuard's (lmqa_keys.keyguard).

    python -m ingestion.retention [--once] [--interval SECONDS]     # default every hour
"""

from __future__ import annotations

import argparse
import logging
import shutil
import time
from typing import Any
from uuid import UUID

import lmqa_audit
from lmqa_db import Claims, Database
from lmqa_models.contracts import feature_enabled
from lmqa_models.infra import load_infra_settings
from lmqa_models.settings import Settings, load_settings
from lmqa_security.redact import configure_logging
from lmqa_vectorstore.qdrant import VectorWriter

log = logging.getLogger("ingestion.retention")
CLAIMS = Claims(actor="ingestion:retention")
RETENTION_BATCH = 200
PURGE_BATCH = 5000
DEFAULT_INTERVAL_SECONDS = 3600.0


def _uuid(value: Any) -> str:
    return str(UUID(str(value)))


class Originals:
    """Deletes original files: the S3-compatible store with flag `object_store`, else local disk (`data/objects`)."""

    def __init__(self, settings: Settings) -> None:
        self._s3: Any = None
        self._root = (settings.data_dir / "objects").resolve()
        if feature_enabled("object_store"):
            from lmqa_models.infra import OBJECT_STORE_BUCKET
            from lmqa_objectstore.s3 import S3ObjectStore

            infra = load_infra_settings()
            access, secret = infra.object_store_credentials("ingestion")
            self._s3 = S3ObjectStore(
                endpoint=infra.object_store_endpoint,
                access_key=access,
                secret_key=secret,
                bucket=OBJECT_STORE_BUCKET,
                region=infra.object_store_region,
            )

    def _remove_prefix(self, prefix: str) -> int:
        if self._s3 is not None:
            keys = self._s3.list_prefix(prefix)
            for key in keys:
                self._s3.delete_object(key)
            return len(keys)
        path = (self._root / prefix).resolve()
        if path == self._root or not path.is_relative_to(self._root) or not path.exists():
            return 0
        shutil.rmtree(path)
        return 1

    def remove_document(self, org_id: Any, workspace_id: Any, document_id: Any) -> int:
        return self._remove_prefix(
            f"org_{_uuid(org_id)}/ws_{_uuid(workspace_id)}/doc_{_uuid(document_id)}/"
        )

    def remove_organization(self, org_id: Any) -> int:
        return self._remove_prefix(f"org_{_uuid(org_id)}/")


class Retention:
    def __init__(self, db: Database, originals: Originals, vectors: VectorWriter | None) -> None:
        self._db = db
        self._originals = originals
        self._vectors = vectors

    def shred_due(self, limit: int = RETENTION_BATCH) -> int:
        """Document retention (R-61.6, R-58.1). Returns the number of documents shredded and removed."""
        with self._db.as_service("ingestion", CLAIMS) as conn:
            due = conn.execute("select * from app_retention_due(%s)", [limit]).fetchall()
        done = 0
        for d in due:
            doc = str(d["document_id"])
            with self._db.as_service("ingestion", CLAIMS) as conn:
                row = conn.execute("select app_retention_shred(%s) as ok", [doc]).fetchone()
                if not row or not row["ok"]:
                    continue  # no longer due (a hold was placed, or another worker finished it)
                lmqa_audit.append(
                    conn,
                    org_id=d["org_id"],
                    workspace_id=d["workspace_id"],
                    action="document.retention_shredded",
                    target_type="document",
                    target_id=doc,
                    payload={"reason": "retention_ended"},
                )
            # The key is already destroyed, so the bytes are unreadable; this removes them.
            self._originals.remove_document(d["org_id"], d["workspace_id"], doc)
            with self._db.as_service("ingestion", CLAIMS) as conn:
                conn.execute("select app_retention_finish(%s)", [doc])
            done += 1
        return done

    def purge_destroyed(self, limit: int = PURGE_BATCH) -> int:
        """R6 (R-56.5): vectors and objects of every destroyed organization. Returns organizations purged."""
        with self._db.as_service("ingestion", CLAIMS) as conn:
            rows = conn.execute("select * from app_org_purge_due(%s)", [limit]).fetchall()
        if not rows:
            return 0
        orgs: dict[str, list[Any]] = {}
        for r in rows:
            orgs.setdefault(str(r["org_id"]), []).append(r)
        # A full batch may have cut the last organization short: finish it on the next run.
        complete = list(orgs) if len(rows) < limit else list(orgs)[:-1]
        for org, docs in orgs.items():
            for d in docs:
                if d["document_id"] is None:
                    continue
                if self._vectors is not None:
                    self._vectors.delete_by_filter(
                        org, str(d["workspace_id"]), document_id=str(d["document_id"])
                    )
                self._originals.remove_document(org, d["workspace_id"], d["document_id"])
        purged = 0
        for org in complete:
            if self._vectors is None:
                log.warning("organization %s: no vector store configured, not marked purged", org)
                continue
            self._originals.remove_organization(org)
            with self._db.as_service("ingestion", CLAIMS) as conn:
                conn.execute("select app_org_purge_done(%s)", [org])
            purged += 1
            log.info("organization %s purged: vectors and objects removed", org)
        return purged

    def run_once(self) -> dict[str, int]:
        return {"shredded": self.shred_due(), "orgs_purged": self.purge_destroyed()}


def build(settings: Settings) -> tuple[Database, Retention]:
    db = Database(settings, services=("ingestion",))
    db.open()
    infra = load_infra_settings()
    vectors = VectorWriter(infra.qdrant_url, infra.require("QDRANT_KEY_RW"))
    return db, Retention(db, Originals(settings), vectors)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    args = parser.parse_args()
    configure_logging(logging.INFO)
    db, job = build(load_settings())
    try:
        while True:
            log.info("retention: %s", job.run_once())
            if args.once:
                return 0
            time.sleep(args.interval)
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
