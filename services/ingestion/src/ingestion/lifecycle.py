"""Document lifecycle steps behind `malware_scan_ocr` (blueprint 11.1 steps 3 to 5, 6.5; R-41.3, R-42; task 9.6).

    uploading -> scanning -> parsing -> (ocr_review) -> indexing -> indexed
                 scanning -> quarantined   ClamAV answered FOUND: the bytes are deleted, the row is the record
                 scanning (stays)          ClamAV unreachable or any other reply: fail closed, retried later
                 parsing  -> failed        the parser refused the file
                 parsing  -> ocr_review    a page is below the OCR threshold: its chunks are quarantined

The database refuses any other pair (state_transitions, generated from contracts/state-machines.yaml). `advance`
moves only from the expected state, so a document that is already elsewhere (an MVP row created as `indexed`, or a
row another worker moved) is left alone.

The scanner and the OCR recognizer are plain callables so tests run them against a fake clamd speaking the real
`zINSTREAM` protocol and against fixed word confidences; production uses ClamAV (`CLAMAV_HOST`/`CLAMAV_PORT`) and
Tesseract 5 (`tesseract` on PATH).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ingestion.chunker import Chunk
from ingestion.ocr import (
    DEFAULT_THRESHOLD,
    OcrPage,
    OcrUnavailableError,
    Recognizer,
    ocr_pdf_pages,
)
from ingestion.parsers import Block, ParsedDocument, _pdf_paragraphs  # pyright: ignore[reportPrivateUsage]
from ingestion.scan import ScanResult, scan_bytes, strip_pdf_active_content

Scanner = Callable[[bytes], ScanResult]  # raises ScanRefusedError on anything but a clean answer


def clamav_scanner(host: str | None = None, port: int | None = None) -> Scanner:
    """ClamAV over TCP; defaults from CLAMAV_HOST and CLAMAV_PORT (`make up-scan`)."""
    if host is None or port is None:
        from lmqa_models.infra import load_infra_settings

        infra = load_infra_settings()
        host, port = host or infra.clamav_host, port or infra.clamav_port

    def scan(data: bytes) -> ScanResult:
        return scan_bytes(data, host=host, port=port)

    return scan


def advance(conn: Any, doc_id: str, from_state: str, to_state: str) -> bool:
    """Move `documents.lifecycle` along one declared pair; False when the row is not in `from_state`."""
    row = conn.execute(
        "update documents set lifecycle = %s, updated_at = now() where id = %s and lifecycle = %s"
        " returning id",
        [to_state, doc_id, from_state],
    ).fetchone()
    return row is not None


@dataclass(frozen=True)
class Screened:
    data: bytes  # what the parser reads: the original, or the PDF without active content
    removed: list[str]  # PDF active content that was removed


def screen(data: bytes, file_type: str, scanner: Scanner) -> Screened:
    """Scan before any parser runs, then strip PDF active content. ScanRefusedError propagates unchanged."""
    scanner(data)
    if file_type == "pdf":
        try:
            cleaned, removed = strip_pdf_active_content(data)
        except Exception:  # a PDF pypdf cannot rewrite is left to the parser, which refuses it
            return Screened(data, [])
        if removed:
            return Screened(cleaned, removed)
    return Screened(data, [])


@dataclass
class OcrOutcome:
    pages: dict[int, OcrPage] = field(default_factory=dict)
    unavailable: str | None = None  # why OCR did not run (pages stay unsearchable, as in the MVP)

    @property
    def quarantined_pages(self) -> list[int]:
        return sorted(n for n, p in self.pages.items() if p.quarantined)

    @property
    def min_confidence(self) -> float | None:
        return min((p.confidence for p in self.pages.values()), default=None)


def run_ocr(
    parsed: ParsedDocument,
    data: bytes,
    file_type: str,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    recognize: Recognizer | None = None,
) -> OcrOutcome:
    """OCR every PDF page without a text layer and add its text to `parsed.blocks` in page order."""
    if file_type != "pdf" or not parsed.pages_without_text:
        return OcrOutcome()
    try:
        pages = ocr_pdf_pages(
            data, parsed.pages_without_text, threshold=threshold, recognize=recognize
        )
    except OcrUnavailableError as exc:
        return OcrOutcome(unavailable=str(exc))
    outcome = OcrOutcome({p.number: p for p in pages})
    added = [
        Block(text, page=p.number)
        for p in pages
        if p.text.strip()
        for text in _pdf_paragraphs(p.text)
    ]
    parsed.blocks = sorted([*parsed.blocks, *added], key=lambda b: b.page or 0)
    parsed.pages_without_text = [n for n in parsed.pages_without_text if n not in outcome.pages]
    return outcome


@dataclass(frozen=True)
class ChunkSource:
    quarantined: bool
    ocr_confidence: float | None  # lowest page confidence among the chunk's OCR pages, else None


def chunk_sources(chunks: Sequence[Chunk], outcome: OcrOutcome) -> list[ChunkSource]:
    """A chunk touching any quarantined page is quarantined as a whole (a chunk may span pages)."""
    out: list[ChunkSource] = []
    for c in chunks:
        pages = (
            set(range(c.page_start, (c.page_end or c.page_start) + 1)) if c.page_start else set()
        )
        pages |= {s.page for s in c.spans if s.page is not None}
        hit = [outcome.pages[n] for n in sorted(pages) if n in outcome.pages]
        out.append(
            ChunkSource(
                quarantined=any(p.quarantined for p in hit),
                ocr_confidence=min(p.confidence for p in hit) if hit else None,
            )
        )
    return out
