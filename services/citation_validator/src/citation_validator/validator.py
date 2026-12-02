"""Citation validator (blueprint 11.6, KD-6, R-47). Deterministic: the same input yields the same verdict on every run.

Checks V1 to V8 only (DEV-06 closed); no generative LLM is called (R-47.10, DEV-05 closed). Per sentence:

  V7 refusal            a sentence containing the refusal passes only in the exact canonical wording, alone, with no
                        tag; a partial answer followed by the refusal is allowed; when every content sentence fails,
                        `build_result` replaces the answer with the canonical refusal
  V4 citation required  every other sentence cites at least one chunk; markdown headings are exempt
  V1 tag grammar        every tag is exactly `[chunk_N]` and every cited id a `chunk_N` alias (`lmqa_models.citations`)
  V2 ledger membership  every cited alias is in this request's retrieval ledger
  V3 content hash       the cited chunk's text still hashes to the ledger hash (re-checked at release)
  V5 critical tokens    every number, date, amount, dosage with unit and section reference in the sentence occurs in
                        the cited chunks after normalization (`citation_validator.normalize`)
  V6 entailment         the pinned NLI cross-encoder supports the sentence from the cited chunks' windows
                        (`citation_validator.nli`); fails closed when the model is not provisioned. While feature
                        `pinned_nli_validator` is off the gateway injects an LLM judge with the same interface
                        that can only remove (`gateway_inprocess.entailment`); this module still calls no LLM itself
  V8 resolution         each tag resolves to document title, page range, section (when the document has one) and a
                        highlighted span (the cited chunk's best V6 window)

The citation list is built here from validated sentences, never by the model (R-46.3). Per-citation quotes that the
buffered draft schema still carries are ignored (the Q and L checks are removed).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from citation_validator.nli import EntailmentJudge
from citation_validator.normalize import missing_tokens
from lmqa_models.citations import is_alias, split_tags, strip_tags
from lmqa_models.rag import CANONICAL_REFUSAL, Source

_HEADING = re.compile(r"^#{1,6}\s+\S[^\n]{0,118}$")
_HEADING_MAX_WORDS = 12

LABELS = {
    "V1": "Citation format",
    "V2": "Source was retrieved for this question",
    "V3": "Source unchanged since retrieval",
    "V4": "Sentence is cited",
    "V5": "Numbers and dates match the source",
    "V6": "Source entails the claim",
    "V7": "Refusal wording",
    "V8": "Citation resolves to a page and section",
}


@dataclass
class Check:
    code: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "label": LABELS[self.code], "ok": self.ok, "detail": self.detail}


@dataclass
class Verdict:
    index: int
    text: str
    aliases: list[str] = field(default_factory=list)
    refusal: bool = False
    heading: bool = False
    checks: list[Check] = field(default_factory=list)
    spans: dict[str, list[tuple[int, int]]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def fail(self, code: str, detail: str) -> None:
        self.checks.append(Check(code, False, detail))

    def passed(self, code: str, detail: str = "") -> None:
        self.checks.append(Check(code, True, detail))

    @property
    def first_failure(self) -> str:
        return next((c.detail or LABELS[c.code] for c in self.checks if not c.ok), "")


def clean_sentence(text: str) -> str:
    return strip_tags(text)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_heading(text: str) -> bool:
    return _HEADING.match(text) is not None and len(text.split()) <= _HEADING_MAX_WORDS + 1


def _cited(raw: dict[str, Any]) -> tuple[str, list[str]]:
    """(sentence text without tags, cited ids as written: inline tags, malformed tag tokens, then listed ids)."""
    parsed = split_tags(str(raw.get("text", "")))
    listed: list[str] = []
    for c in raw.get("citations") or []:
        if isinstance(c, dict):
            listed.append(str(c.get("source", "")).strip())  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        elif isinstance(c, str):
            listed.append(c.strip())
    return parsed.text, list(dict.fromkeys([*parsed.aliases, *parsed.malformed, *listed]))


def _resolves(s: Source) -> bool:
    """Title, text and a page; a document without pages (`Source.paginated` false) needs no page."""
    has_page = s.page_start is not None or not s.paginated
    return bool(s.document_title) and has_page and bool(s.text)


# ---------------------------------------------------------------------------- validation
def judge_sentence(  # noqa: C901, PLR0911, PLR0912 - V1 to V8 in their fixed order, each one exit
    index: int,
    text: str,
    cited: list[str],
    ledger: dict[str, Source],
    nli: EntailmentJudge | None,
) -> Verdict:
    """V1 to V8 for one sentence. `cited` are the ids as written (well-formed or not)."""
    v = Verdict(index=index, text=text)
    if _is_heading(text) and not cited:  # V4 exemption
        v.heading = True
        v.passed("V4", "heading")
        return v

    if CANONICAL_REFUSAL.lower().rstrip(".") in text.lower():  # V7
        v.refusal = True
        if text == CANONICAL_REFUSAL and not cited:
            v.passed("V7")
        else:
            v.fail("V7", "Refusal combined with another claim or a citation")
        return v

    if not cited:  # V4
        v.fail("V4", "Sentence has no citation")
        return v
    v.passed("V4")

    bad = [a for a in cited if not is_alias(a)]  # V1
    if bad:
        v.fail("V1", f"Malformed citation {bad[0]!r}")
        return v
    v.passed("V1")

    unknown = [a for a in cited if a not in ledger]  # V2
    if unknown:
        v.fail("V2", f"Cites {unknown[0]}, which was not retrieved for this question")
        return v
    v.passed("V2")
    v.aliases = cited

    changed = [a for a in v.aliases if sha256_text(ledger[a].text) != ledger[a].sha256]  # V3
    if changed:
        v.fail("V3", f"Source {changed[0]} changed after retrieval")
        return v
    v.passed("V3")

    reference = "\n".join(
        part for a in v.aliases for part in (ledger[a].section or "", ledger[a].text) if part
    )
    absent = missing_tokens(text, reference)  # V5
    if absent:
        v.fail("V5", f"{absent[0]} does not appear in the cited source")
        return v
    v.passed("V5")

    if nli is None:  # V6
        v.fail("V6", "NLI model not provisioned")
        return v
    judgement = nli.judge(text, [(a, ledger[a].text) for a in v.aliases])
    for alias, span in judgement.spans.items():
        v.spans[alias] = [span]
    if not judgement.supported:
        v.fail("V6", judgement.reason)
        return v
    v.passed("V6", judgement.reason)

    unresolved = [a for a in v.aliases if not _resolves(ledger[a]) or not v.spans.get(a)]  # V8
    if unresolved:
        v.fail("V8", f"Citation {unresolved[0]} does not resolve to a document, page and span")
        return v
    v.passed("V8")
    return v


def validate(
    draft: dict[str, Any], ledger: dict[str, Source], nli: EntailmentJudge | None = None
) -> tuple[bool, list[Verdict]]:
    """Check a model draft against the ledger. Returns (answerable flag, verdict per sentence).

    `nli` is the V6 judge (`nli.pinned_judge`, or the gateway's flag-off LLM judge); None fails V6 closed."""
    answerable = bool(draft.get("answerable"))
    raw_sentences = draft.get("sentences")
    verdicts: list[Verdict] = []
    for i, raw in enumerate(raw_sentences if isinstance(raw_sentences, list) else []):  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        if not isinstance(raw, dict):
            continue
        text, cited = _cited(raw)  # pyright: ignore[reportUnknownArgumentType]
        if text:
            verdicts.append(judge_sentence(i, text, cited, ledger, nli))
    return answerable, verdicts


def recheck_integrity(
    verdicts: list[Verdict], ledger: dict[str, Source], current: dict[str, str]
) -> None:
    """V3 at release: `current` maps chunk_id -> sha256 re-read under RLS immediately before release."""
    for v in verdicts:
        if v.ok and not v.refusal and not v.heading:
            for alias in v.aliases:
                if current.get(ledger[alias].chunk_id) != ledger[alias].sha256:
                    v.fail("V3", f"Source {alias} was changed or is no longer visible")
                    break


def build_result(
    answerable: bool, verdicts: list[Verdict], ledger: dict[str, Source]
) -> dict[str, Any]:
    """The released answer: verified sentences, visible markers for removed ones, deterministic citations.

    Headings carry no claim and are not released as segments."""
    numbers_by_alias: dict[str, int] = {}
    highlights: dict[str, set[tuple[int, int]]] = {}
    segments: list[dict[str, Any]] = []
    for v in verdicts:
        if v.heading:
            continue
        checks = [c.as_dict() for c in v.checks]
        if v.refusal and v.ok:
            segments.append({"type": "refusal", "text": v.text})
        elif v.ok:
            for alias in v.aliases:
                numbers_by_alias.setdefault(alias, len(numbers_by_alias) + 1)
                highlights.setdefault(alias, set()).update(v.spans.get(alias, []))
            segments.append(
                {
                    "type": "sentence",
                    "text": v.text,
                    "citations": [numbers_by_alias[a] for a in v.aliases],
                    "checks": checks,
                }
            )
        else:
            segments.append({"type": "removed", "reason": v.first_failure, "checks": checks})
    verified = sum(1 for s in segments if s["type"] == "sentence")
    removed = sum(1 for s in segments if s["type"] == "removed")
    if verified == 0:  # V7: every content sentence failed -> canonical refusal
        outcome = "refused"
        segments = [{"type": "refusal", "text": CANONICAL_REFUSAL}] + [
            s for s in segments if s["type"] == "removed"
        ]
    elif removed or any(s["type"] == "refusal" for s in segments):
        outcome = "partial"
    else:
        outcome = "answered"
    citations = [
        {
            "n": n,
            "chunk_id": ledger[a].chunk_id,
            "chunk_sha256": ledger[a].sha256,
            "document_id": ledger[a].document_id,
            "document_title": ledger[a].document_title,
            "section": ledger[a].section,
            "page_start": ledger[a].page_start,
            "page_end": ledger[a].page_end,
            "highlights": [list(s) for s in sorted(highlights.get(a, set()))],
        }
        for a, n in numbers_by_alias.items()
    ]
    return {
        "outcome": outcome,
        "answerable": answerable,
        "segments": segments,
        "citations": citations,
        "stats": {"verified": verified, "removed": removed},
    }
