"""S3-compatible object store with application-level encryption (blueprint 10.5, 12.3, D19, G4.1, G4.11, R-52).

The same code runs against SeaweedFS locally and S3 in production: objects are encrypted by the application before
upload (lmqa_keys.envelope chunked AES-256-GCM, 1 MiB segments, per-segment nonces and a final-segment marker, under
the document key), so the store never holds plaintext in the final prefix and SSE is optional. Uploads land in
`quarantine/`; browsers reach it only through presigned PUT URLs constrained to one key, a content length, a content
type and a required SHA-256 checksum, valid for 60 seconds. After scanning and parsing, `promote` streams the
quarantined bytes through the cipher into the final prefix and deletes every version of the quarantine object.
Downloads go through `get`, which decrypts; no presigned GET URL exists.

Keys are built from database UUIDs only (`org_<id>/ws_<id>/doc_<id>/v<n>/original.enc`), never from client input,
and every scoped call checks that the key belongs to the caller's organization and workspace.

The public surface is `presign_put(scope, doc_id, version)`, `get(scope, key)` and `promote(scope, key)` (design
§Components, `lmqa_objectstore`). `S3Originals` adapts it to the local-disk `ObjectStore` interface so the
ingestion service can switch with the `object_store` flag; with the flag on, uploads are the two-step presigned flow
(`S3Originals.presign_upload`, then `verify_upload` on completion; task 9.3).
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain
from typing import Any, BinaryIO, Protocol, cast
from uuid import UUID

from botocore.config import Config
from botocore.exceptions import ClientError

from lmqa_keys.envelope import Binding, decrypt_stream, encrypt_stream, stream_key_version
from lmqa_objectstore import ObjectStore

PRESIGN_SECONDS = 60
PART = 8 * 1024 * 1024  # multipart part size for promoted objects (S3 minimum is 5 MiB)
HEADER = 14  # lmqa stream header: magic (3), key version (4), nonce prefix (7)
OBJECT_PURPOSE = "object"
_NOT_FOUND = {"404", "NoSuchKey", "NotFound", "NoSuchVersion"}

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_KEY = re.compile(
    rf"^(?P<q>quarantine/)?org_(?P<org>{_UUID})/ws_(?P<ws>{_UUID})/doc_(?P<doc>{_UUID})/v(?P<v>[1-9][0-9]{{0,8}})"
    r"(?P<rest>/original(?:\.[a-z0-9]{1,8})?)?$"
)


class ObjectStoreError(RuntimeError):
    pass


class ObjectNotFoundError(ObjectStoreError):
    pass


def _uuid(v: object) -> str:
    return str(UUID(str(v)))


def final_key(org_id: object, workspace_id: object, document_id: object, version: int = 1) -> str:
    return f"org_{_uuid(org_id)}/ws_{_uuid(workspace_id)}/doc_{_uuid(document_id)}/v{int(version)}/original.enc"


def quarantine_key(
    org_id: object, workspace_id: object, document_id: object, version: int = 1
) -> str:
    return f"quarantine/org_{_uuid(org_id)}/ws_{_uuid(workspace_id)}/doc_{_uuid(document_id)}/v{int(version)}"


@dataclass(frozen=True)
class ObjectScope:
    """The caller's organization and workspace (from the verified token and the database, never the request)."""

    org_id: str
    workspace_id: str

    @staticmethod
    def of(org_id: object, workspace_id: object) -> ObjectScope:
        return ObjectScope(_uuid(org_id), _uuid(workspace_id))


@dataclass(frozen=True)
class ObjectRef:
    org_id: str
    workspace_id: str
    document_id: str
    version: int
    quarantined: bool

    @property
    def scope(self) -> ObjectScope:
        return ObjectScope(self.org_id, self.workspace_id)

    @property
    def final_key(self) -> str:
        return final_key(self.org_id, self.workspace_id, self.document_id, self.version)

    @property
    def quarantine_key(self) -> str:
        return quarantine_key(self.org_id, self.workspace_id, self.document_id, self.version)

    def binding(self) -> Binding:
        return Binding(
            self.org_id, self.workspace_id, self.document_id, self.version, OBJECT_PURPOSE
        )


def parse_key(key: str) -> ObjectRef:
    """Parse a final, quarantine or legacy local key (`.../v<n>/original.<ext>`); anything else is rejected."""
    m = _KEY.match(key)
    if m is None or (m["q"] and m["rest"]):
        raise ObjectStoreError("not an object key")
    return ObjectRef(m["org"], m["ws"], m["doc"], int(m["v"]), bool(m["q"]))


def _in_scope(scope: ObjectScope, key: str) -> ObjectRef:
    ref = parse_key(key)
    if ref.scope != ObjectScope.of(scope.org_id, scope.workspace_id):
        raise ObjectStoreError("object key is outside the caller's scope")
    return ref


class DocumentKeys(Protocol):
    """Resolves per-document keys (lmqa_keys.KeyRing doc_keys, unwrapped through the workspace key)."""

    def current(self, scope: ObjectScope, document_id: str) -> tuple[int, bytes]: ...

    def at(self, scope: ObjectScope, document_id: str, key_version: int) -> bytes: ...


@dataclass(frozen=True)
class PresignedUpload:
    url: str
    key: str
    headers: dict[str, str]
    expires_in: int


@dataclass(frozen=True)
class PromotedObject:
    key: str
    version_id: str
    ciphertext_sha256: str
    plaintext_sha256: str
    size: int


class _HashingReader:
    """Wraps a response body: counts and hashes the plaintext as encrypt_stream reads it (constant memory)."""

    def __init__(self, body: Any) -> None:
        self._body = body
        self.sha = hashlib.sha256()
        self.size = 0

    def read(self, n: int = -1) -> bytes:
        out = bytearray()
        while n < 0 or len(out) < n:
            part: bytes = self._body.read() if n < 0 else self._body.read(n - len(out))
            if not part:
                break
            out += part
        self.sha.update(out)
        self.size += len(out)
        return bytes(out)


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _checksum(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def s3_client(
    *,
    endpoint: str | None,
    access_key: str | None,
    secret_key: str | None,
    region: str = "us-east-1",
) -> Any:
    """A boto3 S3 client that works the same against SeaweedFS (path-style, explicit endpoint) and S3 (endpoint
    and keys None: the AWS SDK credential chain). Also used by the audit anchor store (`audit.anchor`)."""
    import boto3

    return boto3.client(  # pyright: ignore[reportUnknownMemberType]  # boto3-stubs overloads include services not installed
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 3},
        ),
    )


class S3ObjectStore:
    def __init__(  # noqa: PLR0913 - connection settings plus the key source
        self,
        *,
        endpoint: str | None,
        access_key: str | None,
        secret_key: str | None,
        bucket: str,
        region: str = "us-east-1",
        keys: DocumentKeys | None = None,
        client: Any | None = None,
    ) -> None:
        if client is None:
            client = s3_client(
                endpoint=endpoint, access_key=access_key, secret_key=secret_key, region=region
            )
        self._s3: Any = client
        self._keys = keys
        self.bucket = bucket

    def _doc_keys(self) -> DocumentKeys:
        if self._keys is None:
            raise ObjectStoreError("no document key source configured")
        return self._keys

    # --- scoped API (design: presign_put, get, promote) ------------------------------------------------------

    def presign_put(  # noqa: PLR0913 - the URL is bound to all of these
        self,
        scope: ObjectScope,
        document_id: object,
        version: int = 1,
        *,
        size: int,
        content_type: str,
        sha256_hex: str,
    ) -> PresignedUpload:
        """A 60-second PUT URL for exactly one quarantine key in the caller's scope."""
        if size <= 0:
            raise ObjectStoreError("size must be positive")
        if not re.fullmatch(r"[0-9a-f]{64}", sha256_hex):
            raise ObjectStoreError("sha256 must be 64 lowercase hex characters")
        key = quarantine_key(scope.org_id, scope.workspace_id, document_id, version)
        return self.presign_upload(key, size=size, content_type=content_type, sha256_hex=sha256_hex)

    def get(self, scope: ObjectScope, key: str) -> bytes:
        """Decrypt a final object in the caller's scope. Raises DecryptionError on any tampering."""
        return b"".join(self.iter_decrypted(scope, key))

    def iter_decrypted(self, scope: ObjectScope, key: str) -> Iterator[bytes]:
        ref = _in_scope(scope, key)
        if ref.quarantined or key != ref.final_key:
            raise ObjectStoreError("only final objects are read through get")
        body = self._get_body(key)
        header = _read_exact(body, HEADER)
        doc_key = self._doc_keys().at(ref.scope, ref.document_id, stream_key_version(header))
        return decrypt_stream(doc_key, chain([header], _iter_body(body)), ref.binding())

    def promote(
        self,
        scope: ObjectScope,
        key: str,
        *,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
    ) -> PromotedObject:
        """Stream a quarantine object through the cipher into the final prefix, then delete the quarantine object."""
        ref = _in_scope(scope, key)
        if not ref.quarantined or key != ref.quarantine_key:
            raise ObjectStoreError("only quarantine objects are promoted")
        if max_bytes is not None and self._size(key) > max_bytes:
            raise ObjectStoreError("upload too large")
        reader = _HashingReader(self._get_body(key))
        key_version, doc_key = self._doc_keys().current(ref.scope, ref.document_id)
        target = ref.final_key
        version_id, digest = self._put_stream(
            target, encrypt_stream(doc_key, key_version, cast("BinaryIO", reader), ref.binding())
        )
        plain = reader.sha.hexdigest()
        if expected_sha256 is not None and plain != expected_sha256:
            self._delete_all_versions(target)
            raise ObjectStoreError("checksum mismatch")
        self._delete_all_versions(key)
        return PromotedObject(target, version_id, digest, plain, reader.size)

    # --- presigned browser uploads (G4.1) -----------------------------------------------------------------

    def presign_upload(
        self, key: str, *, size: int, content_type: str, sha256_hex: str
    ) -> PresignedUpload:
        if not parse_key(key).quarantined:
            raise ObjectStoreError("browser uploads go to quarantine only")
        checksum = base64.b64encode(bytes.fromhex(sha256_hex)).decode()
        params = {
            "Bucket": self.bucket,
            "Key": key,
            "ContentLength": size,
            "ContentType": content_type,
            "ChecksumSHA256": checksum,
        }
        url = self._s3.generate_presigned_url(
            "put_object", Params=params, ExpiresIn=PRESIGN_SECONDS
        )
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(size),
            "x-amz-checksum-sha256": checksum,
        }
        return PresignedUpload(str(url), key, headers, PRESIGN_SECONDS)

    # --- quarantine (server side) -------------------------------------------------------------------------

    def put_quarantine(self, key: str, data: bytes) -> None:
        """Server-side landing in quarantine (the one-step upload until task 9.3)."""
        if not parse_key(key).quarantined:
            raise ObjectStoreError("server uploads land in quarantine only")
        self._s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ChecksumSHA256=_checksum(data),
            ContentType="application/octet-stream",
        )

    def get_quarantine(self, key: str) -> bytes:
        if not parse_key(key).quarantined:
            raise ObjectStoreError("not a quarantine key")
        return bytes(self._get_body(key).read())

    def read_quarantine(self, key: str, *, expected_sha256: str, max_bytes: int) -> bytes:
        if self._size(key) > max_bytes:
            raise ObjectStoreError("upload too large")
        data = self.get_quarantine(key)
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ObjectStoreError("checksum mismatch")
        return data

    def delete_quarantine(self, key: str) -> None:
        self._delete_all_versions(key)

    def exists(self, key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _code(exc) in _NOT_FOUND:
                return False
            raise
        return True

    # --- maintenance ----------------------------------------------------------------------------------------

    def delete_object(self, key: str) -> int:
        """Delete every version of `key` (crypto-erase already made them unreadable; this removes the bytes)."""
        return self._delete_all_versions(key)

    def list_prefix(self, prefix: str) -> list[str]:
        keys: list[str] = []
        for page in self._s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        ):
            keys += [o["Key"] for o in page.get("Contents", [])]
        return keys

    # --- internals ------------------------------------------------------------------------------------------

    def _get_body(self, key: str) -> Any:
        try:
            return self._s3.get_object(Bucket=self.bucket, Key=key)["Body"]
        except ClientError as exc:
            if _code(exc) in _NOT_FOUND:
                raise ObjectNotFoundError("object not found") from exc
            raise

    def _size(self, key: str) -> int:
        try:
            return int(self._s3.head_object(Bucket=self.bucket, Key=key)["ContentLength"])
        except ClientError as exc:
            if _code(exc) in _NOT_FOUND:
                raise ObjectNotFoundError("upload not found") from exc
            raise

    def _put_stream(self, key: str, chunks: Iterable[bytes]) -> tuple[str, str]:
        """Upload a stream: one PUT when it fits in one part, multipart otherwise. Returns (version id, sha256)."""
        digest = hashlib.sha256()
        buf = bytearray()
        it = iter(chunks)
        for chunk in it:
            digest.update(chunk)
            buf += chunk
            if len(buf) >= PART:
                return self._multipart(key, bytes(buf), it, digest)
        data = bytes(buf)
        out = self._s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ChecksumSHA256=_checksum(data),
            ContentType="application/octet-stream",
        )
        return str(out.get("VersionId") or ""), digest.hexdigest()

    def _multipart(
        self, key: str, first: bytes, rest: Iterator[bytes], digest: Any
    ) -> tuple[str, str]:
        upload = self._s3.create_multipart_upload(
            Bucket=self.bucket, Key=key, ContentType="application/octet-stream"
        )["UploadId"]
        parts: list[dict[str, Any]] = []

        def send(data: bytes) -> None:
            n = len(parts) + 1
            out = self._s3.upload_part(
                Bucket=self.bucket, Key=key, UploadId=upload, PartNumber=n, Body=data
            )
            parts.append({"ETag": out["ETag"], "PartNumber": n})

        try:
            buf = bytearray(first)
            while len(buf) >= PART:
                send(bytes(buf[:PART]))
                del buf[:PART]
            for chunk in rest:
                digest.update(chunk)
                buf += chunk
                while len(buf) >= PART:
                    send(bytes(buf[:PART]))
                    del buf[:PART]
            if buf or not parts:
                send(bytes(buf))
            out = self._s3.complete_multipart_upload(
                Bucket=self.bucket, Key=key, UploadId=upload, MultipartUpload={"Parts": parts}
            )
        except BaseException:
            self._s3.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload)
            raise
        return str(out.get("VersionId") or ""), digest.hexdigest()

    def _delete_all_versions(self, key: str) -> int:
        n = 0
        pages = self._s3.get_paginator("list_object_versions").paginate(
            Bucket=self.bucket, Prefix=key
        )
        for page in pages:
            for item in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                if item["Key"] == key:
                    self._s3.delete_object(Bucket=self.bucket, Key=key, VersionId=item["VersionId"])
                    n += 1
        return n


class S3Originals(ObjectStore):
    """The local-disk `ObjectStore` interface over `S3ObjectStore` (flag `object_store`).

    Callers keep passing the database `object_key` (`.../v<n>/original.<ext>`); it is mapped to the quarantine and
    final keys of the same document version. `put` lands plaintext in quarantine, `promote` encrypts it into the
    final prefix, `get` reads the final object (decrypting) or, before promotion, the quarantine object.
    """

    def __init__(self, store: S3ObjectStore) -> None:
        self.store = store

    def put(self, key: str, data: bytes) -> None:
        self.store.put_quarantine(parse_key(key).quarantine_key, data)

    def get(self, key: str) -> bytes:
        ref = parse_key(key)
        try:
            return self.store.get(ref.scope, ref.final_key)
        except ObjectNotFoundError:
            return self.store.get_quarantine(ref.quarantine_key)

    def promote(self, key: str) -> None:
        ref = parse_key(key)
        if self.store.exists(ref.quarantine_key):
            self.store.promote(ref.scope, ref.quarantine_key)
        elif not self.store.exists(ref.final_key):
            raise ObjectNotFoundError("object not found")

    def presign_upload(
        self, key: str, *, size: int, content_type: str, sha256_hex: str
    ) -> PresignedUpload:
        """The browser's PUT for this document version: its quarantine key only (two-step upload, task 9.3)."""
        ref = parse_key(key)
        return self.store.presign_put(
            ref.scope,
            ref.document_id,
            ref.version,
            size=size,
            content_type=content_type,
            sha256_hex=sha256_hex,
        )

    def verify_upload(self, key: str, *, size: int, sha256_hex: str) -> bytes:
        """The uploaded quarantine bytes. ObjectNotFoundError when nothing arrived; ObjectStoreError when the object
        is larger than `size` or its SHA-256 differs (a shorter object cannot match the checksum)."""
        return self.store.read_quarantine(
            parse_key(key).quarantine_key, expected_sha256=sha256_hex, max_bytes=size
        )

    def delete(self, key: str) -> None:
        ref = parse_key(key)
        self.store.delete_object(ref.final_key)
        self.store.delete_object(ref.quarantine_key)


def _read_exact(body: Any, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        part: bytes = body.read(n - len(out))
        if not part:
            break
        out += part
    return bytes(out)


def _iter_body(body: Any) -> Iterator[bytes]:
    while chunk := body.read(1024 * 1024):
        yield chunk
