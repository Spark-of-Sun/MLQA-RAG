"""Structure-aware, token-sized chunking (blueprint 11.1 step 7, 11.2; R-43; closes DEV-25).

Chunks follow structural units: a new chunk starts at every heading, every numbered clause and every inline SOAP
label ("Assessment: ..."). Text before the first structural boundary becomes a `preamble` chunk, so it is never
dropped. Table rows stay together in `table` chunks; footnotes the parser marks become `footnote` chunks. Without any
detected structure the chunker packs paragraphs into `paragraph` chunks and reports `structure = fallback`.

Sizes are in tokens (R-43 criterion 7 via R-41): minimum `TOKEN_MIN` (40), target `TOKEN_TARGET_MIN` to
`TOKEN_TARGET_MAX` (300 to 700), hard maximum `TOKEN_MAX` (1,200). A unit longer than the target is split on
paragraph boundaries, then sentences, then words; each continuation chunk repeats about 10 percent of the chunk before
it (`overlap_tokens` records how much).

Every chunk records where it came from as `spans`: one `(page, char_start, char_end)` range per page, indexing into
`page_texts(blocks)` (each page's block texts joined by a blank line). Chunk text is built from those ranges, so
`"\\n\\n".join(page_texts[s.page][s.char_start:s.char_end] for s in spans) == chunk.text` always holds and a
citation can highlight the exact source text. Bounding boxes are `None` until a layout-aware parser supplies them.

Token counts use `count_tokens`, a deterministic approximation of a BPE tokenizer (see its docstring), because no
tokenizer model file ships with the repository and chunk sizes must not depend on what a machine has cached.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from ingestion.parsers import Block, clause_label, clause_number, looks_like_heading

TOKEN_MIN = 40
TOKEN_TARGET_MIN = 300
TOKEN_TARGET_MAX = 700
TOKEN_MAX = 1200
OVERLAP_RATIO = 0.10
SECTION_MAX_CHARS = 160
SEP = "\n\n"

KINDS = (
    "preamble",
    "clause",
    "section",
    "soap_subjective",
    "soap_objective",
    "soap_assessment",
    "soap_plan",
    "paragraph",
    "table",
    "footnote",
)

# Letter runs, digit runs and single symbols; whitespace is never a token.
_TOKEN = re.compile(r"[^\W\d_]+|\d+|[^\w\s]|_")
_SENTENCE_END = re.compile(r"(?<=[.;:!?])\s+(?=[A-Z(\"'\d])")
_WORD = re.compile(r"\S+")
_SOAP_HEADINGS = {
    "subjective": "soap_subjective",
    "s": "soap_subjective",
    "chief complaint": "soap_subjective",
    "hpi": "soap_subjective",
    "history of present illness": "soap_subjective",
    "objective": "soap_objective",
    "o": "soap_objective",
    "physical exam": "soap_objective",
    "physical examination": "soap_objective",
    "findings": "soap_objective",
    "assessment": "soap_assessment",
    "a": "soap_assessment",
    "impression": "soap_assessment",
    "diagnosis": "soap_assessment",
    "assessment and plan": "soap_assessment",
    "plan": "soap_plan",
    "p": "soap_plan",
}
_INLINE_SOAP = re.compile(r"^(Subjective|Objective|Assessment|Plan)\s*:\s+\S", re.IGNORECASE)


def count_tokens(text: str) -> int:
    """Deterministic approximation of a BPE token count (cl100k-style), with no model file.

    A run of letters counts one token per started 8 characters (most English words are one token), a run of digits
    one per started 3 digits, and every other non-space character one token. Counts are additive over text joined
    by whitespace, which the size limits rely on. Swap in a real tokenizer here once one is a declared dependency.
    """
    total = 0
    for m in _TOKEN.finditer(text):
        run = m.group(0)
        if run[0].isdigit():
            total += (len(run) + 2) // 3
        elif run[0].isalpha():
            total += (len(run) + 7) // 8
        else:
            total += 1
    return total


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Span:
    """A source range: `page` (None for unpaged formats) and character offsets into `page_texts(blocks)[page]`."""

    page: int | None
    char_start: int
    char_end: int
    bbox: tuple[float, float, float, float] | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "page": self.page,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "bbox": list(self.bbox) if self.bbox is not None else None,
        }


@dataclass(frozen=True)
class Chunk:
    """One immutable chunk (R-43 criterion 2: a chunk never changes after creation)."""

    ordinal: int
    kind: str
    section: str | None  # section path joined with " › " (or "Preamble"), at most 160 characters
    page_start: int | None
    page_end: int | None
    text: str
    heading: str | None = None
    clause_no: str | None = None
    section_path: tuple[str, ...] = ()
    spans: tuple[Span, ...] = ()
    overlap_tokens: int = 0

    @property
    def sha256(self) -> str:
        return sha256_text(self.text)

    @property
    def token_count(self) -> int:
        return max(1, count_tokens(self.text))

    @property
    def char_start(self) -> int | None:
        return self.spans[0].char_start if self.spans else None

    @property
    def char_end(self) -> int | None:
        return self.spans[-1].char_end if self.spans else None

    def spans_json(self) -> list[dict[str, object]]:
        return [s.to_json() for s in self.spans]


def page_texts(blocks: Sequence[Block]) -> dict[int | None, str]:
    """The text `Span` offsets index into: each page's non-empty block texts, in order, joined by a blank line."""
    pages: dict[int | None, list[str]] = {}
    for b in blocks:
        if b.text:
            pages.setdefault(b.page, []).append(b.text)
    return {p: SEP.join(t) for p, t in pages.items()}


# ---------------------------------------------------------------------------- pieces and drafts
@dataclass(frozen=True)
class _Piece:
    page: int | None
    start: int
    end: int
    tokens: int
    role: str  # heading | body | overlap


@dataclass
class _Draft:
    kind: str
    section_path: tuple[str, ...]
    heading: str | None
    clause_no: str | None
    pieces: list[_Piece] = field(default_factory=list)

    @property
    def tokens(self) -> int:
        return sum(p.tokens for p in self.pieces)

    @property
    def has_body(self) -> bool:
        return any(p.role == "body" for p in self.pieces)

    @property
    def overlap_tokens(self) -> int:
        return sum(p.tokens for p in self.pieces if p.role == "overlap")


def _trimmed(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _sentences(text: str, start: int, end: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    pos = start
    for m in _SENTENCE_END.finditer(text, start, end):
        out.append((pos, m.start()))
        pos = m.end()
    out.append((pos, end))
    return [r for r in (_trimmed(text, s, e) for s, e in out) if r[1] > r[0]]


def _words(text: str, start: int, end: int, limit: int) -> list[tuple[int, int, int]]:
    """Word ranges with token counts; a single "word" over `limit` tokens is cut into `limit`-character windows."""
    out: list[tuple[int, int, int]] = []
    for m in _WORD.finditer(text, start, end):
        s, e = m.start(), m.end()
        tokens = count_tokens(text[s:e])
        if tokens <= limit:
            out.append((s, e, tokens))
            continue
        for w in range(s, e, limit):  # every character is at most one token, so a window fits
            out.append((w, min(e, w + limit), count_tokens(text[w : min(e, w + limit)])))
    return out


def _pack(units: list[tuple[int, int, int]], limit: int) -> list[tuple[int, int, int]]:
    """Greedily join consecutive ranges while their token sum stays within `limit`."""
    out: list[tuple[int, int, int]] = []
    for s, e, t in units:
        if out and out[-1][2] + t <= limit:
            ps, _, pt = out[-1]
            out[-1] = (ps, e, pt + t)
        else:
            out.append((s, e, t))
    return out


def _split(text: str, start: int, end: int, limit: int) -> list[tuple[int, int, int]]:
    """Ranges of at most `limit` tokens covering text[start:end]: whole if it fits, else sentences, else words."""
    tokens = count_tokens(text[start:end])
    if tokens <= limit:
        return [(start, end, tokens)]
    units: list[tuple[int, int, int]] = []
    for s, e in _sentences(text, start, end):
        t = count_tokens(text[s:e])
        units.extend([(s, e, t)] if t <= limit else _words(text, s, e, limit))
    return _pack(units, limit)


def _overlap(source: dict[int | None, str], last: _Piece, draft_tokens: int) -> _Piece | None:
    """About 10 percent of the finished chunk: its trailing sentences, or trailing words if a sentence is too long."""
    budget = max(1, round(OVERLAP_RATIO * draft_tokens))
    text = source[last.page]
    cut: int | None = None
    for s, _ in reversed(_sentences(text, last.start, last.end)[1:]):
        if count_tokens(text[s : last.end]) > budget:
            break
        cut = s
    if cut is None:
        for s, _, _ in reversed(_words(text, last.start, last.end, TOKEN_TARGET_MAX)[1:]):
            if count_tokens(text[s : last.end]) > budget:
                break
            cut = s
    if cut is None:
        return None
    return _Piece(last.page, cut, last.end, count_tokens(text[cut : last.end]), "overlap")


def _soap_heading(text: str) -> str | None:
    return _SOAP_HEADINGS.get(text.strip().rstrip(":").strip().lower())


def _subclause(number: str | None) -> str | None:
    """A heading's numbering counts as a clause only when it is subdivided ("4.2"), not "ARTICLE 4"."""
    return number if number and re.search(r"\d\.\d", number) else None


# ---------------------------------------------------------------------------- the chunker
class _Builder:
    def __init__(self, blocks: Sequence[Block]) -> None:
        self.source = page_texts(blocks)
        self.has_structure = any(
            b.kind is None
            and (
                b.heading
                or looks_like_heading(b.text)
                or clause_label(b.text)
                or _INLINE_SOAP.match(b.text)
            )
            for b in blocks
            if b.text
        )
        self.drafts: list[_Draft] = []
        self.current: _Draft | None = None
        self.started = False  # True once the first structural unit after the preamble has begun
        self.heading_path: tuple[str, ...] = ()
        self.heading: str | None = None
        self.unit_label: str | None = None  # the clause or inline-SOAP label under the heading path
        self.clause_no: str | None = None
        self.soap: str | None = None

    # -- state
    def _kind(self) -> str:
        if not self.has_structure:
            return "paragraph"
        if self.soap:
            return self.soap  # a SOAP label is a unit of its own, even at the top of the note
        if not self.started:
            return "preamble"
        return "clause" if self.clause_no else "section"

    def _path(self) -> tuple[str, ...]:
        return self.heading_path + ((self.unit_label,) if self.unit_label else ())

    def _new(self, kind: str | None = None) -> _Draft:
        return _Draft(kind or self._kind(), self._path(), self.heading, self.clause_no)

    def _retag(self, draft: _Draft) -> None:
        draft.kind, draft.section_path = self._kind(), self._path()
        draft.heading, draft.clause_no = self.heading, self.clause_no

    def finish(self) -> None:
        if self.current is not None and self.current.pieces:
            self.drafts.append(self.current)
        self.current = None

    def boundary(self) -> None:
        """A structural unit starts: close the current chunk if it has body text."""
        if self.current is not None and self.current.has_body:
            self.finish()
            self.started = True

    # -- pieces
    def add(self, piece: _Piece) -> None:
        cur = self.current
        if cur is None:
            cur = self.current = self._new()
        elif not cur.has_body and cur.kind not in {"table", "footnote"}:
            self._retag(cur)  # a heading waiting for its body takes the body's clause or SOAP label
        if piece.role == "body" and cur.has_body:
            total = cur.tokens + piece.tokens
            if (total > TOKEN_TARGET_MAX and cur.tokens >= TOKEN_TARGET_MIN) or total > TOKEN_MAX:
                last = next(p for p in reversed(cur.pieces) if p.role == "body")
                self.finish()
                nxt = _Draft(cur.kind, cur.section_path, cur.heading, cur.clause_no)
                overlap = None if cur.kind == "table" else _overlap(self.source, last, cur.tokens)
                if overlap is not None:
                    nxt.pieces.append(overlap)
                cur = self.current = nxt
        cur.pieces.append(piece)

    def add_block(self, page: int | None, start: int, end: int, role: str) -> None:
        text = self.source[page]
        start, end = _trimmed(text, start, end)
        for s, e, t in _split(text, start, end, TOKEN_TARGET_MAX):
            self.add(_Piece(page, s, e, t, role))

    # -- blocks
    def special(self, b: Block, start: int, end: int) -> None:
        """A table row joins the current table; a footnote is a chunk of its own."""
        cur = self.current
        if cur is None or cur.kind != b.kind:
            waiting = cur.pieces if cur is not None and not cur.has_body else []
            if waiting:  # a heading right before the table or footnote stays with it
                self.current = None
            self.finish()
            self.current = self._new(b.kind)
            self.current.pieces.extend(waiting)
        self.add_block(b.page, start, end, "body")
        if b.kind == "footnote":
            self.finish()

    def heading_block(self, text: str, stacked: bool) -> None:
        self.boundary()
        self.heading_path = (*self.heading_path, text) if stacked else (text,)
        self.heading = text
        self.unit_label = None
        self.clause_no = _subclause(clause_number(text))
        self.soap = _soap_heading(text) or (self.soap if stacked else None)

    def run(self, blocks: Sequence[Block]) -> list[_Draft]:
        offsets: dict[int | None, int] = {}
        prev_heading = False
        for b in blocks:
            if not b.text:
                continue
            start = offsets.get(b.page, 0)
            end = start + len(b.text)
            offsets[b.page] = end + len(SEP)

            if b.kind in {"table", "footnote"}:
                self.special(b, start, end)
                prev_heading = False
                continue
            if self.current is not None and self.current.kind in {"table", "footnote"}:
                self.finish()

            is_heading = self.has_structure and (b.heading or looks_like_heading(b.text))
            if is_heading:
                stacked = prev_heading and self.current is not None and not self.current.has_body
                self.heading_block(b.text, stacked)
            elif self.has_structure and (soap := _INLINE_SOAP.match(b.text)):
                self.boundary()
                self.started = True
                self.unit_label = soap.group(1).capitalize()
                self.clause_no = None
                self.soap = _SOAP_HEADINGS[soap.group(1).lower()]
            elif self.has_structure and (label := clause_label(b.text)):
                self.boundary()
                self.started = True
                self.unit_label = label
                self.clause_no = clause_number(b.text) or label
            prev_heading = is_heading
            self.add_block(b.page, start, end, "heading" if is_heading else "body")
        self.finish()
        return self.drafts


def _spans(pieces: Sequence[_Piece]) -> tuple[Span, ...]:
    spans: list[Span] = []
    for p in pieces:
        if spans and spans[-1].page == p.page:
            spans[-1] = Span(p.page, spans[-1].char_start, p.end)
        else:
            spans.append(Span(p.page, p.start, p.end))
    return tuple(spans)


def _finalize(source: dict[int | None, str], drafts: Sequence[_Draft]) -> list[Chunk]:
    chunks: list[Chunk] = []
    for d in drafts:
        spans = _spans(d.pieces)
        text = SEP.join(source[s.page][s.char_start : s.char_end] for s in spans)
        if not text.strip():
            continue
        pages = [s.page for s in spans if s.page is not None]
        path = d.section_path
        section = " › ".join(path)[:SECTION_MAX_CHARS] or (
            "Preamble" if d.kind == "preamble" else None
        )
        chunks.append(
            Chunk(
                ordinal=len(chunks),
                kind=d.kind,
                section=section,
                page_start=min(pages) if pages else None,
                page_end=max(pages) if pages else None,
                text=text,
                heading=d.heading,
                clause_no=d.clause_no,
                section_path=path,
                spans=spans,
                overlap_tokens=d.overlap_tokens,
            )
        )
    return chunks


def _mergeable(a: _Draft, b: _Draft) -> bool:
    if {a.kind, b.kind} & {"table", "footnote"}:
        return False  # small tables and footnotes keep their kind (documented exception to the minimum)
    return a.tokens + sum(p.tokens for p in b.pieces if p.role != "overlap") <= TOKEN_MAX


def _join(a: _Draft, b: _Draft, keep: _Draft) -> _Draft:
    """`a` then `b` with `b`'s overlap dropped (it repeats the end of `a`); metadata from `keep`."""
    pieces = a.pieces + [p for p in b.pieces if p.role != "overlap"]
    return _Draft(keep.kind, keep.section_path, keep.heading, keep.clause_no, pieces)


def merge_small(drafts: list[_Draft]) -> list[_Draft]:
    """Fold drafts under `TOKEN_MIN` into the next one, or the previous one at the end. Text is never dropped."""
    out: list[_Draft] = []
    carry: _Draft | None = None
    for d in drafts:
        if carry is not None:
            if _mergeable(carry, d):
                d = _join(carry, d, keep=d)
            elif out and _mergeable(out[-1], carry):
                out[-1] = _join(out[-1], carry, keep=out[-1])
            else:
                out.append(carry)
            carry = None
        if d.tokens < TOKEN_MIN and d.kind not in {"table", "footnote"}:
            carry = d
            continue
        out.append(d)
    if carry is not None:
        if out and _mergeable(out[-1], carry):
            out[-1] = _join(out[-1], carry, keep=out[-1])
        else:
            out.append(carry)
    return out


def build_chunks(blocks: list[Block]) -> tuple[list[Chunk], str]:
    """Chunks for parsed blocks, and `"detected"` or `"fallback"` for the document's structure."""
    builder = _Builder(blocks)
    drafts = merge_small(builder.run(blocks))
    return _finalize(builder.source, drafts), "detected" if builder.has_structure else "fallback"
