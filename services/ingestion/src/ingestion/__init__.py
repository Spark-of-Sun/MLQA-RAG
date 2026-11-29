"""Ingestion service (blueprint 11.1)."""

from __future__ import annotations

from ingestion.documents import DocumentService
from ingestion.objects import originals_store
from ingestion.pipeline import Ingestor
from lmqa_db import Database
from lmqa_keys import FieldCipher, field_cipher_from_settings
from lmqa_models.contracts import feature_enabled
from lmqa_models.settings import Settings
from lmqa_vectorstore import create_embedder


def create_ingestion(
    settings: Settings, db: Database, *, workers: int = 2, keys: FieldCipher | None = None
) -> tuple[DocumentService, Ingestor]:
    """Build the service with its own object store and embedder (the gateway never holds either). `keys` is the
    process's field cipher (titles, file names and chunk text are sealed with document keys).

    With `ingest_queue` on (task 9.4), uploads defer signed jobs to the Procrastinate worker
    (`python -m ingestion.production worker`) and the in-process thread pool is not created; off, as before."""
    keys = keys or field_cipher_from_settings()
    store = originals_store(settings, db, keys.ring)
    queue = None
    if feature_enabled("ingest_queue"):
        from ingestion.jobs import queue_from_env

        queue = queue_from_env()
    ingestor = Ingestor(
        db, store, create_embedder(settings, warm=False), keys, workers=0 if queue else workers
    )
    return DocumentService(settings, db, store, ingestor, keys, queue=queue), ingestor


__all__ = ["DocumentService", "Ingestor", "create_ingestion"]
