"""OCR with per-page confidence (blueprint 11.1 step 5, 6.5, G4.5; R-42 criteria 1 to 3).

Pages without a usable text layer are rasterized with pypdfium2 (Apache-2.0/BSD; PyMuPDF is AGPL and avoided, 4.5)
at 288 dpi (scale 4) and recognized with Tesseract 5 (`tesseract <png> stdout tsv`), which reports a confidence
per word.

A page's confidence is the character-weighted mean of its word confidences, as a fraction 0 to 1. The share of
low-confidence words (below `LOW_WORD_CONFIDENCE`) is recorded with it. A page is quarantined when its confidence is
below the threshold (default `DEFAULT_THRESHOLD` = 0.85, R-42.2) or when it yields no words at all. Quarantined pages
become quarantined chunks: never embedded, never in the full-text index, never in Qdrant, and the document waits in
`ocr_review` until a person accepts it (G4.5 property: no quarantined chunk is embedded).

`recognize` is injectable (a PNG in, text and word confidences out) so the thresholds are tested without Tesseract.
"""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_THRESHOLD = 0.85  # R-42.2; per organization through `Ingestor(ocr_threshold=...)`
LOW_WORD_CONFIDENCE = 0.6  # a word below this counts toward `low_share`
SCALE = 4  # 288 dpi; pypdfium2 renders at 72 dpi times the scale

# (text with one line per recognized line, [(word, confidence 0..1), ...])
Recognized = tuple[str, list[tuple[str, float]]]
Recognizer = Callable[[bytes], Recognized]


class OcrUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True)
class OcrPage:
    number: int
    text: str
    confidence: float  # 0..1, character-weighted mean of the word confidences
    low_share: float  # share of words below LOW_WORD_CONFIDENCE
    quarantined: bool


def needs_ocr(page_text: str) -> bool:
    letters = sum(ch.isalpha() for ch in page_text)
    return letters < 40  # scanned or image-only page


def page_confidence(words: list[tuple[str, float]]) -> tuple[float, float]:
    """(character-weighted mean confidence, share of low-confidence words); (0, 1) for a page with no words."""
    total = sum(len(w) for w, _ in words)
    if not total:
        return 0.0, 1.0
    mean = sum(len(w) * c for w, c in words) / total
    low = sum(1 for _, c in words if c < LOW_WORD_CONFIDENCE) / len(words)
    return mean, low


def classify(number: int, recognized: Recognized, threshold: float = DEFAULT_THRESHOLD) -> OcrPage:
    text, words = recognized
    confidence, low = page_confidence(words)
    quarantined = not text.strip() or confidence < threshold
    return OcrPage(number, text, round(confidence, 4), round(low, 4), quarantined)


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def _tesseract() -> str:
    exe = shutil.which("tesseract")
    if not exe:
        raise OcrUnavailableError("tesseract 5 is not installed")
    return exe


def ocr_png(png: bytes, *, lang: str = "eng") -> Recognized:
    """Tesseract on one PNG: the text and each word with its confidence as a fraction."""
    exe = _tesseract()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "page.png"
        path.write_bytes(png)
        try:
            out = subprocess.run(  # noqa: S603 - fixed argv; tesseract from PATH, temp file path
                [exe, str(path), "stdout", "-l", lang, "--psm", "3", "tsv"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OcrUnavailableError("tesseract timed out") from exc
    if out.returncode != 0:
        raise OcrUnavailableError(f"tesseract failed ({out.returncode})")
    words: list[tuple[str, float]] = []
    lines: dict[tuple[int, int, int], list[str]] = {}
    for row in csv.DictReader(io.StringIO(out.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        text = (row.get("text") or "").strip()
        conf = float(row.get("conf") or -1)
        if not text or conf < 0:
            continue
        words.append((text, conf / 100.0))
        key = (int(row["block_num"]), int(row["par_num"]), int(row["line_num"]))
        lines.setdefault(key, []).append(text)
    return "\n".join(" ".join(v) for _, v in sorted(lines.items())), words


def ocr_pdf_pages(
    data: bytes,
    pages: list[int],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    recognize: Recognizer | None = None,
) -> list[OcrPage]:
    """OCR the given 1-based pages of a PDF. Raises OcrUnavailableError when Tesseract is missing or fails."""
    import pypdfium2 as pdfium

    recognize = recognize or ocr_png
    pdf = pdfium.PdfDocument(data)
    out: list[OcrPage] = []
    try:
        for number in pages:
            bitmap = pdf[number - 1].render(scale=SCALE).to_pil()
            buf = io.BytesIO()
            bitmap.save(buf, format="PNG")
            out.append(classify(number, recognize(buf.getvalue()), threshold))
    finally:
        pdf.close()
    return out
