"""Internal routes for the document controls (task 23.5, `ingestion.document_controls`), for the gateway's
`SERVICE_TRANSPORT=http` client (`gateway.clients.documents`). Included from `ingestion.api.create_app`:

  GET    /internal/v1/documents/{doc_id}/pages/{page}         OCR review: page image and quarantined text
  POST   /internal/v1/documents/{doc_id}/ocr-review           corrected text -> version n + 1 (human_corrected)
  PATCH  /internal/v1/documents/{doc_id}                      title, matter, visibility, confidentiality tier
  GET    /internal/v1/documents/{doc_id}/download             the original (base64) after the RLS check
  GET    /internal/v1/workspace/held-documents                metadata-only holding queue
  POST   /internal/v1/workspace/held-documents/{doc_id}/reassign
  DELETE /internal/v1/workspace/held-documents/{doc_id}       crypto-shred (204)

The caller's principal comes from the verified context token only (`P`); the gateway keeps the matrix, flags and
step-up.
"""

# No `from __future__ import annotations`: route signatures use the caller's principal alias `P`, which FastAPI must
# resolve (as in gateway.production).

from typing import Any
from uuid import UUID

from fastapi import FastAPI
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ingestion.document_controls import DocumentControls


class Correction(BaseModel):
    chunk_id: UUID
    text: str = Field(min_length=1, max_length=20_000)


class OcrReviewBody(BaseModel):
    corrections: list[Correction] = Field(default_factory=list, max_length=500)


class DocumentPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    visibility: str | None = Field(default=None, pattern="^(private|matter)$")
    matter_id: UUID | None = None
    confidentiality_tier: int | None = Field(default=None, ge=1, le=4)


class ReassignBody(BaseModel):
    user_id: UUID


def patch_fields(body: DocumentPatch) -> dict[str, Any]:
    """Only the fields the caller sent; `matter_id: null` clears the matter."""
    out = body.model_dump(exclude_unset=True)
    if out.get("matter_id") is not None:
        out["matter_id"] = str(out["matter_id"])
    return out


def include_document_controls(  # noqa: PLR0913 - the app, its principal alias and the controls' collaborators
    app: FastAPI, P: Any, *, settings: Any, db: Any, keys: Any, ingestor: Any
) -> None:
    """Build the controls over the ingestion app's database, cipher and ingestor, and add their routes."""
    from ingestion.document_controls import create_document_controls

    register_controls_routes(app, P, create_document_controls(settings, db, keys, ingestor))


def register_controls_routes(app: FastAPI, P: Any, controls: DocumentControls) -> None:
    base = "/internal/v1/documents"
    held = "/internal/v1/workspace/held-documents"

    @app.get(base + "/{doc_id}/pages/{page}")
    def ocr_page(p: P, doc_id: UUID, page: int) -> dict[str, Any]:
        return controls.ocr_page(p, str(doc_id), page)

    @app.post(base + "/{doc_id}/ocr-review")
    def ocr_review(p: P, doc_id: UUID, body: OcrReviewBody) -> dict[str, Any]:
        return controls.ocr_review(
            p,
            str(doc_id),
            [{"chunk_id": str(c.chunk_id), "text": c.text} for c in body.corrections],
        )

    @app.patch(base + "/{doc_id}")
    def update_document(p: P, doc_id: UUID, body: DocumentPatch) -> dict[str, Any]:
        return controls.update_document(p, str(doc_id), **patch_fields(body))

    @app.get(base + "/{doc_id}/download")
    def download(p: P, doc_id: UUID) -> dict[str, Any]:
        return controls.download(p, str(doc_id))

    @app.get(held)
    def held_documents(p: P) -> list[dict[str, Any]]:
        return controls.held_documents(p)

    @app.post(held + "/{doc_id}/reassign")
    def reassign_held(p: P, doc_id: UUID, body: ReassignBody) -> dict[str, Any]:
        return controls.reassign_held(p, str(doc_id), str(body.user_id))

    @app.delete(held + "/{doc_id}", status_code=204)
    def delete_held(p: P, doc_id: UUID) -> Response:
        controls.delete_held(p, str(doc_id))
        return Response(status_code=204)
