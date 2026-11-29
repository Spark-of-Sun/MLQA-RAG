"""Task 9.6: document lifecycle side exits, ClamAV fail-closed scanning and OCR quarantine (R-41.3, R-42.1 to 42.3).

ClamAV is exercised through `scan_bytes` against a small in-process clamd that speaks the real `zINSTREAM` protocol
(length-prefixed chunks, NUL-terminated reply) and flags the EICAR test string, so the tests run without the
`make up-scan` container. OCR thresholds use fixed word confidences; one test runs the real Tesseract when installed.
The lifecycle pairs, the `quarantined` state and the quarantined-chunk constraint are checked on a scratch database
migrated from scratch (never the dev database).
"""

from __future__ import annotations

import io
import os
import socket
import struct
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from ingestion.chunker import build_chunks
from ingestion.lifecycle import OcrOutcome, advance, chunk_sources, clamav_scanner, run_ocr, screen
from ingestion.ocr import (
    DEFAULT_THRESHOLD,
    OcrPage,
    classify,
    page_confidence,
    tesseract_available,
)
from ingestion.parsers import Block, ParsedDocument, parse
from ingestion.pipeline import CHUNK_INSERT, MALWARE_MESSAGE, Ingestor
from ingestion.scan import ScanRefusedError, scan_bytes
from lmqa_db import Claims
from lmqa_db.pool import SERVICE_ROLES
from lmqa_keys import Field, FieldCipher
from lmqa_models.settings import load_settings
from lmqa_objectstore import ObjectStore
from lmqa_vectorstore import EmbeddingRouter

pytestmark = [pytest.mark.stage4]

# The EICAR anti-virus test file, assembled at run time so the source itself is not flagged by scanners.
EICAR = ("X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$" + "H+H*").encode()


class FakeClamd:
    """clamd's `zINSTREAM` over TCP: OK, FOUND for EICAR, or a fixed reply (`reply`) for error cases."""

    def __init__(self, reply: bytes | None = None) -> None:
        self.reply = reply
        self.received: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen()
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _read(self, conn: socket.socket, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            part = conn.recv(n - len(buf))
            if not part:
                raise ConnectionError
            buf += part
        return buf

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                try:
                    assert self._read(conn, 10) == b"zINSTREAM\0"
                    data = b""
                    while size := struct.unpack(">I", self._read(conn, 4))[0]:
                        data += self._read(conn, size)
                except ConnectionError, AssertionError:
                    continue
                self.received.append(data)
                if self.reply is not None:
                    conn.sendall(self.reply)
                elif EICAR in data:
                    conn.sendall(b"stream: Eicar-Test-Signature FOUND\0")
                else:
                    conn.sendall(b"stream: OK\0")

    def close(self) -> None:
        self._sock.close()


@pytest.fixture
def clamd() -> Iterator[FakeClamd]:
    server = FakeClamd()
    yield server
    server.close()


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# --- ClamAV: clean, malware, fail closed ---------------------------------------------------------------------------


@pytest.mark.integration  # local socket or subprocess
def test_clean_file_passes_and_large_files_are_streamed_in_chunks(clamd: FakeClamd) -> None:
    data = b"A" * (200 * 1024)  # more than one 64 KiB INSTREAM chunk
    result = scan_bytes(data, host="127.0.0.1", port=clamd.port)
    assert result.clean and result.engine == "clamav"
    assert clamd.received == [data]


@pytest.mark.integration  # local socket or subprocess
@pytest.mark.control
def test_control_eicar_is_refused_as_malware(clamd: FakeClamd) -> None:
    """C-EICAR: the EICAR test string must take the `malware_detected` exit, never a clean answer."""
    with pytest.raises(ScanRefusedError) as err:
        scan_bytes(b"prefix " + EICAR, host="127.0.0.1", port=clamd.port)
    assert err.value.reason == "malware_detected"
    assert err.value.detail == "Eicar-Test-Signature"


@pytest.mark.integration  # local socket or subprocess
def test_unreachable_scanner_fails_closed() -> None:
    scan = clamav_scanner("127.0.0.1", _closed_port())
    with pytest.raises(ScanRefusedError) as err:
        screen(b"%PDF-harmless", "txt", scan)
    assert err.value.reason == "scan_unavailable"


@pytest.mark.integration  # local socket or subprocess
@pytest.mark.parametrize(
    "reply", [b"INSTREAM size limit exceeded. ERROR\0", b"", b"stream: something odd\0"]
)
def test_any_reply_but_ok_is_a_refusal(reply: bytes) -> None:
    server = FakeClamd(reply)
    try:
        with pytest.raises(ScanRefusedError) as err:
            scan_bytes(b"hello", host="127.0.0.1", port=server.port)
        assert err.value.reason == "scan_unavailable"
    finally:
        server.close()


def _pdf_with_open_action() -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, TextStringObject

    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    writer._root_object[NameObject("/OpenAction")] = DictionaryObject(
        {
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("app.alert(1)"),
        }
    )
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.integration  # local socket or subprocess
def test_screen_scans_first_then_strips_pdf_active_content(clamd: FakeClamd) -> None:
    pdf = _pdf_with_open_action()
    screened = screen(pdf, "pdf", clamav_scanner("127.0.0.1", clamd.port))
    assert clamd.received == [pdf]  # the scanner saw the original bytes
    assert "/OpenAction" in screened.removed
    assert b"app.alert" not in screened.data
    with pytest.raises(ScanRefusedError):
        screen(EICAR, "txt", clamav_scanner("127.0.0.1", clamd.port))


# --- OCR confidence and quarantine -------------------------------------------------------------------------------


@pytest.mark.unit
def test_page_confidence_is_length_weighted_with_low_share() -> None:
    mean, low = page_confidence([("aaaa", 1.0), ("b", 0.5)])
    assert mean == pytest.approx((4 * 1.0 + 1 * 0.5) / 5)
    assert low == pytest.approx(0.5)
    assert page_confidence([]) == (0.0, 1.0)


@pytest.mark.unit
def test_threshold_default_and_per_call() -> None:
    assert DEFAULT_THRESHOLD == 0.85
    good = classify(1, ("clear text", [("clear", 0.95), ("text", 0.9)]))
    bad = classify(2, ("blurry txt", [("blurry", 0.7), ("txt", 0.6)]))
    empty = classify(3, ("", []))
    assert not good.quarantined and bad.quarantined and empty.quarantined
    assert not classify(2, ("blurry txt", [("blurry", 0.7), ("txt", 0.6)]), 0.5).quarantined


def _image_pdf(pages: list[str]) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(size=36)
    images = []
    for text in pages:
        img = Image.new("RGB", (1240, 1754), "white")
        ImageDraw.Draw(img).multiline_text((80, 120), text, fill="black", font=font, spacing=18)
        images.append(img)
    out = io.BytesIO()
    images[0].save(out, "PDF", resolution=150, save_all=True, append_images=images[1:])
    return out.getvalue()


PAGE_ONE = "Section 1. Termination\nEither party may terminate this agreement\nwith thirty days written notice."
PAGE_TWO = (
    "Section 2. Payment\nInvoices are payable within fifteen days\nof receipt by the customer."
)


@pytest.mark.unit
def test_low_confidence_page_quarantines_its_chunks_only() -> None:
    pdf = _image_pdf([PAGE_ONE, PAGE_TWO])
    parsed = parse("pdf", pdf, ocr=True)
    assert parsed.pages_without_text == [1, 2]
    texts = iter([(PAGE_ONE, 80), (PAGE_TWO, 6)])
    confidences = iter([0.96, 0.41])

    def recognize(_png: bytes) -> tuple[str, list[tuple[str, float]]]:
        # Page 1 is long enough to fill chunks of its own; the chunk that reaches page 2 is held as a whole.
        (page, times), conf = next(texts), next(confidences)
        heading, body = page.split("\n", 1)
        text = heading + "\n\n" + (body.replace("\n", " ") + " ") * times
        return text, [(w, conf) for w in text.split()]

    outcome = run_ocr(parsed, pdf, "pdf", recognize=recognize)
    assert outcome.quarantined_pages == [2]
    assert outcome.min_confidence == pytest.approx(0.41)
    assert parsed.pages_without_text == []
    chunks, _ = build_chunks(parsed.blocks)
    sources = chunk_sources(chunks, outcome)
    by_page = {(c.page_start, c.page_end): s for c, s in zip(chunks, sources, strict=True)}
    assert any(s.quarantined for s in sources) and not all(s.quarantined for s in sources)
    for (start, end), s in by_page.items():
        assert s.quarantined == (2 in range(start or 0, (end or start or 0) + 1))
        assert s.ocr_confidence is not None


@pytest.mark.unit
def test_text_layer_chunks_are_never_quarantined() -> None:
    parsed = ParsedDocument(
        blocks=[Block("Plain text layer paragraph " * 10, page=1)], page_count=1
    )
    outcome = run_ocr(parsed, b"", "pdf")
    assert outcome == OcrOutcome()
    chunks, _ = build_chunks(parsed.blocks)
    assert [s.quarantined for s in chunk_sources(chunks, outcome)] == [False] * len(chunks)


@pytest.mark.unit
def test_chunk_touching_a_quarantined_page_is_quarantined() -> None:
    outcome = OcrOutcome(
        {
            3: OcrPage(3, "x", 0.5, 0.9, True),
            4: OcrPage(4, "y", 0.99, 0.0, False),
        }
    )
    chunks, _ = build_chunks([Block("Body text on four. " * 30, page=4)])
    assert [s.quarantined for s in chunk_sources(chunks, outcome)] == [False] * len(chunks)
    spanning, _ = build_chunks([Block("Short three.", page=3), Block("Short four.", page=4)])
    assert chunk_sources(spanning, outcome)[0].quarantined


@pytest.mark.integration  # local socket or subprocess
@pytest.mark.skipif(not tesseract_available(), reason="tesseract 5 is not installed")
def test_real_tesseract_reads_a_clean_scan_above_the_threshold() -> None:
    pdf = _image_pdf([PAGE_ONE])
    parsed = parse("pdf", pdf, ocr=True)
    outcome = run_ocr(parsed, pdf, "pdf")
    page = outcome.pages[1]
    assert "terminate" in page.text.lower()
    assert page.confidence >= DEFAULT_THRESHOLD and not page.quarantined


# --- the database side: declared pairs, `quarantined`, quarantined chunks ---------------------------------------


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    from lmqa_db.migrate import drop_database, migrate
    from lmqa_models.settings import load_settings

    cfg = load_settings()
    name = f"lmqa_scratch_doclife_{os.getpid()}"  # not `lifecycle_`: tests/integration/test_stage1_lifecycle.py
    try:
        migrate(cfg, name)
    except psycopg.OperationalError as exc:  # pragma: no cover - no Postgres running
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    yield name
    drop_database(cfg, name)


@pytest.fixture
def doc(database: str) -> Iterator[tuple[psycopg.Connection[Any], dict[str, Any]]]:
    from lmqa_db import connect_role
    from lmqa_models.settings import load_settings

    with (
        connect_role(load_settings(), "postgres", database=database, row_factory=dict_row) as conn,
        conn.transaction(force_rollback=True),
    ):
        org, ws, owner, did = uuid4(), uuid4(), uuid4(), uuid4()
        conn.execute("insert into users (id, auth0_sub) values (%s, %s)", [owner, f"test|{owner}"])
        conn.execute(
            "insert into organizations (id, name, kind, status) values (%s, 'Org', 'legal', 'active')",
            [org],
        )
        conn.execute(
            "insert into workspaces (id, org_id, name, status) values (%s, %s, 'WS', 'active')",
            [ws, org],
        )
        conn.execute(
            "insert into documents (id, org_id, workspace_id, owner_id, title_ct, filename_ct, file_type,"
            " size_bytes, sha256, object_key, visibility, status, lifecycle)"
            " values (%s, %s, %s, %s, '\\x00', '\\x00', 'pdf', 1, 'x', 'k', 'private', 'processing',"
            " 'scanning')",
            [did, org, ws, owner],
        )
        yield conn, {"id": str(did), "org_id": org, "workspace_id": ws, "owner_id": owner}


def _lifecycle(conn: psycopg.Connection[Any], doc_id: str) -> str:
    row = conn.execute("select lifecycle from documents where id = %s", [doc_id]).fetchone()
    assert row is not None
    return row["lifecycle"]


@pytest.mark.integration
def test_malware_exit_is_quarantined_then_deletable(
    doc: tuple[psycopg.Connection[Any], dict[str, Any]],
) -> None:
    conn, d = doc
    assert not advance(conn, d["id"], "parsing", "indexing")  # not in `parsing`: no-op
    assert advance(conn, d["id"], "scanning", "quarantined")
    assert _lifecycle(conn, d["id"]) == "quarantined"
    with conn.transaction(force_rollback=True), pytest.raises(psycopg.errors.CheckViolation):
        advance(conn, d["id"], "quarantined", "indexing")  # no way back into the pipeline
    assert advance(conn, d["id"], "quarantined", "deleting")


@pytest.mark.integration
def test_happy_path_and_review_path_are_declared(
    doc: tuple[psycopg.Connection[Any], dict[str, Any]],
) -> None:
    conn, d = doc
    with conn.transaction(force_rollback=True), pytest.raises(psycopg.errors.CheckViolation):
        advance(conn, d["id"], "scanning", "indexed")  # the scan cannot be skipped
    for a, b in [("scanning", "parsing"), ("parsing", "ocr_review"), ("ocr_review", "indexing")]:
        assert advance(conn, d["id"], a, b)
    assert advance(conn, d["id"], "indexing", "indexed")


@pytest.mark.integration
def test_quarantined_chunks_have_no_embedding_and_no_full_text(
    doc: tuple[psycopg.Connection[Any], dict[str, Any]],
) -> None:
    conn, d = doc
    row: dict[str, Any] = {
        **{k: d[k] for k in ("org_id", "workspace_id", "owner_id")},
        "document_id": d["id"],
        "visibility": "private",
        "kind": "paragraph",
        "section": "Section 2",
        "section_ct": b"\x00",
        "page_start": 2,
        "page_end": 2,
        "char_start": 0,
        "char_end": 10,
        "clause_label": None,
        "spans": "[]",
        "overlap_tokens": 0,
        "text": "Invoices are payable within fifteen days",
        "text_ct": b"\x00",
        "text_sha256": "x",
        "token_count": 7,
        "embedding_model": None,
        "embedding": None,
        "ocr_confidence": 0.41,
    }
    held, kept = str(uuid4()), str(uuid4())
    conn.execute(CHUNK_INSERT, {**row, "id": held, "ordinal": 0, "quarantined": True})
    conn.execute(CHUNK_INSERT, {**row, "id": kept, "ordinal": 1, "quarantined": False})
    got = {
        str(r["id"]): r
        for r in conn.execute(
            "select id, quarantined, tsv::text as tsv, embedding from chunks where document_id = %s",
            [d["id"]],
        ).fetchall()
    }
    assert got[held]["tsv"] == "" and got[held]["embedding"] is None
    assert "invoic" in got[kept]["tsv"]
    dim = conn.execute(
        "select atttypmod from pg_attribute where attrelid = 'chunks'::regclass and attname = 'embedding'"
    ).fetchone()
    assert dim is not None
    size = (
        int(dim["atttypmod"]) if int(dim["atttypmod"]) > 0 else 3
    )  # -1: vector without a fixed size
    vector = "[" + ",".join(["0.1"] * size) + "]"
    with conn.transaction(force_rollback=True), pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("update chunks set embedding = %s::vector where id = %s", [vector, held])


# --- the pipeline end to end: Ingestor with the fake clamd, real keys (OpenBao) and RLS as svc_ingestion -----------


class RoleDb:
    """`Database.as_service` on one superuser connection: each call is a savepoint run as the service's role, so
    FORCE RLS, the policies and the column grants decide, and the whole test still rolls back."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self.conn = conn

    @contextmanager
    def as_service(self, name: str, claims: Claims) -> Iterator[psycopg.Connection[Any]]:
        try:
            with self.conn.transaction():
                self.conn.execute(
                    sql.SQL("set local role {}").format(sql.Identifier(SERVICE_ROLES[name]))
                )
                for key, value in claims.settings().items():
                    self.conn.execute("select set_config(%s, %s, true)", [f"app.{key}", value])
                yield self.conn
        finally:
            self.conn.execute("reset role")


@pytest.fixture(scope="module")
def provider() -> Any:
    import httpx

    from lmqa_keys import OpenBaoProvider
    from lmqa_models.infra import InfraConfigError

    try:
        bao = OpenBaoProvider()
        bao.ensure_mount()
    except (InfraConfigError, httpx.HTTPError) as exc:  # pragma: no cover - no OpenBao running
        pytest.skip(f"OpenBao unavailable: {exc}")
    return bao


@dataclass
class Line:
    conn: psycopg.Connection[Any]
    store: ObjectStore
    cipher: FieldCipher
    org: Any
    ws: Any
    owner: Any

    def document(self, file_type: str, data: bytes) -> tuple[str, str]:
        """A document as the upload leaves it with screening on: bytes stored, `processing`, `scanning`."""
        did = uuid4()
        key = ObjectStore.key(self.org, self.ws, did, file_type)
        self.store.put(key, data)
        self.cipher.new_document(self.conn, self.org, self.ws, did)
        seal = partial(self.cipher.seal, self.conn)
        self.conn.execute(
            "insert into documents (id, org_id, workspace_id, owner_id, title_ct, filename_ct, file_type,"
            " size_bytes, sha256, object_key, visibility, status, lifecycle)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, 'x', %s, 'private', 'processing', 'scanning')",
            [
                did,
                self.org,
                self.ws,
                self.owner,
                seal(Field.document("document.title", self.org, self.ws, did), "Scan test"),
                seal(Field.document("document.filename", self.org, self.ws, did), f"f.{file_type}"),
                file_type,
                len(data),
                key,
            ],
        )
        return str(did), key

    def ingestor(self, scanner: Any, recognize: Any = None) -> Ingestor:
        embedder = EmbeddingRouter(load_settings())  # never called: no chunk below is embeddable
        return Ingestor(
            RoleDb(self.conn),  # pyright: ignore[reportArgumentType] - the as_service subset is enough
            self.store,
            embedder,
            self.cipher,
            workers=1,
            scanner=scanner,
            recognize=recognize,
            screening=True,
        )

    def row(self, doc_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "select status, lifecycle, error, chunk_count from documents where id = %s", [doc_id]
        ).fetchone()
        assert row is not None
        return row

    def actions(self, doc_id: str) -> list[str]:
        return [
            r["action"]
            for r in self.conn.execute(
                "select action from audit_events where target_id = %s order by id", [doc_id]
            ).fetchall()
        ]


@pytest.fixture
def line(database: str, provider: Any, tmp_path: Path) -> Iterator[Line]:
    from lmqa_db import connect_role
    from lmqa_keys import KeyRing

    ring = KeyRing(provider)
    org, ws, owner = uuid4(), uuid4(), uuid4()
    with (
        connect_role(load_settings(), "postgres", database=database, row_factory=dict_row) as conn,
        conn.transaction(force_rollback=True),
    ):
        conn.execute("insert into users (id, auth0_sub) values (%s, %s)", [owner, f"test|{owner}"])
        conn.execute(
            "insert into organizations (id, name, kind, status) values (%s, 'Org', 'legal', 'active')",
            [org],
        )
        conn.execute(
            "insert into workspaces (id, org_id, name, status) values (%s, %s, 'WS', 'active')",
            [ws, org],
        )
        conn.execute(
            "insert into memberships (user_id, org_id, workspace_id, role, status)"
            " values (%s, %s, %s, 'tenant', 'active')",
            [owner, org, ws],
        )
        ring.ensure_workspace_key(conn, org, ws)
        yield Line(conn, ObjectStore(tmp_path / "objects"), FieldCipher(ring), org, ws, owner)
    provider.destroy_now(f"lmqa-org-{org}")


@pytest.mark.integration
@pytest.mark.control
def test_pipeline_quarantines_eicar_and_deletes_the_bytes(line: Line, clamd: FakeClamd) -> None:
    """R-41.3 with the EICAR control: `scanning -> quarantined`, status `failed`, bytes gone, nothing parsed."""
    doc_id, key = line.document("txt", b"Invoice\n\n" + EICAR)
    line.ingestor(clamav_scanner("127.0.0.1", clamd.port)).run_safely(doc_id)
    row = line.row(doc_id)
    assert (row["status"], row["lifecycle"], row["error"]) == (
        "failed",
        "quarantined",
        MALWARE_MESSAGE,
    )
    assert row["chunk_count"] in (None, 0)
    with pytest.raises(FileNotFoundError):
        line.store.get(key)
    assert line.actions(doc_id) == ["document.quarantined"]
    meta = line.conn.execute(
        "select meta from audit_events where target_id = %s", [doc_id]
    ).fetchone()
    assert meta is not None and meta["meta"]["signature"] == "Eicar-Test-Signature"


@pytest.mark.integration
def test_pipeline_fails_closed_when_the_scanner_is_unreachable(line: Line) -> None:
    """R-41.3 fail closed: no clean answer, so nothing is parsed; the document waits in `scanning` with its bytes."""
    doc_id, key = line.document("txt", b"A harmless contract paragraph. " * 20)
    line.ingestor(clamav_scanner("127.0.0.1", _closed_port())).run_safely(doc_id)
    row = line.row(doc_id)
    assert (row["status"], row["lifecycle"]) == ("processing", "scanning")
    assert line.store.get(key)
    count = line.conn.execute(
        "select count(*) as n from chunks where document_id = %s", [doc_id]
    ).fetchone()
    assert count is not None and count["n"] == 0
    assert line.actions(doc_id) == []


def _with_open_action(pdf: bytes) -> bytes:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, TextStringObject

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    writer._root_object[NameObject("/OpenAction")] = DictionaryObject(
        {
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("app.alert(1)"),
        }
    )
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.integration
def test_pipeline_sanitizes_then_parks_low_ocr_confidence_in_review(
    line: Line, clamd: FakeClamd
) -> None:
    """R-41.3 and R-42.3: active content is removed before parsing; a scanned page below 0.85 becomes quarantined
    chunks (no embedding, no full text) and the document waits in `ocr_review`, unsearchable."""
    pdf = _with_open_action(_image_pdf([PAGE_TWO]))
    doc_id, key = line.document("pdf", pdf)

    def blurry(_png: bytes) -> tuple[str, list[tuple[str, float]]]:
        return PAGE_TWO, [(w, 0.41) for w in PAGE_TWO.split()]

    ingestor = line.ingestor(clamav_scanner("127.0.0.1", clamd.port), blurry)
    ingestor.run_safely(doc_id)
    row = line.row(doc_id)
    assert (row["status"], row["lifecycle"]) == ("processing", "ocr_review")
    assert b"app.alert" not in line.store.get(key)  # the stored original is the sanitized one
    chunks = line.conn.execute(
        "select quarantined, embedding is null as unembedded, tsv::text as tsv, ocr_confidence"
        " from chunks where document_id = %s",
        [doc_id],
    ).fetchall()
    assert chunks and all(c["quarantined"] and c["unembedded"] and c["tsv"] == "" for c in chunks)
    assert {round(float(c["ocr_confidence"]), 2) for c in chunks} == {0.41}
    assert line.actions(doc_id) == ["document.sanitized", "document.ocr_review"]
    ingestor.run_safely(doc_id)  # a resumed job leaves a document in review alone
    assert line.row(doc_id)["lifecycle"] == "ocr_review"
    assert len(clamd.received) == 1
