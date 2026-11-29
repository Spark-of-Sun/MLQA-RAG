# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""Signed verdicts (R-48.5, R-48.6): the validator's certified ephemeral key signs (request_id, sentence SHA-256,
outcome, checks); the gateway's check rejects any tampered field, foreign key, expired or revoked certificate and
any verdict replayed into another request or sentence."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
from pathlib import Path

import jwt
import pytest

from citation_validator.streaming import (
    SignedVerdict,
    StreamValidator,
    VerdictError,
    check_verdict,
    sign_verdict,
    verdict_signer,
    verdict_signer_from_env,
    verdict_trust_roots,
    verify_verdict,
)
from citation_validator.validator import sha256_text
from lmqa_auth.context import (
    LocalTrustRoot,
    Signer,
    generate_trust_root_pem,
    load_local_trust_root,
)
from lmqa_models import citations as c
from lmqa_models.rag import Source

pytestmark = [pytest.mark.unit, pytest.mark.stage7]

RID = "req-1"
TEXT = "Either party may terminate on thirty days' notice."
NOW = 1_700_000_000


def _roots(root: LocalTrustRoot) -> dict[str, object]:
    return dict(verdict_trust_roots([(root.key_id, root.public_pem())]))


def _verdict(*, ok: bool = True, text: str = TEXT, seq: int = 1) -> SignedVerdict:
    checks = [{"code": f"V{i}", "label": "", "ok": True, "detail": ""} for i in range(1, 9)]
    if not ok:
        checks[5] = {**checks[5], "ok": False}
    return SignedVerdict(
        seq=seq,
        text=text,
        sha256=sha256_text(text),
        ok=ok,
        refusal=False,
        citations=[
            {"alias": "chunk_1", "chunk_id": "id-1", "chunk_sha256": "ab" * 32, "spans": []}
        ],
        checks=checks,
    )


def _signed(signer: Signer, v: SignedVerdict, request_id: str = RID) -> SignedVerdict:
    v.token = sign_verdict(signer, request_id, v, clock=lambda: NOW)
    return v


@pytest.fixture
def root() -> LocalTrustRoot:
    return LocalTrustRoot()


@pytest.fixture
def signer(root: LocalTrustRoot) -> Signer:
    return verdict_signer(root, clock=lambda: NOW)


def test_round_trip_binds_request_hash_outcome_and_checks(
    root: LocalTrustRoot, signer: Signer
) -> None:
    v = _signed(signer, _verdict())
    signed = check_verdict(v, request_id=RID, roots=_roots(root), seq=1, now=NOW)
    assert signed.outcome == "pass" and signed.releasable
    assert signed.sentence_sha256 == hashlib.sha256(TEXT.encode()).hexdigest()
    assert signed.checks == {f"V{i}": True for i in range(1, 9)}
    claims = jwt.decode(v.token, options={"verify_signature": False})
    assert {"rid", "sha256", "outcome", "checks"} <= set(claims)

    failing = _signed(signer, _verdict(ok=False, seq=2))
    signed = check_verdict(failing, request_id=RID, roots=_roots(root), seq=2, now=NOW)
    assert signed.outcome == "fail" and not signed.releasable and signed.checks["V6"] is False


@pytest.mark.parametrize(
    "tamper",
    [
        lambda v: dataclasses.replace(v, ok=True),  # flip a failing verdict to passing
        lambda v: dataclasses.replace(v, text="Neither party may terminate."),  # other sentence
        lambda v: dataclasses.replace(v, sha256=sha256_text("other")),
        lambda v: dataclasses.replace(v, checks=[{**ch, "ok": True} for ch in v.checks]),
        lambda v: dataclasses.replace(
            v, citations=[{**v.citations[0], "chunk_id": "id-9"}]
        ),  # another chunk
    ],
)
def test_tampered_carrier_field_is_rejected(root: LocalTrustRoot, signer: Signer, tamper) -> None:
    v = _signed(signer, _verdict(ok=False))
    with pytest.raises(VerdictError):
        check_verdict(tamper(v), request_id=RID, roots=_roots(root), seq=1, now=NOW)


def test_tampered_signed_claims_are_rejected(root: LocalTrustRoot, signer: Signer) -> None:
    v = _signed(signer, _verdict(ok=False))
    head, payload, sig = v.token.split(".")
    claims = jwt.decode(v.token, options={"verify_signature": False})
    body = json.dumps({**claims, "outcome": "pass"}, separators=(",", ":")).encode()
    forged = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    assert forged != payload
    with pytest.raises(VerdictError):
        verify_verdict(
            f"{head}.{forged}.{sig}", request_id=RID, text=TEXT, roots=_roots(root), now=NOW
        )


def test_wrong_key_or_identity_is_rejected(root: LocalTrustRoot) -> None:
    foreign = verdict_signer(LocalTrustRoot(), clock=lambda: NOW)
    v = _signed(foreign, _verdict())
    with pytest.raises(VerdictError):
        check_verdict(v, request_id=RID, roots=_roots(root), seq=1, now=NOW)

    gateway = Signer(root, "gateway", clock=lambda: NOW)
    with pytest.raises(ValueError, match="citation_validator"):
        sign_verdict(gateway, RID, _verdict())
    # A token hand-built with the gateway's certified key (same trust root) is still refused.
    key, cert = gateway.current()
    good = _signed(verdict_signer(root, clock=lambda: NOW), _verdict())
    claims = jwt.decode(good.token, options={"verify_signature": False})
    hdr = jwt.get_unverified_header(good.token)
    token = jwt.encode(
        claims, key, algorithm="ES256", headers={**hdr, "kid": cert.kid, "x5c_lmqa": cert.encode()}
    )
    with pytest.raises(VerdictError):
        verify_verdict(token, request_id=RID, text=TEXT, roots=_roots(root), now=NOW)


def test_expired_or_revoked_certificate_is_rejected(root: LocalTrustRoot) -> None:
    signer = Signer(root, "citation_validator", cert_ttl=600, clock=lambda: NOW)
    v = _signed(signer, _verdict())
    check_verdict(v, request_id=RID, roots=_roots(root), seq=1, now=NOW + 599)
    with pytest.raises(VerdictError):
        check_verdict(v, request_id=RID, roots=_roots(root), seq=1, now=NOW + 601)
    _, cert = signer.current()
    with pytest.raises(VerdictError):
        check_verdict(v, request_id=RID, roots=_roots(root), seq=1, now=NOW, revoked={cert.kid})


def test_replay_across_requests_or_sentences_is_rejected(
    root: LocalTrustRoot, signer: Signer
) -> None:
    v = _signed(signer, _verdict(seq=3), request_id="req-A")
    check_verdict(v, request_id="req-A", roots=_roots(root), seq=3, now=NOW)
    with pytest.raises(VerdictError):
        check_verdict(v, request_id="req-B", roots=_roots(root), seq=3, now=NOW)
    with pytest.raises(VerdictError):
        check_verdict(v, request_id="req-A", roots=_roots(root), seq=4, now=NOW)


def test_stream_validator_verdicts_verify_end_to_end(root: LocalTrustRoot) -> None:
    text = "Either party may terminate this Agreement upon thirty (30) days' prior written notice."
    src = Source(
        chunk_id="id-1",
        document_id="doc",
        document_title="Services Agreement",
        section="9.2",
        page_start=4,
        page_end=4,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        token_count=10,
        score=1.0,
        alias=c.alias(1),
    )
    sv = StreamValidator(
        RID, {src.alias: src}, lambda _ids: {"id-1": src.sha256}, verdict_signer(root)
    )
    verdicts = [*sv.feed(text.rstrip(".") + " [chunk_1]."), *sv.finish()]
    assert verdicts
    for seq, v in enumerate(verdicts, start=1):
        signed = check_verdict(v, request_id=RID, roots=_roots(root), seq=seq)
        assert signed.outcome == "fail"  # V6 fails closed without the pinned NLI model
        assert signed.checks.get("V6") is False


def test_signer_from_env_uses_pem_file_or_explicit_fallback(tmp_path: Path) -> None:
    pem = tmp_path / "root.pem"
    kid = generate_trust_root_pem(pem)
    signer = verdict_signer_from_env({"LMQA_TRUST_ROOT_PEM_FILE": str(pem)}, kms_provider="openbao")
    v = _verdict()
    v.token = sign_verdict(signer, RID, v)
    public = load_local_trust_root(
        pem
    )  # another process loading the same file agrees on the root kid
    assert public.key_id == kid
    check_verdict(v, request_id=RID, roots=_roots(public), seq=1)

    with pytest.raises(ValueError, match="no trust root"):
        verdict_signer_from_env({}, kms_provider="openbao")
    assert verdict_signer_from_env({}, kms_provider="openbao", allow_ephemeral=True)
