"""`DocumentService` over HTTP (task 7.6, `SERVICE_TRANSPORT=http`): the ingestion deployable's `/internal/v1/documents`
routes (`ingestion.api`), with the signatures and return values the gateway routes use in-process."""

from __future__ import annotations

from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.principal import Principal

BASE = "/internal/v1/documents"


class DocumentsClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def list(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", BASE, p) or []

    def upload(  # noqa: PLR0913, PLR0917 - same signature as DocumentService.upload
        self,
        p: Principal,
        filename: str,
        data: bytes,
        visibility: str | None,
        title: str | None = None,
        share_with: list[str] | None = None,
    ) -> dict[str, Any]:
        form: dict[str, Any] = {}
        if visibility is not None:
            form["visibility"] = visibility
        if title is not None:
            form["title"] = title
        if share_with:
            form["share_with"] = list(share_with)  # httpx sends a list as repeated form fields
        return self._c.call("POST", BASE, p, files={"file": (filename, data)}, data=form)

    def start_upload(  # noqa: PLR0913, PLR0917 - same signature as DocumentService.start_upload
        self,
        p: Principal,
        filename: str,
        size: int,
        sha256: str,
        visibility: str | None,
        title: str | None = None,
        share_with: list[str] | None = None,
    ) -> dict[str, Any]:
        body = {
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "visibility": visibility,
            "title": title,
            "share_with": share_with,
        }
        return self._c.call("POST", f"{BASE}/uploads", p, json_body=body)

    def complete_upload(self, p: Principal, doc_id: str) -> dict[str, Any]:
        return self._c.call("POST", f"{BASE}/{doc_id}/complete", p)

    def get(self, p: Principal, doc_id: str) -> dict[str, Any]:
        return self._c.call("GET", f"{BASE}/{doc_id}", p)

    def delete(self, p: Principal, doc_id: str) -> None:
        self._c.call("DELETE", f"{BASE}/{doc_id}", p)

    # --- task 23.5: document controls (`ingestion.controls_api`); same surface as
    # `ingestion.document_controls.DocumentControls`, which `gateway_inprocess.documents_extra` builds in process.

    def ocr_page(self, p: Principal, doc_id: str, page: int) -> dict[str, Any]:
        return self._c.call("GET", f"{BASE}/{doc_id}/pages/{int(page)}", p)

    def ocr_review(
        self, p: Principal, doc_id: str, corrections: list[dict[str, str]]
    ) -> dict[str, Any]:
        return self._c.call(
            "POST", f"{BASE}/{doc_id}/ocr-review", p, json_body={"corrections": corrections}
        )

    def update_document(self, p: Principal, doc_id: str, **fields: Any) -> dict[str, Any]:
        return self._c.call("PATCH", f"{BASE}/{doc_id}", p, json_body=fields)

    def download(self, p: Principal, doc_id: str) -> dict[str, Any]:
        return self._c.call("GET", f"{BASE}/{doc_id}/download", p)

    def held_documents(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", HELD, p) or []

    def reassign_held(self, p: Principal, doc_id: str, user_id: str) -> dict[str, Any]:
        return self._c.call("POST", f"{HELD}/{doc_id}/reassign", p, json_body={"user_id": user_id})

    def delete_held(self, p: Principal, doc_id: str) -> None:
        self._c.call("DELETE", f"{HELD}/{doc_id}", p)


HELD = "/internal/v1/workspace/held-documents"
