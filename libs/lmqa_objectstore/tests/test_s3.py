"""S3 adapter (task 9.1, R-52, DEV-09 objects): key scheme and scope checks (unit), and against the local SeaweedFS
with the ingestion credentials: presigned PUT into quarantine, promote (encrypt into the final prefix, quarantine
deleted), get (decrypts), tampering fails, multipart promotion, and the `ObjectStore`-compatible facade.

Every test uses fresh random UUIDs, so its keys are unique, and deletes every version it wrote."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from lmqa_keys.envelope import DecryptionError
from lmqa_objectstore.s3 import (
    PART,
    ObjectNotFoundError,
    ObjectScope,
    ObjectStoreError,
    S3ObjectStore,
    S3Originals,
    final_key,
    parse_key,
    quarantine_key,
)

pytestmark = [pytest.mark.stage4]


class FixedKeys:
    """A real 256-bit key per document (stands in for the doc_keys table; the cipher itself is real)."""

    def __init__(self) -> None:
        self.keys: dict[str, bytes] = {}

    def current(self, scope: ObjectScope, document_id: str) -> tuple[int, bytes]:
        return 1, self.keys.setdefault(document_id, secrets.token_bytes(32))

    def at(self, scope: ObjectScope, document_id: str, key_version: int) -> bytes:
        assert key_version == 1
        return self.keys[document_id]


def _ids() -> tuple[ObjectScope, str]:
    return ObjectScope.of(uuid.uuid4(), uuid.uuid4()), str(uuid.uuid4())


# --- unit ---------------------------------------------------------------------------------------------------------


@pytest.mark.unit
def test_keys_carry_scope_and_parse_back() -> None:
    scope, doc = _ids()
    final = final_key(scope.org_id, scope.workspace_id, doc, 2)
    quar = quarantine_key(scope.org_id, scope.workspace_id, doc, 2)
    assert final == f"org_{scope.org_id}/ws_{scope.workspace_id}/doc_{doc}/v2/original.enc"
    assert quar == f"quarantine/org_{scope.org_id}/ws_{scope.workspace_id}/doc_{doc}/v2"
    for key in (
        final,
        quar,
        f"org_{scope.org_id}/ws_{scope.workspace_id}/doc_{doc}/v2/original.pdf",
    ):
        ref = parse_key(key)
        assert (ref.scope, ref.document_id, ref.version) == (scope, doc, 2)
        assert (ref.final_key, ref.quarantine_key) == (final, quar)
    assert parse_key(quar).quarantined and not parse_key(final).quarantined


@pytest.mark.unit
@pytest.mark.parametrize(
    "key",
    [
        "",
        "../etc/passwd",
        "org_x/ws_y/doc_z/v1/original.enc",
        "quarantine/../org_a",
        "v1/original.enc",
    ],
)
def test_non_scheme_keys_are_rejected(key: str) -> None:
    with pytest.raises(ObjectStoreError):
        parse_key(key)


@pytest.mark.unit
def test_scoped_calls_reject_other_scopes_and_wrong_prefixes() -> None:
    store = S3ObjectStore(
        endpoint=None,
        access_key=None,
        secret_key=None,
        bucket="b",
        keys=FixedKeys(),
        client=object(),
    )
    scope, doc = _ids()
    other = ObjectScope.of(scope.org_id, uuid.uuid4())
    with pytest.raises(ObjectStoreError, match="scope"):
        store.get(other, final_key(scope.org_id, scope.workspace_id, doc))
    with pytest.raises(ObjectStoreError, match="scope"):
        store.promote(other, quarantine_key(scope.org_id, scope.workspace_id, doc))
    with pytest.raises(ObjectStoreError, match="final objects"):
        store.get(scope, quarantine_key(scope.org_id, scope.workspace_id, doc))
    with pytest.raises(ObjectStoreError, match="quarantine objects"):
        store.promote(scope, final_key(scope.org_id, scope.workspace_id, doc))
    with pytest.raises(ObjectStoreError, match="quarantine only"):
        store.presign_upload(
            final_key(scope.org_id, scope.workspace_id, doc),
            size=1,
            content_type="x",
            sha256_hex="0" * 64,
        )
    with pytest.raises(ObjectStoreError):
        store.presign_put(scope, doc, size=1, content_type="text/plain", sha256_hex="nothex")


# --- SeaweedFS ----------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def s3() -> tuple[S3ObjectStore, FixedKeys]:
    from lmqa_models.infra import OBJECT_STORE_BUCKET, InfraConfigError, load_infra_settings

    infra = load_infra_settings()
    try:
        access, secret = infra.object_store_credentials("ingestion")
    except InfraConfigError:
        pytest.skip("OBJECT_STORE_CREDS_INGESTION is not set")
    keys = FixedKeys()
    store = S3ObjectStore(
        endpoint=infra.object_store_endpoint,
        access_key=access,
        secret_key=secret,
        bucket=OBJECT_STORE_BUCKET,
        region=infra.object_store_region,
        keys=keys,
    )
    try:
        store.list_prefix("quarantine/none/")
    except Exception as exc:
        pytest.skip(f"object store unavailable: {type(exc).__name__}")
    return store, keys


@pytest.fixture
def scoped(s3: tuple[S3ObjectStore, FixedKeys]) -> Iterator[tuple[S3ObjectStore, ObjectScope, str]]:
    store, _ = s3
    scope, doc = _ids()
    yield store, scope, doc
    prefix_ws = f"org_{scope.org_id}/ws_{scope.workspace_id}/"
    for key in [*store.list_prefix(prefix_ws), *store.list_prefix(f"quarantine/{prefix_ws}")]:
        store.delete_object(key)
    for key in (
        final_key(scope.org_id, scope.workspace_id, doc),
        quarantine_key(scope.org_id, scope.workspace_id, doc),
    ):
        store.delete_object(key)  # also delete markers left by versioning


@pytest.mark.integration
def test_presigned_put_promote_get_round_trip(
    scoped: tuple[S3ObjectStore, ObjectScope, str],
) -> None:
    store, scope, doc = scoped
    data = b"Clause 1. The tenant shall pay rent.\n" * 100
    sha = hashlib.sha256(data).hexdigest()
    up = store.presign_put(scope, doc, size=len(data), content_type="text/plain", sha256_hex=sha)
    assert up.key == quarantine_key(scope.org_id, scope.workspace_id, doc) and up.expires_in == 60
    assert httpx.put(up.url, content=data, headers=up.headers, timeout=10).status_code == 200

    promoted = store.promote(scope, up.key, expected_sha256=sha, max_bytes=len(data))
    assert promoted.key == final_key(scope.org_id, scope.workspace_id, doc)
    assert (promoted.plaintext_sha256, promoted.size) == (sha, len(data))
    assert not store.exists(up.key)
    raw = store._get_body(promoted.key).read()  # pyright: ignore[reportPrivateUsage]
    assert data[:32] not in raw and hashlib.sha256(raw).hexdigest() == promoted.ciphertext_sha256
    assert store.get(scope, promoted.key) == data


@pytest.mark.integration
def test_tampered_or_foreign_ciphertext_fails(
    scoped: tuple[S3ObjectStore, ObjectScope, str],
) -> None:
    store, scope, doc = scoped
    q = quarantine_key(scope.org_id, scope.workspace_id, doc)
    store.put_quarantine(q, b"x" * 3000)
    key = store.promote(scope, q).key
    raw = bytearray(store._get_body(key).read())  # pyright: ignore[reportPrivateUsage]
    raw[-5] ^= 1
    store._s3.put_object(Bucket=store.bucket, Key=key, Body=bytes(raw))  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(DecryptionError):
        store.get(scope, key)
    with pytest.raises(ObjectNotFoundError):
        store.get(scope, final_key(scope.org_id, scope.workspace_id, uuid.uuid4()))


@pytest.mark.integration
def test_checksum_mismatch_leaves_no_final_object(
    scoped: tuple[S3ObjectStore, ObjectScope, str],
) -> None:
    store, scope, doc = scoped
    q = quarantine_key(scope.org_id, scope.workspace_id, doc)
    store.put_quarantine(q, b"abc")
    with pytest.raises(ObjectStoreError, match="checksum"):
        store.promote(scope, q, expected_sha256="0" * 64)
    assert not store.exists(final_key(scope.org_id, scope.workspace_id, doc))
    with pytest.raises(ObjectStoreError, match="too large"):
        store.promote(scope, q, max_bytes=2)


@pytest.mark.integration
def test_large_objects_promote_through_multipart(
    scoped: tuple[S3ObjectStore, ObjectScope, str],
) -> None:
    store, scope, doc = scoped
    data = secrets.token_bytes(PART + 3 * 1024 * 1024)
    q = quarantine_key(scope.org_id, scope.workspace_id, doc)
    store.put_quarantine(q, data)
    key = store.promote(scope, q).key
    assert store.get(scope, key) == data


@pytest.mark.integration
def test_facade_keeps_the_local_store_interface(
    scoped: tuple[S3ObjectStore, ObjectScope, str],
) -> None:
    store, scope, doc = scoped
    facade = S3Originals(store)
    object_key: Any = f"org_{scope.org_id}/ws_{scope.workspace_id}/doc_{doc}/v1/original.txt"
    facade.put(object_key, b"hello")
    assert facade.get(object_key) == b"hello"  # before promotion: the quarantine copy
    facade.promote(object_key)
    facade.promote(object_key)  # a retried job finds the final object and does nothing
    assert not store.exists(quarantine_key(scope.org_id, scope.workspace_id, doc))
    assert facade.get(object_key) == b"hello"  # after promotion: decrypted from the final prefix
    facade.delete(object_key)
    assert not store.exists(final_key(scope.org_id, scope.workspace_id, doc))
    with pytest.raises(ObjectNotFoundError):
        facade.promote(object_key)
