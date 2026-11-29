"""Gated delivery (task 15.7; R-48.1, R-48.2, R-48.4, R-48.7, R-48.8, R-28.6).

Real validator, real signed verdicts, real gateway verification and real audit metadata checks. The database is a
recorder: it logs each statement and the commit, so the tests can show that every event left only after its
`segment.released` committed, and that nothing left after a failure. The model is a list of canned deltas.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import pytest

from citation_validator.streaming import verdict_signer, verdict_trust_roots
from gateway.stream import (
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
