"""Ingestion deployable (blueprint 4.2 port 8001, R-83.2, KD-1): data plane, own role `svc_ingestion`, read-write
Qdrant key and the ingestion object-store credentials.

    uvicorn ingestion.asgi:app --host 0.0.0.0 --port 8001

Besides the shared `/v1/health`, `/v1/ready` and `/internal/v1/context` (`lmqa_auth.service_app`), it hosts the
`DocumentService` and ingestor the gateway builds in-process (`ingestion.create_ingestion`), for the gateway's
`SERVICE_TRANSPORT=http` clients (task 7.6, `gateway.clients.documents`):

  GET    /internal/v1/documents                    list the caller's visible documents
  POST   /internal/v1/documents                    one-step multipart upload (`file`, `visibility`, `title`,
                                                   repeated `share_with`)
  POST   /internal/v1/documents/uploads            step 1 of the presigned upload
  POST   /internal/v1/documents/{doc_id}/complete  step 2 of the presigned upload
  GET    /internal/v1/documents/{doc_id}           one document
  DELETE /internal/v1/documents/{doc_id}           delete (204)

Task 23.5 adds the document controls (OCR review page and corrections, PATCH, download, the holding queue) from
`ingestion.controls_api`.
Every internal route needs the gateway's service credential and a context token for audience `ingestion`. The
caller's principal comes only from the verified token and the database (`lmqa_auth.rpc.require_current`, R-1.10),
never from the request body. The gateway keeps authorization (the matrix), the `object_store` flag on the one-step
route and the upload quota; this app does not repeat them. The worker is `python -m ingestion.production worker`.
"""

# No `from __future__ import annotations`: route signatures use local `Depends(...)` aliases that FastAPI must
# resolve (Python 3.14 defers annotations natively).

import logging
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ingestion import create_ingestion
from ingestion.controls_api import include_document_controls
from lmqa_auth.context import ContextClaims
from lmqa_auth.rpc import principal_from_context, require_current
from lmqa_auth.service_app import create_service_app
from lmqa_db import Database, StalePrincipalError
from lmqa_keys import field_cipher_from_settings
from lmqa_models.principal import Principal
from lmqa_models.settings import load_settings

SERVICE = "ingestion"
log = logging.getLogger("ingestion.api")


class UploadStart(BaseModel):
    """Step 1 of the presigned upload (R-41.1), with the gateway route's bounds (`gateway.app.UploadStart`)."""

    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    visibility: str | None = Field(default=None, max_length=20)
    title: str | None = Field(default=None, max_length=200)
    share_with: list[str] | None = Field(default=None, max_length=200)


def create_app() -> FastAPI:  # noqa: C901 - one linear wiring of the routes
    settings = load_settings()
    # The lmqa_app pool (DocumentService's RLS reads) and this service's own role only; no identity or audit pool.
    db = Database(settings, services=(SERVICE,))
    # The field cipher seals titles, file names and chunk text with document keys. Ingestion cannot import identity
    # (import-linter independence), so no key provisioner is set here: a workspace without a content key must get
    # one through identity first (the gateway's in-process path sets `identity.ensure_keys`).
    keys = field_cipher_from_settings()
    documents, ingestor = create_ingestion(settings, db, keys=keys)

    def start() -> None:
        db.open()
        if n := ingestor.resume_pending():
            log.info("resumed %d pending ingestion job(s)", n)

    def stop() -> None:
        ingestor.shutdown()
        db.close()

    app, context = create_service_app(
        SERVICE,
        ready=db.ping,
        on_startup=[start],
        on_shutdown=[stop],
        refused=(StalePrincipalError,),
    )

    def current_pv(user_id: str) -> int | None:
        with db.scoped(user_id) as s:
            row = s.execute("select app_principal_version() as pv").fetchone()
        return int(row["pv"]) if row and row["pv"] is not None else None

    def principal(claims: Annotated[ContextClaims, Depends(context)]) -> Principal:
        p = require_current(principal_from_context(claims), current_pv)
        if p.membership is None:
            raise HTTPException(401, "invalid context token")
        return p

    P = Annotated[Principal, Depends(principal)]

    @app.get("/internal/v1/documents")
    def list_documents(p: P) -> list[dict[str, Any]]:
        return documents.list(p)

    @app.post("/internal/v1/documents", status_code=201)
    def upload(
        p: P,
        file: Annotated[UploadFile, File()],
        visibility: Annotated[str | None, Form()] = None,
        title: Annotated[str | None, Form(max_length=200)] = None,
        share_with: Annotated[list[str] | None, Form()] = None,
    ) -> dict[str, Any]:
        # One byte over the limit is enough for DocumentService to refuse the upload as too large.
        data = file.file.read(settings.upload_max_mb * 1024 * 1024 + 1)
        return documents.upload(p, file.filename or "upload", data, visibility, title, share_with)

    @app.post("/internal/v1/documents/uploads", status_code=201)
    def start_upload(p: P, body: UploadStart) -> dict[str, Any]:
        return documents.start_upload(
            p, body.filename, body.size, body.sha256, body.visibility, body.title, body.share_with
        )

    @app.post("/internal/v1/documents/{doc_id}/complete")
    def complete_upload(p: P, doc_id: UUID) -> dict[str, Any]:
        return documents.complete_upload(p, str(doc_id))

    @app.get("/internal/v1/documents/{doc_id}")
    def get_document(p: P, doc_id: UUID) -> dict[str, Any]:
        return documents.get(p, str(doc_id))

    @app.delete("/internal/v1/documents/{doc_id}", status_code=204)
    def delete_document(p: P, doc_id: UUID) -> Response:
        documents.delete(p, str(doc_id))
        return Response(status_code=204)

    include_document_controls(app, P, settings=settings, db=db, keys=keys, ingestor=ingestor)
    return app
