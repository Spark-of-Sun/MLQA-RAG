"""Context tokens minted from `principal_v`, signer certificates and the trust root (R-28.1, R-28.3, DEV-12)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from lmqa_auth.context import (
    TOKEN_TTL,
    ContextTokenError,
    ContextTokenMinter,
    ContextVerifier,
    KmsTrustRoot,
    LocalTrustRoot,
    ReplayCache,
    Signer,
    ValkeyReplayStore,
    generate_trust_root_pem,
    load_local_trust_root,
    trust_root_from_env,
)

pytestmark = [pytest.mark.unit, pytest.mark.stage3]

NOW = 1_800_000_000.0


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def __call__(self) -> float:
        return self.t


def principal(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "user_id": uuid.UUID("00000000-0000-0000-0000-000000000001"),
        "auth0_sub": "auth0|abc",
        "org_id": uuid.UUID("00000000-0000-0000-0000-0000000000aa"),
        "workspace_id": uuid.UUID("00000000-0000-0000-0000-0000000000bb"),
        "role": "member",
        "membership_status": "active",
        "principal_version": 7,
        "scope_version": 3,
        "scope_hash": "f" * 64,
    }
    row.update(over)
    return row


@pytest.fixture
def setup() -> tuple[ContextTokenMinter, LocalTrustRoot, Clock]:
    clock = Clock()
    root = LocalTrustRoot()
    return ContextTokenMinter(Signer(root, "gateway", clock=clock), clock=clock), root, clock


def verifier(
    root: LocalTrustRoot, clock: Clock, aud: str = "retrieval", **kw: Any
) -> ContextVerifier:
    return ContextVerifier(aud, [(root.key_id, root.public_pem())], clock=clock, **kw)


def test_mint_takes_scope_and_pv_from_principal_v(setup: Any) -> None:
    minter, root, clock = setup
    token = minter.mint(principal(), audience="retrieval", auth_strength="passkey", request_id="r1")
    claims = verifier(root, clock).verify(token)
    assert claims.sub == "00000000-0000-0000-0000-000000000001"
    assert claims.org_id == "00000000-0000-0000-0000-0000000000aa"
    assert claims.workspace_id == "00000000-0000-0000-0000-0000000000bb"
    assert (claims.scope_hash, claims.scope_version, claims.pv) == ("f" * 64, 3, 7)
    assert claims.auth_strength == "passkey"
    assert claims.request_id == "r1"
    assert claims.exp - claims.iat == TOKEN_TTL
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "ES256"


def test_unknown_auth_strength_is_minted_as_weakest(setup: Any) -> None:
    minter, root, clock = setup
    token = minter.mint(principal(), audience="retrieval", auth_strength="mfa", request_id="r")
    assert verifier(root, clock).verify(token).auth_strength == "password"


def test_suspended_principal_and_claim_override_are_refused(setup: Any) -> None:
    minter, _, _ = setup
    with pytest.raises(ValueError, match="suspended"):
        minter.mint(
            principal(membership_status="suspended"),
            audience="retrieval",
            auth_strength="passkey",
            request_id="r",
        )
    with pytest.raises(ValueError, match="override"):
        minter.mint(
            principal(),
            audience="retrieval",
            auth_strength="passkey",
            request_id="r",
            extra={"org_id": "x"},
        )
    with pytest.raises(ValueError, match="audience"):
        minter.mint(principal(), audience="nope", auth_strength="passkey", request_id="r")
    with pytest.raises(ValueError, match="lifetime"):
        ContextTokenMinter(Signer(LocalTrustRoot(), "gateway"), ttl=TOKEN_TTL + 1)


def test_wrong_audience_expiry_and_foreign_root_are_rejected(setup: Any) -> None:
    minter, root, clock = setup
    token = minter.mint(principal(), audience="retrieval", auth_strength="passkey", request_id="r")
    with pytest.raises(ContextTokenError):
        verifier(root, clock, aud="generation").verify(token)
    with pytest.raises(ContextTokenError):
        verifier(LocalTrustRoot(), clock).verify(token)
    clock.t += TOKEN_TTL + 10
    with pytest.raises(ContextTokenError):
        verifier(root, clock).verify(token)


def test_jti_reuse_is_rejected_on_state_changing_calls_only(setup: Any) -> None:
    minter, root, clock = setup
    v = verifier(root, clock, replay=ReplayCache())
    token = minter.mint(principal(), audience="retrieval", auth_strength="passkey", request_id="r")
    v.verify(token)
    v.verify(token)  # reads may retry
    v.verify(token, state_changing=True)
    with pytest.raises(ContextTokenError) as err:
        v.verify(token, state_changing=True)
    assert err.value.reason == "replay"


class FakeSetNx:
    """In-memory stand-in with Valkey's `SET NX EX` semantics; the real server is covered in tests/integration."""

    def __init__(self, fail: bool = False) -> None:
        self.keys: dict[str, int] = {}
        self.fail = fail

    def set(self, name: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool | None:
        del value
        if self.fail:
            raise ConnectionError("down")
        if nx and name in self.keys:
            return None
        self.keys[name] = ex or 0
        return True


def test_valkey_replay_store_keys_and_ttl() -> None:
    client = FakeSetNx()
    store = ValkeyReplayStore(client, "retrieval")
    assert store.first_use("j1", exp=1060, now=1000)
    assert not store.first_use("j1", exp=1060, now=1001)
    assert client.keys == {"ctx:jti:retrieval:j1": 65}


def test_replay_store_failure_fails_closed(setup: Any) -> None:
    minter, root, clock = setup
    v = verifier(root, clock, replay=ValkeyReplayStore(FakeSetNx(fail=True), "retrieval"))
    token = minter.mint(principal(), audience="retrieval", auth_strength="passkey", request_id="r")
    v.verify(token)  # reads never touch the store
    with pytest.raises(ContextTokenError) as err:
        v.verify(token, state_changing=True)
    assert err.value.reason == "replay store unavailable"


def test_dev_trust_root_file_is_shared_between_processes(tmp_path: Path) -> None:
    path = tmp_path / "root.pem"
    kid = generate_trust_root_pem(path)
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        generate_trust_root_pem(path)
    minting_side = trust_root_from_env(
        {"LMQA_TRUST_ROOT_PEM_FILE": str(path)}, kms_provider="openbao"
    )
    verifying_side = load_local_trust_root(path)
    assert minting_side.key_id == verifying_side.key_id == kid
    clock = Clock()
    token = ContextTokenMinter(Signer(minting_side, "gateway", clock=clock), clock=clock).mint(
        principal(), audience="identity", auth_strength="otp_mfa", request_id="r"
    )
    bundle = [(verifying_side.key_id, verifying_side.public_pem())]
    assert ContextVerifier("identity", bundle, clock=clock).verify(token).pv == 7


def test_trust_root_selection() -> None:
    with pytest.raises(ValueError, match="no trust root"):
        trust_root_from_env({}, kms_provider="openbao")
    assert isinstance(
        trust_root_from_env({}, kms_provider="openbao", allow_ephemeral=True), LocalTrustRoot
    )
    with pytest.raises(ValueError, match="kms_factory"):
        trust_root_from_env({"KMS_TRUST_ROOT_ID": "arn:k"}, kms_provider="aws")


class LocalKms:
    """Same interface as `lmqa_keys.AwsKmsProvider.sign/public_key` backed by a local P-256 key (DER outputs)."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.sign_calls = 0

    def sign(self, key_ref: str, message: bytes) -> bytes:
        del key_ref
        self.sign_calls += 1
        from cryptography.hazmat.primitives import hashes

        return self.key.sign(message, ec.ECDSA(hashes.SHA256()))

    def public_key(self, key_ref: str) -> bytes:
        del key_ref
        return self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )


def test_kms_trust_root_signs_one_certificate_per_hour() -> None:
    kms = LocalKms()
    root = trust_root_from_env(
        {"KMS_TRUST_ROOT_ID": "arn:aws:kms:k", "AWS_REGION": "eu-west-1"},
        kms_provider="aws",
        kms_factory=lambda _region: kms,
    )
    assert isinstance(root, KmsTrustRoot)
    clock = Clock()
    minter = ContextTokenMinter(Signer(root, "gateway", clock=clock), clock=clock)
    v = ContextVerifier("generation", [(root.key_id, root.public_pem())], clock=clock)
    for _ in range(50):
        v.verify(
            minter.mint(principal(), audience="generation", auth_strength="passkey", request_id="r")
        )
    assert kms.sign_calls == 1
    clock.t += 3600
    v.verify(
        minter.mint(principal(), audience="generation", auth_strength="passkey", request_id="r")
    )
    assert kms.sign_calls == 2
