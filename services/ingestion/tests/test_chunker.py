"""Unit tests for the token-based chunker: 11.2 kinds, token limits, overlap and source spans (task 9.7, R-43)."""

from __future__ import annotations

import itertools

import pytest

from ingestion.chunker import (
    KINDS,
    TOKEN_MAX,
    TOKEN_MIN,
    TOKEN_TARGET_MIN,
    Chunk,
    build_chunks,
    count_tokens,
    page_texts,
)
from ingestion.parsers import Block, clause_number

pytestmark = [pytest.mark.unit, pytest.mark.stage4]


def sentence(i: int) -> str:
    return f"The licensee shall keep record number {i} of every payment made under this agreement."


def paragraph(start: int, n: int = 6) -> str:
    return " ".join(sentence(i) for i in range(start, start + n))


def assert_spans_round_trip(blocks: list[Block], chunks: list[Chunk]) -> None:
    source = page_texts(blocks)
    for c in chunks:
        assert c.spans
        assert "\n\n".join(source[s.page][s.char_start : s.char_end] for s in c.spans) == c.text
        pages = [s.page for s in c.spans if s.page is not None]
        assert (c.page_start, c.page_end) == ((min(pages), max(pages)) if pages else (None, None))
        assert c.kind in KINDS


def test_count_tokens_is_deterministic_and_additive() -> None:
    assert count_tokens("") == 0
    assert count_tokens("Hello, world.") == 4  # Hello , world .
    assert count_tokens("12345") == 2  # digit runs count per 3
    assert count_tokens("pharmacokinetics") == 2  # letter runs count per 8
    a, b = "Section 4.2 applies;", "the term ends."
    assert count_tokens(f"{a}\n\n{b}") == count_tokens(a) + count_tokens(b)


def test_clause_number() -> None:
    assert clause_number("Section 4.2 Termination. Either party may end it.") == "Section 4.2"
    assert clause_number("3.1. The fee is due.") == "3.1"
    assert clause_number("§ 12 Notices") == "§ 12"
    assert clause_number("The parties agree.") is None


def test_contract_gets_preamble_and_clause_chunks() -> None:
    blocks = [
        Block("MASTER SERVICES AGREEMENT", page=1, heading=True),
        Block(f"This agreement is made between Acme and Beta. {paragraph(0, 3)}", page=1),
        Block("ARTICLE 1 TERM", page=1, heading=True),
        Block(f"Section 1.1 Term. {paragraph(10, 4)}", page=1),
        Block(f"Section 1.2 Renewal. {paragraph(20, 4)}", page=2),
    ]
    chunks, structure = build_chunks(blocks)
    assert structure == "detected"
    assert [c.kind for c in chunks] == ["preamble", "clause", "clause"]
    assert chunks[0].section == "MASTER SERVICES AGREEMENT"
    assert [c.clause_no for c in chunks[1:]] == ["Section 1.1", "Section 1.2"]
    assert chunks[1].section_path == ("ARTICLE 1 TERM", "Section 1.1 Term")
    assert chunks[1].text.startswith("ARTICLE 1 TERM\n\nSection 1.1 Term.")
    assert (chunks[2].page_start, chunks[2].page_end) == (2, 2)
    assert [c.ordinal for c in chunks] == [0, 1, 2]
    assert_spans_round_trip(blocks, chunks)


def test_soap_note_gets_soap_kinds() -> None:
    body = (
        "Patient reports mild headache for three days, worse in the morning, no fever or nausea. "
        * 4
    )
    blocks: list[Block] = []
    for heading in ("Subjective", "Objective", "Assessment", "Plan"):
        blocks += [Block(heading, heading=True), Block(body.strip())]
    chunks, _ = build_chunks(blocks)
    assert [c.kind for c in chunks] == [
        "soap_subjective",
        "soap_objective",
        "soap_assessment",
        "soap_plan",
    ]
    assert all(c.page_start is None for c in chunks)
    assert_spans_round_trip(blocks, chunks)


def test_inline_soap_labels_start_units() -> None:
    body = "Blood pressure is stable on the current dose and the patient tolerates it well. " * 4
    blocks = [Block(f"Assessment: {body.strip()}"), Block(f"Plan: {body.strip()}")]
    chunks, structure = build_chunks(blocks)
    assert structure == "detected"
    assert [c.kind for c in chunks] == ["soap_assessment", "soap_plan"]
    assert chunks[1].section == "Plan"


def test_table_rows_stay_together_in_a_table_chunk() -> None:
    blocks = [
        Block("Dosing", heading=True),
        Block(paragraph(0, 4)),
        Block("Drug | Dose | Route", kind="table"),
        Block("Metformin | 500 mg | oral", kind="table"),
        Block("Lisinopril | 10 mg | oral", kind="table"),
        Block(paragraph(10, 4)),
    ]
    chunks, _ = build_chunks(blocks)
    tables = [c for c in chunks if c.kind == "table"]
    assert len(tables) == 1
    assert tables[0].text == (
        "Drug | Dose | Route\n\nMetformin | 500 mg | oral\n\nLisinopril | 10 mg | oral"
    )
    assert tables[0].section == "Dosing"
    assert_spans_round_trip(blocks, chunks)


def test_unstructured_text_falls_back_to_paragraph_chunks() -> None:
    blocks = [Block(paragraph(i * 10, 5).lower()) for i in range(12)]
    chunks, structure = build_chunks(blocks)
    assert structure == "fallback"
    assert {c.kind for c in chunks} == {"paragraph"}
    assert_spans_round_trip(blocks, chunks)


def test_long_unit_splits_within_token_limits_with_about_ten_percent_overlap() -> None:
    blocks = [Block(paragraph(900, 4), page=1), Block("Section 2 Payment", page=1, heading=True)]
    blocks += [Block(paragraph(i * 10, 8), page=1 + i // 4) for i in range(16)]
    blocks.append(Block(paragraph(500, 120), page=5))  # one paragraph far over the maximum
    preamble, *chunks = build_chunks(blocks)[0]
    assert preamble.kind == "preamble"
    assert len(chunks) > 3
    assert all(TOKEN_MIN <= c.token_count <= TOKEN_MAX for c in chunks)
    assert all(c.token_count >= TOKEN_TARGET_MIN for c in chunks[:-1])
    assert chunks[0].overlap_tokens == 0
    for prev, c in itertools.pairwise(chunks):
        assert 0 < c.overlap_tokens <= round(0.1 * prev.token_count)
        assert c.kind == prev.kind == "section"
    assert any(len(c.spans) == 2 for c in chunks)  # a chunk crossing a page break
    # nothing is dropped: every sentence of the source appears in some chunk
    every = "\n".join(c.text for c in chunks)
    assert all(sentence(i) in every for i in (0, 155, 500, 619))
    assert_spans_round_trip(blocks, chunks)


def test_small_trailing_text_folds_into_the_previous_chunk() -> None:
    blocks = [
        Block("Section 5 Notices", heading=True),
        Block(paragraph(0, 4)),
        Block("END", heading=True),
    ]
    chunks, _ = build_chunks(blocks)
    assert len(chunks) == 1
    assert chunks[0].text.endswith("\n\nEND")
    assert_spans_round_trip(blocks, chunks)
