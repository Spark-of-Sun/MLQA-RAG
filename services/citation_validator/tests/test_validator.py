# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""Validator V1 to V8 only (task 15.1; R-43, R-47, R-100; DEV-05, DEV-06).

V6 uses a small deterministic fake scorer through the real `NliJudge` (windows, fixed batch size, thresholds);
the production `NliModel` is exercised only for its fail-closed paths, since no weights are provisioned in tests.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from citation_validator.nli import (
    FLOORS,
    NliConfig,
    NliJudge,
    NliScore,
    NliUnavailableError,
    load_config,
    pinned_judge,
    windows,
)
from citation_validator.normalize import missing_tokens
from citation_validator.validator import build_result, recheck_integrity, validate
from lmqa_models import citations as c
from lmqa_models.rag import CANONICAL_REFUSAL, Source

pytestmark = [pytest.mark.unit, pytest.mark.stage7]

CFG = NliConfig(threshold=0.9, contradiction_max=0.1, batch_size=4, max_tokens=64, window_chars=120)
TERMINATION = (
    "This Agreement starts on 5 March 2024. Either party may terminate this Agreement upon thirty (30) days' "
    "prior written notice. The fee is $1,250.00 per month."
)
DOSAGE = "Administer 500 mg of amoxicillin three times daily. Maximum daily dose is 3 g."


class FakeScorer:
    """Entailed when every word of 4+ letters of the hypothesis occurs in the premise; records batch sizes."""

    def __init__(self) -> None:
        self.batches: list[int] = []

    def score_batch(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        self.batches.append(len(pairs))
        out: list[NliScore] = []
        for premise, hypothesis in pairs:
            words = set(re.findall(r"[a-z]{4,}", hypothesis.lower()))
            ok = bool(words) and words <= set(re.findall(r"[a-z]{4,}", premise.lower()))
            out.append(NliScore(0.97, 0.01) if ok else NliScore(0.05, 0.02))
        return out


def _source(
    n: int, text: str, *, title: str = "Services Agreement", page: int | None = 4
) -> Source:
    return Source(
        chunk_id=f"id-{n}",
        document_id="doc",
        document_title=title,
        section="9.2",
        page_start=page,
        page_end=page,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        token_count=10,
        score=1.0,
        alias=c.alias(n),
    )


def _ledger(*texts: str) -> dict[str, Source]:
    return {s.alias: s for s in (_source(i, t) for i, t in enumerate(texts, start=1))}


def _judge() -> NliJudge:
    return NliJudge(FakeScorer(), CFG)


def _one(text: str, cites: list[str], ledger: dict[str, Source], nli: NliJudge | None = None):
    _, verdicts = validate(
        {"answerable": True, "sentences": [{"text": text, "citations": cites}]},
        ledger,
        nli if nli is not None else _judge(),
    )
    return verdicts[0]


def _failed(v) -> str:
    return next(ch.code for ch in v.checks if not ch.ok)


# ------------------------------------------------------------------------------------------------ V1 to V8
def test_a_supported_sentence_passes_exactly_v1_to_v8() -> None:
    v = _one(
        "Either party may terminate this Agreement upon thirty (30) days' prior written notice [chunk_1].",
        [],
        _ledger(TERMINATION),
    )
    assert v.ok, v.checks
    assert [ch.code for ch in v.checks] == ["V4", "V1", "V2", "V3", "V5", "V6", "V8"]
    assert {ch.code for ch in v.checks} <= {f"V{i}" for i in range(1, 9)}  # no Q or L


def test_v1_rejects_tags_that_are_not_exactly_chunk_n() -> None:
    ledger = _ledger(TERMINATION)
    for bad in ("[chunk_01]", "[Chunk_1]", "[S1]", "[chunk_1, chunk_2]"):
        assert _failed(_one(f"Notice is thirty (30) days {bad}.", [], ledger)) == "V1", bad
    assert _failed(_one("Notice is thirty (30) days.", ["S1"], ledger)) == "V1"


def test_v2_rejects_an_alias_outside_this_requests_ledger() -> None:
    assert _failed(_one("Notice is thirty (30) days [chunk_7].", [], _ledger(TERMINATION))) == "V2"


def test_v3_rejects_a_chunk_whose_text_no_longer_matches_the_ledger_hash() -> None:
    ledger = _ledger(TERMINATION)
    s = ledger["chunk_1"]
    ledger["chunk_1"] = Source(**{**s.__dict__, "text": s.text.replace("thirty (30)", "ten (10)")})
    assert _failed(_one("Notice is thirty (30) days [chunk_1].", [], ledger)) == "V3"
    # and at release, against the hashes re-read under RLS
    ok = _ledger(TERMINATION)
    v = _one(
        "Either party may terminate this Agreement upon thirty (30) days' prior written notice [chunk_1].",
        [],
        ok,
    )
    recheck_integrity([v], ok, {"id-1": "0" * 64})
    assert _failed(v) == "V3"


def test_v4_rejects_an_uncited_sentence_but_exempts_headings() -> None:
    ledger = _ledger(TERMINATION)
    assert _failed(_one("Either party may terminate this Agreement.", [], ledger)) == "V4"
    heading = _one("## Termination", [], ledger)
    assert heading.ok and heading.heading
    assert (
        build_result(True, [heading], ledger)["outcome"] == "refused"
    )  # a heading alone is no answer


def test_v5_normalizes_and_rejects_values_absent_from_the_cited_chunk() -> None:
    ledger = _ledger(TERMINATION)
    good = "The fee is $1250 per month [chunk_1]."
    assert _one(good, [], ledger).ok
    assert _failed(_one("The fee is $1,500.00 per month [chunk_1].", [], ledger)) == "V5"


def test_v5_normalizer_units_separators_and_dates() -> None:
    assert missing_tokens("Dose 0.5 g [x].", DOSAGE) == []
    assert missing_tokens("Dose 500mg.", DOSAGE) == []
    assert missing_tokens("Dose 500 g.", DOSAGE) == ["500 g"]
    assert missing_tokens("Max 3000 mg daily.", DOSAGE) == []
    assert missing_tokens("Fee USD 1,250 monthly.", TERMINATION) == []
    assert missing_tokens("Fee 1\u202f250 dollars.", TERMINATION) == []
    for date in ("March 5, 2024", "2024-03-05", "Mar. 5th, 2024", "05/03/2024", "March 2024"):
        assert missing_tokens(f"It starts {date}.", TERMINATION) == [], date
    assert missing_tokens("It starts March 6, 2024.", TERMINATION) == ["March 6, 2024"]
    assert missing_tokens("See § 9.2(b) and 12%.", "Section 9.2(b): rate 12 percent.") == []
    assert missing_tokens("See Section 4.1.", "Section 9.2 applies.") == ["Section 4.1"]


def test_v6_uses_the_pinned_judge_and_fails_closed_without_a_model() -> None:
    ledger = _ledger(TERMINATION)
    unsupported = _one("Either party may cancel this Agreement immediately [chunk_1].", [], ledger)
    assert _failed(unsupported) == "V6"
    closed = _one(
        "Either party may terminate this Agreement upon thirty (30) days' prior written notice [chunk_1].",
        [],
        ledger,
        NliJudge(None, None, "NLI_MODEL_HASH is not set"),
    )
    assert _failed(closed) == "V6"
    assert "not provisioned" in closed.first_failure


def test_v6_multi_chunk_sentence_is_judged_on_concatenated_windows() -> None:
    ledger = _ledger("Penicillin allergy recorded.", "Amoxicillin prescribed daily.")
    v = _one(
        "Penicillin allergy recorded; amoxicillin prescribed daily [chunk_1][chunk_2].", [], ledger
    )
    assert v.ok, v.checks
    assert set(v.spans) == {"chunk_1", "chunk_2"}


def test_v6_scores_in_fixed_size_batches_and_is_deterministic() -> None:
    scorer = FakeScorer()
    judge = NliJudge(scorer, CFG)
    long_text = " ".join(
        f"Clause {i} requires written notice of termination." for i in range(1, 12)
    )
    first = judge.judge("Written notice of termination is required.", [("chunk_1", long_text)])
    second = judge.judge("Written notice of termination is required.", [("chunk_1", long_text)])
    assert first == second
    assert scorer.batches and set(scorer.batches) == {CFG.batch_size}
    assert (
        len(windows(long_text, CFG.window_chars)) > CFG.batch_size
    )  # more than one batch was needed


def test_v7_accepts_only_the_exact_canonical_refusal() -> None:
    ledger = _ledger(TERMINATION)
    assert _one(CANONICAL_REFUSAL, [], ledger).ok
    assert _failed(_one(CANONICAL_REFUSAL, ["chunk_1"], ledger)) == "V7"
    assert _failed(_one(f"Fees are due, but {CANONICAL_REFUSAL.lower()}", [], ledger)) == "V7"
    scoped = _one("The provided documents do not address late fees.", [], ledger)
    assert _failed(scoped) == "V4"  # the MVP "scoped refusal" form is gone (DEV-06)


def test_v7_partial_answer_then_refusal_and_full_refusal() -> None:
    ledger = _ledger(TERMINATION)
    good = {"text": "The fee is $1,250.00 per month [chunk_1].", "citations": []}
    bad = {"text": "The fee doubles in 2025 [chunk_1].", "citations": []}
    refusal = {"text": CANONICAL_REFUSAL, "citations": []}
    _, vs = validate({"answerable": True, "sentences": [good, refusal]}, ledger, _judge())
    assert build_result(True, vs, ledger)["outcome"] == "partial"
    _, vs = validate({"answerable": True, "sentences": [bad]}, ledger, _judge())
    result = build_result(True, vs, ledger)
    assert result["outcome"] == "refused"
    assert result["segments"][0] == {"type": "refusal", "text": CANONICAL_REFUSAL}


def test_v8_requires_document_page_and_highlighted_span() -> None:
    sentence = "The fee is $1,250.00 per month [chunk_1]."
    no_page = {"chunk_1": _source(1, TERMINATION, page=None)}
    assert _failed(_one(sentence, [], no_page)) == "V8"
    ledger = _ledger(TERMINATION)
    v = _one(sentence, [], ledger)
    assert v.ok
    (start, end) = v.spans["chunk_1"][0]
    assert TERMINATION[start:end] == "The fee is $1,250.00 per month."
    cite = build_result(True, [v], ledger)["citations"][0]
    assert (
        cite["document_title"] and cite["page_start"] == 4 and cite["highlights"] == [[start, end]]
    )


def test_v8_needs_no_page_for_a_document_without_pages() -> None:
    # TXT, HTML, XML and DOCX chunks have no page (documents.page_count is null): title, text and span resolve them.
    sentence = "The fee is $1,250.00 per month [chunk_1]."
    pageless = {"chunk_1": replace(_source(1, TERMINATION, page=None), paginated=False)}
    v = _one(sentence, [], pageless)
    assert v.ok, v.checks
    assert build_result(True, [v], pageless)["citations"][0]["page_start"] is None
    untitled = {"chunk_1": replace(pageless["chunk_1"], document_title="")}
    assert _failed(_one(sentence, [], untitled)) == "V8"


# ------------------------------------------------------------------------------------------------ NLI config
def test_nli_settings_come_from_eval_floors() -> None:
    cfg = load_config(FLOORS)
    assert 0 < cfg.threshold <= 1 and cfg.batch_size >= 1 and cfg.max_tokens > 0


def test_missing_floors_table_or_hash_fails_closed(tmp_path: Path) -> None:
    empty = tmp_path / "floors.toml"
    empty.write_text("[retrieval]\nmrr = 0.6\n")
    with pytest.raises(NliUnavailableError):
        load_config(empty)
    judge = pinned_judge(tmp_path, None)  # no NLI_MODEL_HASH, no weights
    assert judge.scorer is None
    assert not judge.judge("x", [("chunk_1", "x")]).supported
    judge = pinned_judge(tmp_path, "ab" * 32)  # hash set, weights absent from the cache
    assert judge.scorer is None and "not in the model cache" in judge.unavailable
