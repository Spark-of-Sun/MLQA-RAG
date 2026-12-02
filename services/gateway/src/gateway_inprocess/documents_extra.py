"""The in-process document controls (task 23.5): `ingestion.document_controls.DocumentControls` over the process's
database, field cipher and ingestor (`gateway_inprocess.app.Services`). The routes are the edge's
(`gateway.routes.documents`); with `SERVICE_TRANSPORT=http` they call `gateway.clients.documents.DocumentsClient`,
which has the same methods."""

from __future__ import annotations

from typing import Any

from ingestion.document_controls import DocumentControls, create_document_controls


def attach_documents_extra(prod: Any) -> DocumentControls:
    """Set `prod.documents_extra` (a `ProductionServices`) and return it."""
    mvp = prod.mvp
    prod.documents_extra = create_document_controls(prod.settings, mvp.db, mvp.keys, mvp.ingestor)
    return prod.documents_extra
