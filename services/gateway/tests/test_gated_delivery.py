"""Gated delivery (task 15.7; R-48.1, R-48.2, R-48.4, R-48.7, R-48.8, R-28.6) and Property 28 (task 15.8).

Real validator, real signed verdicts, real gateway verification and real audit metadata checks. The database is a
recorder: it logs each statement and the commit, so the tests can show that every event left only after its
`segment.released` committed, and that nothing left after a failure. The model is a list of canned deltas.

The Property 28 test replaces the validator transport with a script of verdicts (signed by the real signer, or
unsigned, forged, tampered, or bound to another request, position or sentence) and records the resume buffer.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from citation_validator.streaming import (
    SignedVerdict,
    VerdictError,
    check_verdict,
    sign_verdict,
    verdict_signer,
    verdict_trust_roots,
)
from citation_validator.validator import sha256_text
from gateway.resume import EventLog
from gateway_inprocess.stream import (
    STRIP_MARKER,
    PrincipalChanged,
    RegenerateExhaustedError,
    SentenceStream,
    StreamDeps,
    _Run,
)
from generation.streaming import StreamState
from lmqa_auth.context import LocalTrustRoot
from lmqa_models.principal import Membership, Principal
from lmqa_models.rag import CANONICAL_REFUSAL

pytestmark = [pytest.mark.unit, pytest.mark.stage7]

ORG, WS = "0190f1a2-0000-7000-8000-000000000001", "0190f1a2-0000-7000-8000-000000000002"
QID = "0190f1a2-0000-7000-8000-000000000003"
P = Principal(
    "u-1",
    "auth0|u-1",
    None,
    None,
    Membership("m-1", "tenant", "active", ORG, "Org", "firm", "active", WS, "WS", "active"),
)
FAILING = "The fee is ten dollars. "  # uncited: fails V4


class _Result:
    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def fetchone(self) -> dict[str, Any]:
        return self._row

    def fetchall(self) -> list[dict[str, Any]]:
        return [self._row]


class _Scope:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def execute(self, sql: str, params: Any = None) -> _Result:
        del params
        words = sql.split()
        name = words[2] if words[1] == "into" else words[1]
        word = "pv" if "app_principal_version" in sql else name.split("(", maxsplit=1)[0]
        if word == "audit_append" and self._db.fail_audit:
            raise RuntimeError("audit write failed")
        self._db.log.append(word)
        return _Result({"id": 7, "pv": self._db.pv})


class _Db:
    def __init__(self, *, pv: int = 1, fail_audit: bool = False) -> None:
        self.log: list[str] = []
        self.pv = pv
        self.fail_audit = fail_audit

    @contextmanager
    def scoped(self, user_id: str) -> Iterator[_Scope]:
        del user_id
        yield _Scope(self)
        self.log.append("commit")  # not reached when the block raises (rollback)


class _Keys:
    def seal(self, *_: Any) -> bytes:
        return b"ct"


def _stream(db: _Db, attempts: list[str]) -> SentenceStream:
    root = LocalTrustRoot()
    script = iter(attempts)
    deps = StreamDeps(
        settings=cast("Any", None),
        db=cast("Any", db),
        retrieval=None,
        validator_signer=verdict_signer(root),
        trust_roots=dict(verdict_trust_roots([(root.key_id, root.public_pem())])),
        register_stream=lambda _uid, _cancel: lambda: None,
        keys=cast("Any", _Keys()),
        generate=lambda _org, _prompt, _state: iter([next(script)]),
    )
    return SentenceStream(deps)


def _deliver(db: _Db, on_fail: str, attempts: list[str]) -> tuple[_Run, list[str]]:
    """Run delivery; log each emitted event next to the database log, so order is visible."""
    run = _Run(QID, "req-1", "question", 1)
    gen = _stream(db, attempts)._deliver(
        P, run, cast("Any", None), cast("Any", None), StreamState(), on_fail
    )
    for chunk in gen:
        db.log.append("emit:" + chunk.decode().split("event: ")[1].split("\n")[0])
    return run, db.log


def test_strip_releases_each_sentence_after_its_audit_commit() -> None:
    db = _Db()
    run, log = _deliver(db, "strip", [CANONICAL_REFUSAL + " " + FAILING])
    write = ["pv", "audit_append", "query_segments", "commit"]
    assert log == [*write, "emit:sentence", *write, "emit:stripped"]
    assert run.released == [CANONICAL_REFUSAL]
    assert (run.refusals, run.stripped, run.outcome) == (1, 1, "refused")


def test_stripped_event_carries_marker_and_reason() -> None:
    db = _Db()
    stream = _stream(db, [FAILING])
    run = _Run(QID, "req-1", "question", 1)
    events = list(
        stream._deliver(P, run, cast("Any", None), cast("Any", None), StreamState(), "strip")
    )
    assert f'"marker":"{STRIP_MARKER}"' in events[0].decode()
    assert '"reason":"V4"' in events[0].decode()
    assert FAILING.strip() not in events[0].decode()


def test_regenerate_releases_nothing_until_an_attempt_validates() -> None:
    db = _Db()
    run, log = _deliver(db, "regenerate", [FAILING, CANONICAL_REFUSAL])
    # Attempt 1 was verified and held, never written or emitted; attempt 2 is released at seq 2.
    assert log == ["pv", "audit_append", "query_segments", "commit", "emit:sentence"]
    assert run.released == [CANONICAL_REFUSAL]
    assert run.attempts == 2


def test_regenerate_fails_after_two_retries_and_releases_nothing() -> None:
    db = _Db()
    with pytest.raises(RegenerateExhaustedError):
        _deliver(db, "regenerate", [FAILING, FAILING, FAILING, CANONICAL_REFUSAL])
    assert db.log == []


def test_audit_failure_stops_before_the_sentence_leaves() -> None:
    db = _Db(fail_audit=True)
    with pytest.raises(RuntimeError, match="audit write failed"):
        _deliver(db, "strip", [CANONICAL_REFUSAL])
    assert db.log == ["pv"]  # rolled back, nothing emitted


def test_principal_version_change_aborts_before_release() -> None:
    db = _Db(pv=2)  # admitted at pv 1
    with pytest.raises(PrincipalChanged):
        _deliver(db, "strip", [CANONICAL_REFUSAL])
    assert db.log == ["pv"]


# --- Property 28 ---------------------------------------------------------------------------------------------------

ROOT = LocalTrustRoot()
SIGNER = verdict_signer(ROOT)
FORGER = verdict_signer(LocalTrustRoot())  # same root kid, another key: not in the trust bundle
ROOTS = dict(verdict_trust_roots([(ROOT.key_id, ROOT.public_pem())]))
RID = "req-p28"
RELEASABLE = ("pass", "refusal")  # outcomes that leave as a `sentence` event
VALID = ("pass", "refusal", "heading", "fail")
BAD = ("unsigned", "forged", "tampered", "other_request", "other_seq", "other_hash", "carrier_lie")


def _carrier(text: str, seq: int, kind: str) -> SignedVerdict:
    ok = kind not in {"fail", "carrier_lie"}
    checks = [{"code": "V1", "ok": True}, {"code": "V4", "ok": ok}]
    return SignedVerdict(
        seq=seq,
        text=text,
        sha256=sha256_text(text),
        ok=ok,
        refusal=kind == "refusal",
        heading=kind == "heading",
        citations=[],
        checks=checks,
    )


def _verdict(kind: str, text: str, seq: int, rid: str) -> SignedVerdict:
    """One draft sentence's verdict as the validator transport delivers it."""
    v = _carrier(CANONICAL_REFUSAL if kind == "refusal" else text, seq, kind)
    if kind == "unsigned":
        return v
    signed = replace(v, seq=seq + 1) if kind == "other_seq" else v
    v.token = sign_verdict(
        FORGER if kind == "forged" else SIGNER,
        "req-other" if kind == "other_request" else rid,
        signed,
    )
    if kind == "tampered":
        head, body, sig = v.token.split(".")
        v.token = f"{head}.{body}.{'A' if sig[0] != 'A' else 'B'}{sig[1:]}"
    elif kind == "other_hash":
        # the carrier now holds another sentence (and its hash) than the one signed
        v.text += " Altered."
        v.sha256 = sha256_text(v.text)
    elif kind == "carrier_lie":  # a signed fail whose unsigned carrier claims a pass
        v.ok = True
        v.checks = [{"code": "V1", "ok": True}, {"code": "V4", "ok": True}]
    return v


class _ScriptedStream(SentenceStream):
    """The real gateway with a fake validator transport: each attempt yields one verdict per scripted draft,
    numbered on from the attempt's starting sequence number."""

    def __init__(
        self,
        deps: StreamDeps,
        script: list[tuple[str, str]],
        produced: list[tuple[str, SignedVerdict]],
    ) -> None:
        super().__init__(deps)
        self._script, self._produced = script, produced

    def _verdicts(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, validator: Any, deltas: Iterator[str | None]
    ) -> Iterator[SignedVerdict | None]:
        for _ in deltas:  # drain the fake model
            pass
        for i, (kind, text) in enumerate(self._script, start=1):
            v = _verdict(kind, text, validator.seq + i, validator.request_id)
            self._produced.append((kind, v))
            yield v


class _RecScope:
    def __init__(self, db: _RecDb) -> None:
        self._db = db
        self.pending: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> _Result:
        if "app_principal_version" in sql:
            return _Result({"pv": 1})
        if sql.startswith("select audit_append"):
            self._db.audits += 1
            if self._db.audits - 1 == self._db.fail_at:
                raise RuntimeError("audit write failed")
            self.pending.append(("audit", params[3], dict(params[6].obj)))
        elif "insert into query_segments" in sql:
            self.pending.append(("segment", params[1], params[5]))
        return _Result({"id": self._db.audits})


class _RecDb:
    """Ordered trail of commits (with what each committed) and, interleaved by the test, emitted events."""

    def __init__(self, fail_at: int | None) -> None:
        self.trail: list[tuple[Any, ...]] = []
        self.audits = 0
        self.fail_at = fail_at

    @contextmanager
    def scoped(self, user_id: str) -> Iterator[_RecScope]:
        del user_id
        scope = _RecScope(self)
        yield scope
        # skipped when the block raises (rollback)
        self.trail.append(("commit", tuple(scope.pending)))


class _Buffer:
    """Stands in for the Valkey resume buffer; records every frame handed to it."""

    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def append(self, p: Any, request_id: str, event_id: int, frame: bytes) -> None:
        del p, request_id, event_id
        self.frames.append(frame)


def _expected(
    kinds: list[str], texts: list[str], on_fail: str, fail_at: int | None
) -> tuple[list[tuple[str, int, str]], type[BaseException] | None]:
    """The reference model: (event, seq, text or reason) in order, and the exception that ends delivery."""
    if on_fail == "regenerate":
        if any(k in BAD for k in kinds):
            return [], VerdictError  # held verdicts are verified before anything is written
        if "fail" in kinds:
            return [], RegenerateExhaustedError  # the same script fails on every attempt
    out: list[tuple[str, int, str]] = []
    audits = 0
    for seq, (kind, text) in enumerate(zip(kinds, texts, strict=True), start=1):
        if kind in BAD:
            return out, VerdictError
        if kind == "heading":
            continue
        if audits == fail_at:
            return out, RuntimeError
        audits += 1
        if kind == "fail":
            out.append(("stripped", seq, "V4"))
        else:
            out.append(("sentence", seq, CANONICAL_REFUSAL if kind == "refusal" else text))
    return out, None


_TEXT = st.from_regex(r"[A-Z][a-z]{2,10}( [a-z]{2,8}){0,4}\.", fullmatch=True)
_KIND = st.sampled_from(["pass"] * 4 + ["fail"] * 2 + ["refusal", "heading", *BAD])


# Feature: legal-medical-qa, Property 28: Only signed passing sentences are released
@settings(max_examples=150, deadline=None)
@given(
    drafts=st.lists(st.tuples(_KIND, _TEXT), min_size=1, max_size=8, unique_by=lambda d: d[1]),
    on_fail=st.sampled_from(["strip", "regenerate"]),
    fail_at=st.none() | st.integers(min_value=0, max_value=8),
)
def test_property_28_only_signed_passing_sentences_are_released(
    drafts: list[tuple[str, str]], on_fail: str, fail_at: int | None
) -> None:
    """**Validates: Requirements 48.1, 48.3, 48.4, 48.5, 48.6**"""
    kinds, texts = [k for k, _ in drafts], [t for _, t in drafts]
    produced: list[tuple[str, SignedVerdict]] = []
    db, buffer = _RecDb(fail_at), _Buffer()
    deps = StreamDeps(
        settings=cast("Any", None),
        db=cast("Any", db),
        retrieval=None,
        validator_signer=SIGNER,
        trust_roots=ROOTS,
        register_stream=lambda _uid, _cancel: lambda: None,
        keys=cast("Any", _Keys()),
        # fake LLM: the script carries the sentences
        generate=lambda _org, _prompt, _state: iter(["draft"]),
    )
    run = _Run(QID, RID, "question", 1, events=EventLog(cast("Any", buffer), P, RID))
    emitted: list[tuple[str, int, str]] = []
    frames: list[bytes] = []
    raised: type[BaseException] | None = None
    gen = _ScriptedStream(deps, drafts, produced)._deliver(
        P, run, cast("Any", None), cast("Any", None), StreamState(), on_fail
    )
    try:
        for frame in gen:
            frames.append(frame)
            lines = frame.decode().splitlines()
            event = lines[1].removeprefix("event: ")
            data = json.loads(lines[2].removeprefix("data: "))
            emitted.append((event, data["seq"], data.get("text", data.get("reason"))))
            db.trail.append(("emit", event, data["seq"]))
    except (VerdictError, RuntimeError, RegenerateExhaustedError) as exc:
        raised = type(exc)

    # Exactly the passing sentences up to the first unverifiable verdict or audit failure; strip markers for fails.
    want, want_exc = _expected(kinds, texts, on_fail, fail_at)
    assert emitted == want
    assert raised is want_exc
    stripped = [f.decode() for f in frames if b"event: stripped" in f]
    assert all(f'"marker":"{STRIP_MARKER}"' in f for f in stripped)

    # Every `sentence` carries a verdict that verifies, for this request and position, with a passing outcome.
    by_seq = {v.seq: v for _, v in produced}
    for event, seq, text in emitted:
        if event == "sentence":
            v = by_seq[seq]
            assert v.text == text
            assert check_verdict(v, request_id=RID, roots=ROOTS, seq=seq).outcome in RELEASABLE

    # Each emitted event directly follows the commit of its own `segment.released` and query_segments row.
    for i, entry in enumerate(db.trail):
        if entry[0] != "emit":
            continue
        _, event, seq = entry
        assert i > 0 and db.trail[i - 1][0] == "commit"
        committed = db.trail[i - 1][1]
        audit = [c for c in committed if c[0] == "audit" and c[1] == "segment.released"]
        assert len(audit) == 1 and audit[0][2]["seq"] == seq
        assert ("segment", seq, audit[0][2]["kind"]) in committed
        assert (audit[0][2]["kind"] == "stripped") == (event == "stripped")

    # Nothing unverified reaches the SSE output or the resume buffer; the buffer holds exactly the emitted frames.
    assert buffer.frames == frames
    unverified = {v.text for kind, v in produced if kind not in RELEASABLE}
    for frame in frames:
        assert not any(t in frame.decode() for t in unverified)
