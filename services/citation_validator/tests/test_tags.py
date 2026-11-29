# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""The validator parses citation tags only through `lmqa_models.citations` (R-47.1 V1, DEV-07)."""

from __future__ import annotations

import hashlib

import pytest

from citation_validator.streaming import SentenceSegmenter, split_tags
from citation_validator.validator import clean_sentence, validate
from lmqa_models import citations as c
from lmqa_models.rag import Source

pytestmark = [pytest.mark.unit, pytest.mark.stage6]


def _source(n: int, text: str) -> Source:
    return Source(
        chunk_id=f"id-{n}",
        document_id="doc",
        document_title="Services Agreement",
        section="9.2",
        page_start=4,
        page_end=4,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        token_count=10,
        score=1.0,
        alias=c.alias(n),
    )


def test_validator_v1_uses_shared_grammar() -> None:
    text = "Either party may terminate this Agreement upon thirty (30) days' prior written notice."
    ledger = {s.alias: s for s in [_source(1, text)]}
    quote = "Either party may terminate this Agreement upon thirty (30) days"
    ok = {
        "text": "Either party may terminate the Agreement on thirty (30) days' notice [chunk_1].",
        "citations": [{"source": "chunk_1", "quote": quote}],
    }
    legacy = {
        "text": "Either party may terminate on thirty (30) days' notice.",
        "citations": [{"source": "S1", "quote": quote}],
    }
    _, verdicts = validate({"answerable": True, "sentences": [ok, legacy]}, ledger)
    v1 = {ch.code: ch.ok for ch in verdicts[0].checks}
    assert v1["V1"], verdicts[
        0
    ].checks  # V6 then fails closed here: no NLI judge is passed (task 15.1)
    assert verdicts[0].text.endswith("notice.")
    assert not verdicts[1].ok
    assert verdicts[1].checks[-1].code == "V1"


def test_streaming_split_and_segmenter_use_chunk_tags() -> None:
    seg = SentenceSegmenter()
    out = seg.feed("Notice is 30 days [chunk_2]. A fee of $1,250.00 applies [chunk_0]. Next")
    assert out == ["Notice is 30 days [chunk_2].", "A fee of $1,250.00 applies [chunk_0]."]
    assert split_tags(out[0]) == ("Notice is 30 days.", ["chunk_2"], [])
    assert split_tags(out[1]) == ("A fee of $1,250.00 applies.", [], ["[chunk_0]"])
    assert clean_sentence("Paid within 30 days [chunk_1][chunk_4].") == "Paid within 30 days."
