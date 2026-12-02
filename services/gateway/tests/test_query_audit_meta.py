"""Buffered query release: the `query.answered` audit metadata passes the free-text guard (R-60.5), and a failed
release leaves the write-ahead row `failed`, not `streaming`.

No database: a fake scope answers the two statements `_release` runs; `lmqa_audit.append` and `AuditMeta` are real.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import lmqa_audit
from gateway_inprocess import query_flow
from gateway_inprocess.query_flow import QueryFlow

pytestmark = [pytest.mark.unit, pytest.mark.stage3]

QUESTION = "What is the notice period?"


class FakeScope:
    def __init__(self) -> None:
        self.audit_meta: list[dict[str, Any]] = []

    def execute(self, sql: str, params: list[Any] | None = None) -> Any:
        scope = self

        class Result:
            def fetchone(self) -> dict[str, Any]:
                if "audit_append" in sql:
                    assert params is not None
                    scope.audit_meta.append(params[6].obj)
                    return {"id": 1}
                return {"id": uuid.uuid4(), "created_at": datetime.now(UTC)}

        return Result()


class FakeDB:
    def __init__(self) -> None:
        self.scope = FakeScope()

    @contextlib.contextmanager
    def scoped(self, _user_id: str) -> Iterator[FakeScope]:
        yield self.scope


class FakeKeys:
    def seal_json(self, *_: Any) -> bytes:
        return b"sealed"


class FakeRetrieval:
    def current_chunks(self, *_: Any) -> dict[str, Any]:
        return {}


def _principal() -> Any:
    m = SimpleNamespace(org_id=str(uuid.uuid4()), workspace_id=str(uuid.uuid4()))
    return SimpleNamespace(user_id=str(uuid.uuid4()), membership=m)


def _flow(db: FakeDB) -> QueryFlow:
    flow = QueryFlow.__new__(QueryFlow)
    flow._db = db  # type: ignore[assignment]
    flow._retrieval = FakeRetrieval()  # type: ignore[assignment]
    flow.keys = FakeKeys()  # type: ignore[assignment]
    return flow


def test_answered_audit_meta_carries_no_question_or_call_text() -> None:
    db = FakeDB()
    pipeline = {
        "queries": 1,
        "candidates": 0,
        "embedding_models": ["gemini-embedding-001"],
        "draft_ms": 12,
        # what `_ask` adds: display text keyed by step; "question" names a content field
        "calls": {"question": "#3 · starts on key ab12", "draft": "gemini-2.5-flash · key ab12"},
    }
    _flow(db)._release(
        _principal(),
        QUESTION,
        QUESTION,
        (str(uuid.uuid7()), None),
        {},
        [],
        False,
        [],
        "gemini-2.5-flash",
        None,
        0,
        0,
        time.monotonic(),
        pipeline,
    )
    [meta] = db.scope.audit_meta
    assert "calls" not in meta["retrieval"]
    assert meta["retrieval"]["queries"] == 1
    assert QUESTION not in repr(meta)


def test_audit_failure_marks_the_write_ahead_row_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    flow = _flow(FakeDB())
    flow._s = SimpleNamespace(quota=lambda: None)  # type: ignore[assignment]
    qid = str(uuid.uuid7())
    failed: list[str] = []

    @contextlib.contextmanager
    def one_question(_quota: Any) -> Iterator[int]:
        yield 1

    def ask(*args: Any) -> dict[str, Any]:
        args[-1].append(qid)  # the write-ahead row exists
        lmqa_audit.AuditMeta(question="x")  # raises FreeTextError, as the bad payload did
        return {}

    monkeypatch.setattr(query_flow, "quota_question", one_question)
    monkeypatch.setattr(flow, "_ask", ask)
    monkeypatch.setattr(flow, "_fail", lambda _p, query_id: failed.append(query_id))
    with pytest.raises(lmqa_audit.FreeTextError):
        flow.ask(_principal(), QUESTION)
    assert failed == [qid]
