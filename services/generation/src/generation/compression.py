"""Guarded compression of verbose prose chunks (R-45.4, R-45.5, DEV-32).

Compression is deterministic and only removes redundancy: runs of spaces and blank lines collapse and an exact
repeat of an earlier sentence in the same chunk is removed. Tables are never compressed. The guard extracts the
critical tokens (numbers, dates, currency amounts, dosages with units, statute or section references and defined
terms) from the original and the candidate; if the candidate lost any of them, the compression is discarded and the
caller uses or drops the uncompressed chunk. Only the prompt sees compressed text: the validator checks the ledger
chunk, which keeps the original text.
"""

from __future__ import annotations

import re

_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_UNIT = r"(?:mg|mcg|µg|ug|g|kg|ml|mL|l|L|iu|IU|units?|mmol|mEq|%|mg/kg|mg/ml|mg/mL|ml/h|tablets?|capsules?|drops?)"
_CRITICAL = re.compile(
    "|".join(
        (
            rf"\b\d+(?:[.,]\d+)*\s?{_UNIT}\b",  # dosage with unit
            r"[$€£¥]\s?\d[\d,]*(?:\.\d+)?",  # currency amount
            rf"\b\d{{1,2}}\s+{_MONTH}\.?\s+\d{{4}}\b|\b{_MONTH}\.?\s+\d{{1,2}},?\s+\d{{4}}\b",  # dates in words
            r"§+\s*[\w.()-]+",  # statute sign
            r"\b(?:section|sec\.|s\.|article|art\.|rule|regulation|clause|paragraph|para\.|chapter|title|part)"
            r"\s+\d[\w.()-]*",  # section reference
            r"\b\d[\d,./:-]*\b",  # any number, including dates in digits
            r"[\"“”']([A-Z][\w-]*(?:\s+[A-Z][\w-]*){0,5})[\"“”']",  # defined term in quotes
        )
    ),
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])")
_TABLE_LINE = re.compile(r"\|.*\||\t.*\t|\S\s{3,}\S.*\S\s{3,}\S")


def critical_tokens(text: str) -> set[str]:
    """The tokens a compression must never drop, normalised for spacing and case."""
    return {" ".join(m.group(0).split()).casefold() for m in _CRITICAL.finditer(text)}


def is_table(text: str) -> bool:
    """A chunk is a table when at least a third of its non-empty lines look like rows (pipes, tabs or columns)."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    rows = sum(1 for ln in lines if _TABLE_LINE.search(ln))
    return rows >= 2 and rows * 3 >= len(lines)


def guard(original: str, candidate: str) -> bool:
    """True when `candidate` keeps every critical token of `original`."""
    return critical_tokens(original) <= critical_tokens(candidate)


def _squeeze(text: str) -> str:
    paragraphs = [" ".join(p.split()) for p in re.split(r"\n\s*\n", text)]
    seen: set[str] = set()
    out: list[str] = []
    for paragraph in paragraphs:
        kept = []
        for sentence in _SENTENCE.split(paragraph):
            key = sentence.casefold()
            if not sentence or (len(sentence) > 20 and key in seen):
                continue  # an exact repeat of an earlier sentence (page furniture, duplicated clauses)
            seen.add(key)
            kept.append(sentence)
        if kept:
            out.append(" ".join(kept))
    return "\n\n".join(out)


def compress(text: str) -> str | None:
    """A shorter version of a prose chunk that keeps every critical token, or None (table, nothing to gain, or the
    guard refused it)."""
    if is_table(text):
        return None
    candidate = _squeeze(text)
    if len(candidate) >= len(text) or not guard(text, candidate):
        return None
    return candidate
