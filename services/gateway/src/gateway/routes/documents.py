"""Document controls (task 23.5; §15.6, §15.7; R-5.3, R-17.6, R-17.7, R-36.1, R-42.4, R-74.1, R-75.1).

The service is `prod.documents_extra`: `ingestion.document_controls.DocumentControls` in process
(`gateway_inprocess.documents_extra`), or `gateway.clients.documents.DocumentsClient` (the ingestion deployable's
`ingestion.controls_api` routes) with `SERVICE_TRANSPORT=http`. Every route is in contracts/authz-matrix.yaml (block
"Task 23.5"); the guard applies the roles, the flag (404 while off), step-up and `Idempotency-Key`:

    GET    /v1/documents/{doc_id}/pages/{page}               admin, tenant; not in §15 (malware_scan_ocr)
    POST   /v1/documents/{doc_id}/ocr-review                 admin, tenant (malware_scan_ocr)
    PATCH  /v1/documents/{doc_id}                            admin, tenant; owner only (matters_walls_tiers)
    GET    /v1/documents/{doc_id}/download                   admin, tenant; visibility re-checked under RLS
    GET    /v1/workspace/held-documents                      admin (envelope_encryption)
    POST   /v1/workspace/held-documents/{doc_id}/reassign    admin (envelope_encryption)
    DELETE /v1/workspace/held-documents/{doc_id}             admin, step-up; the document key is destroyed
                                                             (envelope_encryption)

The download answers the original's bytes, not a presigned URL: originals are encrypted under the document key at
the application level (R-52), so an object-store URL would hand out ciphertext.
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import base64
import re
import uuid
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.responses import Response
from pydantic import BaseModel, Field


class Correction(BaseModel):
    chunk_id: uuid.UUID
    text: str = Field(min_length=1, max_length=20_000)


class OcrReviewBody(BaseModel):
    """Corrected text for quarantined chunks; an empty list accepts the OCR text as it is."""

    corrections: list[Correction] = Field(default_factory=list, max_length=500)


class DocumentPatch(BaseModel):
    """Only the fields sent change. `matter_id: null` moves the document out of its matter (visibility private)."""

    title: str | None = Field(default=None, max_length=200)
    visibility: str | None = Field(default=None, pattern="^(private|matter)$")
    matter_id: uuid.UUID | None = None
    confidentiality_tier: int | None = Field(default=None, ge=1, le=4)


class ReassignBody(BaseModel):
    user_id: uuid.UUID


def documents_extra(svc: Any) -> Any:
    """In process: `prod.documents_extra`. Over HTTP the documents client has the same methods."""
    prod: Any = svc.production
    return getattr(prod, "documents_extra", None) or svc.documents


def _disposition(filename: str) -> str:
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)[:150] or "document"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename[:150])}"


def register_documents_routes(app: FastAPI, svc: Any, P: Any) -> None:
    @app.get("/v1/documents/{doc_id}/pages/{page}")
    def ocr_page(p: P, doc_id: uuid.UUID, page: int) -> dict[str, Any]:
        # Page image and the extracted text of its quarantined chunks; owner or admin (not in §15).
        return documents_extra(svc).ocr_page(p, str(doc_id), page)

    @app.post("/v1/documents/{doc_id}/ocr-review")
    def ocr_review(p: P, doc_id: uuid.UUID, body: OcrReviewBody) -> dict[str, Any]:
        corrections = [{"chunk_id": str(c.chunk_id), "text": c.text} for c in body.corrections]
        return documents_extra(svc).ocr_review(p, str(doc_id), corrections)

    @app.patch("/v1/documents/{doc_id}")
    def update_document(p: P, doc_id: uuid.UUID, body: DocumentPatch) -> dict[str, Any]:
        fields = body.model_dump(exclude_unset=True)
        if fields.get("matter_id") is not None:
            fields["matter_id"] = str(fields["matter_id"])
        return documents_extra(svc).update_document(p, str(doc_id), **fields)

    @app.get("/v1/documents/{doc_id}/download", response_class=Response)
    def download(p: P, doc_id: uuid.UUID) -> Response:
        item = documents_extra(svc).download(p, str(doc_id))
        return Response(
            content=base64.b64decode(item["data"]),
            media_type=item["content_type"],
            headers={
                "Content-Disposition": _disposition(str(item["filename"])),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/v1/workspace/held-documents")
    def held_documents(p: P) -> list[dict[str, Any]]:
        # Metadata only: ID, size, date, matter label (R-17.6). Never the title, file name or text.
        return documents_extra(svc).held_documents(p)

    @app.post("/v1/workspace/held-documents/{doc_id}/reassign")
    def reassign_held(p: P, doc_id: uuid.UUID, body: ReassignBody) -> dict[str, Any]:
        return documents_extra(svc).reassign_held(p, str(doc_id), str(body.user_id))

    @app.delete("/v1/workspace/held-documents/{doc_id}", status_code=204)
    def delete_held(p: P, doc_id: uuid.UUID) -> Response:
        # Crypto-shred through app_held_shred (the 19.7 shred path); the matrix requires step-up.
        documents_extra(svc).delete_held(p, str(doc_id))
        return Response(status_code=204)
