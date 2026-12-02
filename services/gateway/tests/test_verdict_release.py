"""Gateway release gate (R-48.6): a sentence whose verdict does not verify is never written, audited or emitted.

`SentenceStream._release` checks the verdict before it opens a database scope, so the guard database below proves
that nothing was written; `run` turns the VerdictError (a ContextTokenError) into an `error` event and stops.
"""

from __future__ import annotations

import dataclasses
from typing import Any, cast

import pytest

from citation_validator.streaming import (
    SignedVerdict,
    VerdictError,
    sign_verdict,
    verdict_signer,
    verdict_trust_roots,
)
from citation_validator.validator import sha256_text
from gateway_inprocess.stream import SentenceStream, StreamDeps, _Run
from lmqa_auth.context import ContextTokenError, LocalTrustRoot, Signer
from lmqa_models.principal import Membership, Principal

pytestmark = [pytest.mark.unit, pytest.mark.stage7]

RID = "req-1"
TEXT = "Either party may terminate on thirty days' notice."
PRINCIPAL = Principal(
    "u-1",
    "auth0|u-1",
    None,
    None,
    Membership("m-1", "tenant", "active", "o-1", "Org", "firm", "active", "w-1", "WS", "active"),
)
CASES = [
    "tampered field",
    "wrong key",
    "replay from another request",
    "replay at another sentence",
    "revoked certificate",
]


class _GuardDb:
    """Records any attempt to open a scope; the release gate must reject before the first write."""

    def __init__(self) -> None:
        self.opened = 0

    def scoped(self, user_id: str) -> Any:
        del user_id
        self.opened += 1
        raise AssertionError("database touched")


def _verdict(signer: Signer, request_id: str = RID, seq: int = 1) -> SignedVerdict:
    v = SignedVerdict(
        seq=seq,
        text=TEXT,
        sha256=sha256_text(TEXT),
        ok=True,
        refusal=False,
        citations=[],
        checks=[{"code": f"V{i}", "label": "", "ok": True, "detail": ""} for i in range(1, 9)],
    )
    v.token = sign_verdict(signer, request_id, v)
    return v


def _stream(root: LocalTrustRoot, db: _GuardDb, revoked: set[str] | None = None) -> SentenceStream:
    deps = StreamDeps(
        settings=cast("Any", None),
        db=cast("Any", db),
        retrieval=None,
        validator_signer=verdict_signer(root),
        trust_roots=dict(verdict_trust_roots([(root.key_id, root.public_pem())])),
        register_stream=lambda _uid, _cancel: lambda: None,
        keys=cast("Any", None),
        revoked_signers=revoked or set(),
    )
    return SentenceStream(deps)


def _release(stream: SentenceStream, verdict: SignedVerdict, seq: int = 1) -> list[bytes]:
    run = _Run("q-1", RID, "question", 1)
    out = list(stream._release(PRINCIPAL, run, seq, verdict))
    assert not run.released
    return out


def _case(root: LocalTrustRoot, case: str) -> tuple[SignedVerdict, int, set[str]]:
    own = verdict_signer(root)
    good = _verdict(own)
    _, cert = own.current()
    cases = {
        "tampered field": (
            dataclasses.replace(good, text="Neither party may terminate."),
            1,
            set(),
        ),
        "wrong key": (_verdict(verdict_signer(LocalTrustRoot())), 1, set()),
        "replay from another request": (_verdict(own, request_id="req-other"), 1, set()),
        "replay at another sentence": (good, 2, set()),
        "revoked certificate": (good, 1, {cert.kid}),
    }
    return cases[case]


@pytest.mark.parametrize("case", CASES)
def test_unverified_verdict_releases_and_writes_nothing(case: str) -> None:
    root = LocalTrustRoot()
    verdict, seq, revoked = _case(root, case)
    db = _GuardDb()
    with pytest.raises(VerdictError) as err:
        _release(_stream(root, db, revoked), verdict, seq)
    assert isinstance(err.value, ContextTokenError)  # `run` stops the stream on this type
    assert db.opened == 0


def test_expired_certificate_releases_and_writes_nothing() -> None:
    root = LocalTrustRoot()
    old = Signer(root, "citation_validator", cert_ttl=600, clock=lambda: 1_700_000_000.0)
    verdict = _verdict(old)
    db = _GuardDb()
    # The gateway verifies against the wall clock, long after this certificate expired.
    with pytest.raises(VerdictError) as err:
        _release(_stream(root, db), verdict)
    assert err.value.reason == "verdict certificate expired"
    assert db.opened == 0


def test_verified_verdict_goes_on_to_the_write_ahead_audit() -> None:
    """Control for the cases above: a valid verdict passes the gate and reaches the database."""
    root = LocalTrustRoot()
    db = _GuardDb()
    with pytest.raises(AssertionError, match="database touched"):
        _release(_stream(root, db), _verdict(verdict_signer(root)))
    assert db.opened == 1
