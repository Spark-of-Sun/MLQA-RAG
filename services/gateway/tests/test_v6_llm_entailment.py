"""V6 by LLM entailment while `pinned_nli_validator` is off (gateway_inprocess.entailment, generation.entailment).

The LLM is a fake client: no network call, and the local NLI model is never loaded.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from citation_validator.validator import judge_sentence
from gateway_inprocess import entailment
from gateway_inprocess.entailment import LLMEntailmentJudge, v6_judge
from generation import LLMError
from generation.entailment import MAX_OUTPUT_TOKENS, LLMEntailment, entailment_settings
from generation.llm_client import Completion
from lmqa_models import citations
from lmqa_models.contracts import features
from lmqa_models.rag import Source
from lmqa_models.settings import RERANK_TIMEOUT_SECONDS, Settings

pytestmark = [pytest.mark.unit, pytest.mark.stage7]

TEXT = "The notice period is 30 days. Either party may terminate the agreement for convenience."
SENTENCE = "Either party may terminate for convenience."


class FakeClient:
    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def generate_json(self, **kw: Any) -> Completion:
        self.calls.append(kw)
        if isinstance(self.reply, Exception):
            raise self.reply
        return Completion(self.reply, 10, 5, "gemini-2.5-flash-lite", "k1")


def _ledger() -> dict[str, Source]:
    alias = citations.alias(1)
    return {
        alias: Source(
            chunk_id=str(uuid.uuid4()),
            document_id=str(uuid.uuid4()),
            document_title="Services Agreement",
            section="9.2",
            page_start=1,
            page_end=1,
            text=TEXT,
            sha256=hashlib.sha256(TEXT.encode()).hexdigest(),
            token_count=20,
            score=0.9,
            alias=alias,
        )
    }


def _judge(reply: Any) -> tuple[LLMEntailmentJudge, FakeClient]:
    client = FakeClient(reply)
    return LLMEntailmentJudge(LLMEntailment(Settings(), client=client)), client


def _v6(verdict: Any) -> Any:
    return next(c for c in verdict.checks if c.code == "V6")


def test_supported_sentence_passes_v6_and_v8_with_a_highlight() -> None:
    judge, client = _judge({"verdicts": [{"claim": 1, "supported": True, "reason": "stated"}]})
    ledger = _ledger()
    v = judge_sentence(0, SENTENCE, ["chunk_1"], ledger, judge)
    assert v.ok and _v6(v).ok
    (start, end) = v.spans["chunk_1"][0]
    assert "terminate" in TEXT[start:end]  # the window sharing the most words with the sentence
    assert "chunk_1" in client.calls[0]["user"] and SENTENCE in client.calls[0]["user"]


@pytest.mark.parametrize(
    "reply",
    [
        {"verdicts": [{"claim": 1, "supported": False, "reason": "adds a condition"}]},
        {"verdicts": [{"claim": 1, "supported": "true", "reason": "not a boolean"}]},
        {"verdicts": [{"claim": 2, "supported": True, "reason": "another claim"}]},
        {"unexpected": "shape"},
    ],
)
def test_anything_but_an_explicit_supported_fails_v6(reply: Any) -> None:
    judge, _ = _judge(reply)
    v = judge_sentence(0, SENTENCE, ["chunk_1"], _ledger(), judge)
    assert not v.ok and not _v6(v).ok
    assert [c.code for c in v.checks][-1] == "V6"  # V8 is not reached


@pytest.mark.parametrize(
    "error", [LLMError("daily quota used up"), TimeoutError("timed out"), ValueError("bad")]
)
def test_an_llm_failure_fails_v6_closed(error: Exception) -> None:
    judge, _ = _judge(error)
    v = judge_sentence(0, SENTENCE, ["chunk_1"], _ledger(), judge)
    assert not v.ok
    assert "unavailable" in _v6(v).detail


@pytest.fixture
def nli_flag(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    def set_flag(on: bool) -> None:
        monkeypatch.setenv("APP_ENV", "local")
        monkeypatch.setenv("FEATURE_PINNED_NLI_VALIDATOR", "on" if on else "off")
        features.cache_clear()

    yield set_flag
    features.cache_clear()


def test_the_flag_selects_the_judge(nli_flag: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    s = replace(
        Settings(),
        llm_model="gemini-2.5-flash",
        llm_fallback_models=("gemini-2.5-flash-lite",),
        quota_tracking=False,
    )
    nli_flag(False)
    assert isinstance(v6_judge(s), LLMEntailmentJudge)
    cheap = entailment_settings(s)
    assert cheap.llm_models == ["gemini-2.5-flash-lite", "gemini-2.5-flash"]  # weakest first
    assert cheap.llm_timeout_seconds <= RERANK_TIMEOUT_SECONDS
    assert cheap.output_cap == MAX_OUTPUT_TOKENS

    pinned = object()
    monkeypatch.setattr(entailment, "pinned_judge", lambda *_: pinned)  # never loads the model
    nli_flag(True)
    assert v6_judge(s) is pinned
