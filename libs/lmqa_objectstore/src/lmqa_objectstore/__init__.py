"""Object storage for original files.

Keys follow blueprint 10.1, `org_{id}/ws_{id}/doc_{id}/v{n}/original{ext}`, and are built server-side from
database UUIDs only, never from client input. MVP: local filesystem under `data/objects`. With the
`object_store` flag on, ingestion uses `lmqa_objectstore.s3` (S3-compatible, SeaweedFS locally, application-level
encryption under the document key, quarantine prefix).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from lmqa_objectstore.s3 import PresignedUpload

EXTENSIONS = {"pdf": ".pdf", "docx": ".docx", "html": ".html", "xml": ".xml", "txt": ".txt"}


class ObjectStore:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    @staticmethod
    def key(
        org_id: object, workspace_id: object, document_id: object, file_type: str, version: int = 1
    ) -> str:
        org, ws, doc = (str(UUID(str(v))) for v in (org_id, workspace_id, document_id))
        return f"org_{org}/ws_{ws}/doc_{doc}/v{version}/original{EXTENSIONS[file_type]}"

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError("object key escapes the store")
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def promote(self, key: str) -> None:
        """Move a scanned and parsed upload to the final prefix. Local disk has no quarantine prefix: a no-op.
        `lmqa_objectstore.s3.S3Originals` encrypts it into the final prefix (flag `object_store`)."""
        self._path(key)

    def presign_upload(
        self, key: str, *, size: int, content_type: str, sha256_hex: str
    ) -> PresignedUpload:
        """A presigned browser PUT into quarantine (`S3Originals`). Local disk has none: the MVP uploads in one step."""
        del key, size, content_type, sha256_hex
        raise NotImplementedError("presigned uploads need the object store (flag object_store)")

    def verify_upload(self, key: str, *, size: int, sha256_hex: str) -> bytes:
        """The presigned upload's bytes, checked against its declared size and checksum (`S3Originals`)."""
        del key, size, sha256_hex
        raise NotImplementedError("presigned uploads need the object store (flag object_store)")

    def delete(self, key: str) -> None:
        path = self._path(key)
        path.unlink(missing_ok=True)
        for parent in path.parents:
            if parent == self._root:
                break
            try:
                parent.rmdir()
            except OSError:
                break
