"""Original-file storage selection for the ingestion service (R-52, DEV-09 objects, flag `object_store`).

Flag off (the MVP path): local disk under `data/objects`. Flag on: the S3-compatible store (SeaweedFS locally) with
the ingestion credentials, originals encrypted under the per-document key.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from lmqa_db import Claims, Database
from lmqa_keys import KeyRing, KeyUnavailableError
from lmqa_models.contracts import feature_enabled
from lmqa_models.settings import Settings
from lmqa_objectstore import ObjectStore

if TYPE_CHECKING:
    from lmqa_objectstore.s3 import ObjectScope


class OwnerDocumentKeys:
    """Document keys read as the document's uploader (the doc_keys policy admits only the active workspace)."""

    def __init__(self, db: Database, ring: KeyRing) -> None:
        self._db = db
        self._ring = ring

    def _claims(self, document_id: str) -> Claims:
        with self._db.as_service("ingestion", Claims(actor="ingestion:objectstore")) as conn:
            row = conn.execute("select app_ingest_principal(%s) as owner", [document_id]).fetchone()
        if not row or not row["owner"]:
            raise KeyUnavailableError(f"document {document_id} key is unavailable")
        return Claims(user_id=row["owner"])

    def current(self, scope: ObjectScope, document_id: str) -> tuple[int, bytes]:
        with self._db.as_service("ingestion", self._claims(document_id)) as conn:
            row = conn.execute(
                "select max(key_version) as v from doc_keys where document_id = %s and state = 'active'",
                [document_id],
            ).fetchone()
            if not row or row["v"] is None:
                raise KeyUnavailableError(f"document {document_id} key is unavailable")
            version = int(row["v"])
            key = self._ring.document_key(
                conn, scope.org_id, scope.workspace_id, document_id, version
            )
        return version, key

    def at(self, scope: ObjectScope, document_id: str, key_version: int) -> bytes:
        with self._db.as_service("ingestion", self._claims(document_id)) as conn:
            return self._ring.document_key(
                conn, scope.org_id, scope.workspace_id, document_id, key_version
            )


def originals_store(settings: Settings, db: Database, ring: KeyRing) -> ObjectStore:
    if not feature_enabled("object_store"):
        return ObjectStore(settings.data_dir / "objects")
    from lmqa_models.infra import OBJECT_STORE_BUCKET, load_infra_settings
    from lmqa_objectstore.s3 import S3ObjectStore, S3Originals

    infra = load_infra_settings()
    access, secret = infra.object_store_credentials("ingestion")
    return S3Originals(
        S3ObjectStore(
            endpoint=infra.object_store_endpoint,
            access_key=access,
            secret_key=secret,
            bucket=OBJECT_STORE_BUCKET,
            region=infra.object_store_region,
            keys=OwnerDocumentKeys(db, ring),
        )
    )
