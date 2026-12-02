"""Document controls (task 23.5): OCR review, the owner's tier and matter change, download, and the workspace
admin's holding queue (R-5.3, R-17.6, R-17.7, R-36.1, R-36.6, R-42.4, R-74.1, R-75.1).

  ocr_page          the page image (PDF pages rendered with pypdfium2) and the extracted text of the quarantined
                    chunks on that page; owner or admin, document in `ocr_review`
  ocr_review        corrected text for quarantined chunks: `Ingestor.accept_ocr_review` creates version n + 1 with
                    `text_source = human_corrected` and the original offsets
  update_document   title, matter, visibility and tier, owner only, tier within `app_upload_ceiling`; the outbox
                    trigger writes `index_outbox` in the same transaction (app_document_update)
  download          the original bytes after a visibility check under RLS
  held_documents    metadata only (ID, size, date, matter label); never the title, file name or text
  reassign_held     to another active tenant (on the document's matter: a live grant at or above its tier, no wall)
  delete_held       crypto-shred through app_held_shred (the 19.7 shred path: `deleting`, the document key
                    overwritten, a tombstone naming the admin), then the original object, then `deleted`

Every read of document content runs under RLS (`Database.scoped`). The holding-queue actions run as svc_ingestion
under the admin's claims through SECURITY DEFINER functions that re-check the caller (db/policies/
47_document_controls.sql); the admin never reads a held document's row. Audit metadata carries IDs and counts only.
"""

from __future__ import annotations

import base64
import io
import uuid
from typing import Any

import psycopg

import lmqa_audit
from ingestion.documents import CONTENT_TYPES, open_document
from ingestion.pipeline import MAX_CORRECTION_CHARS, Ingestor
from lmqa_db import Claims, Database
from lmqa_keys import Field, FieldCipher
from lmqa_models.errors import BadRequest, Conflict, Forbidden, NotFound
from lmqa_models.principal import Principal
from lmqa_models.settings import Settings
from lmqa_objectstore import EXTENSIONS, ObjectStore

PAGE_SCALE = 2  # 144 dpi: legible beside the editor, a fraction of the OCR raster
VISIBILITIES = ("private", "matter")
_UNSET: Any = object()


def _claims(p: Principal) -> Claims:
    return Claims(user_id=uuid.UUID(p.user_id))


def _merged(
    cur: dict[str, Any], visibility: Any, matter_id: Any, tier: Any
) -> tuple[str, Any, int]:
    """(visibility, matter, tier) after a PATCH: unsent fields keep their value; a matter alone implies `matter`
    visibility and a null matter `private`; `private` has no matter and `matter` needs one."""
    vis = cur["visibility"] if visibility is _UNSET or visibility is None else visibility
    matter = cur["matter_id"] if matter_id is _UNSET else matter_id
    if matter_id is not _UNSET and visibility is _UNSET:
        vis = "matter" if matter else "private"
    if vis not in VISIBILITIES:
        raise BadRequest("Visibility must be private or matter.")
    if vis == "private":
        matter = None
    elif matter is None:
        raise BadRequest("Choose the matter this document belongs to.")
    new_tier = cur["tier"] if tier is _UNSET or tier is None else int(tier)
    if not 1 <= new_tier <= 4:
        raise BadRequest("The confidentiality tier must be 1 to 4.")
    return vis, matter, new_tier


def _render_pdf_page(data: bytes, number: int) -> bytes:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(data)
    try:
        bitmap = pdf[number - 1].render(scale=PAGE_SCALE).to_pil()
    finally:
        pdf.close()
    buf = io.BytesIO()
    bitmap.save(buf, format="PNG")
    return buf.getvalue()


class DocumentControls:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        keys: FieldCipher,
        ingestor: Ingestor,
        store: ObjectStore,
    ) -> None:
        self._s = settings
        self._db = db
        self._keys = keys
        self._ingestor = ingestor
        self._store = store

    # --- OCR review (R-42.4) ------------------------------------------------------------------------------------

    def _reviewable(self, p: Principal, doc_id: str) -> dict[str, Any]:
        """The document if the caller can read it under RLS and is its owner or the workspace admin; else 404."""
        m = p.membership
        assert m is not None
        with self._db.scoped(p.user_id) as scope:
            row = scope.execute(
                "select id, org_id, workspace_id, owner_id, file_type, object_key, lifecycle, page_count,"
                " current_version from documents where id = %s",
                [doc_id],
            ).fetchone()
        if row is None or (str(row["owner_id"]) != p.user_id and m.role != "admin"):
            raise NotFound("Document not found.")
        return dict(row)

    def _quarantined(self, doc: dict[str, Any], claims: Claims) -> list[dict[str, Any]]:
        with self._db.as_service("ingestion", claims) as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "select id, org_id, workspace_id, document_id, version, ordinal, page_start, page_end,"
                    " char_start, char_end, ocr_confidence, text_ct, section_ct from chunks"
                    " where document_id = %s and quarantined order by ordinal",
                    [doc["id"]],
                ).fetchall()
            ]
            for r in rows:
                self._keys.open_chunk_row(conn, r)
        return rows

    def ocr_page(self, p: Principal, doc_id: str, page: int) -> dict[str, Any]:
        doc = self._reviewable(p, doc_id)
        if doc["lifecycle"] != "ocr_review" or page < 1 or page > int(doc["page_count"] or 0):
            raise NotFound("Page not found.")
        # Quarantined chunks are written as the uploader; they are read with the uploader's claims too (17_ingestion).
        chunks = self._quarantined(doc, self._uploader_claims(doc))
        pages = sorted(
            {
                n
                for c in chunks
                for n in range(int(c["page_start"] or 0), int(c["page_end"] or 0) + 1)
                if n > 0
            }
        )
        image = None
        if doc["file_type"] == "pdf":
            image = base64.b64encode(
                _render_pdf_page(self._store.get(doc["object_key"]), page)
            ).decode()
        return {
            "document_id": str(doc["id"]),
            "page": page,
            "page_count": int(doc["page_count"] or 0),
            "quarantined_pages": pages,
            "image": image,
            "image_type": "image/png" if image else None,
            "chunks": [
                {
                    "id": str(c["id"]),
                    "ordinal": c["ordinal"],
                    "page_start": c["page_start"],
                    "page_end": c["page_end"],
                    "char_start": c["char_start"],
                    "char_end": c["char_end"],
                    "ocr_confidence": c["ocr_confidence"],
                    "section": c["section"],
                    "text": c["text"] or "",
                }
                for c in chunks
                if (c["page_start"] or 0) <= page <= (c["page_end"] or c["page_start"] or 0)
            ],
        }

    def ocr_review(
        self, p: Principal, doc_id: str, corrections: list[dict[str, str]]
    ) -> dict[str, Any]:
        doc = self._reviewable(p, doc_id)
        if doc["lifecycle"] != "ocr_review":
            raise Conflict("This document is not waiting for OCR review.")
        fixed: dict[str, str] = {}
        for c in corrections:
            text = (c.get("text") or "").strip()
            if not text:
                raise BadRequest("Corrected text cannot be empty.")
            if len(text) > MAX_CORRECTION_CHARS:
                raise BadRequest(f"Corrected text is limited to {MAX_CORRECTION_CHARS} characters.")
            fixed[str(uuid.UUID(str(c.get("chunk_id"))))] = text
        try:
            released = self._ingestor.accept_ocr_review(doc_id, p.user_id, fixed or None)
        except ValueError as exc:
            raise BadRequest("A correction names text that is not waiting for review.") from exc
        with self._db.scoped(p.user_id) as scope:
            row = scope.execute(
                "select lifecycle, current_version from documents where id = %s", [doc_id]
            ).fetchone()
        return {
            "document_id": doc_id,
            "released_chunks": released,
            "corrected_chunks": len(fixed),
            "version": int(row["current_version"]) if row else None,
            "lifecycle": row["lifecycle"] if row else None,
        }

    def _uploader_claims(self, doc: dict[str, Any]) -> Claims:
        with self._db.as_service("ingestion", Claims(actor="ingestion:ocr_review")) as conn:
            r = conn.execute("select app_ingest_principal(%s) as owner", [doc["id"]]).fetchone()
        if not r or not r["owner"]:
            raise NotFound("Page not found.")
        return Claims(user_id=r["owner"])

    # --- owner's controls (R-5.3, R-36.1, R-75.1) ---------------------------------------------------------------

    def update_document(  # noqa: PLR0913 - the patchable fields, each optional
        self,
        p: Principal,
        doc_id: str,
        *,
        title: str | None = _UNSET,
        visibility: str | None = _UNSET,
        matter_id: str | None = _UNSET,
        confidentiality_tier: int | None = _UNSET,
    ) -> dict[str, Any]:
        m = p.membership
        assert m is not None and m.workspace_id is not None
        with self._db.scoped(p.user_id) as scope:
            cur = scope.execute(
                "select id, owner_id, visibility, matter_id, tier from documents where id = %s",
                [doc_id],
            ).fetchone()
        if cur is None:
            raise NotFound("Document not found.")
        if str(cur["owner_id"]) != p.user_id:
            raise Forbidden("Only the owner can change this document.")
        vis, matter, tier = _merged(dict(cur), visibility, matter_id, confidentiality_tier)
        changed = [
            name
            for name, given in (
                ("title", title),
                ("visibility", visibility),
                ("matter", matter_id),
                ("tier", confidentiality_tier),
            )
            if given is not _UNSET
        ]
        try:
            with self._db.as_service("ingestion", _claims(p)) as conn:
                title_ct = None
                if title is not _UNSET and title is not None:
                    clean = " ".join(title.split())[:200]
                    if not clean:
                        raise BadRequest("The title cannot be empty.")
                    title_ct = self._keys.seal(
                        conn,
                        Field.document("document.title", m.org_id, m.workspace_id, doc_id),
                        clean,
                    )
                ok = conn.execute(
                    "select app_document_update(%s, %s, %s, %s, %s::smallint) as ok",
                    [doc_id, title_ct, vis, matter, tier],
                ).fetchone()
                if not ok or not ok["ok"]:
                    raise Conflict("This document cannot be changed now.")
                lmqa_audit.append(
                    conn,
                    org_id=m.org_id,
                    workspace_id=m.workspace_id,
                    actor_id=p.user_id,
                    action="document.updated",
                    target_type="document",
                    target_id=doc_id,
                    payload={
                        "changed": changed,
                        "visibility": vis,
                        "matter_id": str(matter) if matter else None,
                        "tier": tier,
                    },
                )
        except (
            psycopg.errors.InsufficientPrivilege
        ) as exc:  # tier above the caller's ceiling (R-5.3)
            raise Forbidden("The tier is above what you may set on this matter.") from exc
        except psycopg.errors.ForeignKeyViolation as exc:  # a matter outside the workspace
            raise NotFound("Matter not found.") from exc
        with self._db.scoped(p.user_id) as scope:
            row = scope.execute(
                "select id, org_id, workspace_id, title_ct, filename_ct, visibility, matter_id, tier, lifecycle,"
                " status, current_version, updated_at from documents where id = %s",
                [doc_id],
            ).fetchone()
            if row is None:  # moved where the owner can no longer read it
                return {"id": doc_id}
            item = open_document(self._keys, scope, dict(row))
        item["id"] = str(item["id"])
        item["matter_id"] = str(item["matter_id"]) if item["matter_id"] else None
        item["confidentiality_tier"] = item.pop("tier")
        item["updated_at"] = item["updated_at"].isoformat()
        return item

    def download(self, p: Principal, doc_id: str) -> dict[str, Any]:
        """The original, after the visibility check under RLS (R-75.1). Originals are encrypted under the document
        key (R-52), so the bytes are decrypted here and never served from a presigned object URL."""
        with self._db.scoped(p.user_id) as scope:
            row = scope.execute(
                "select id, org_id, workspace_id, title_ct, filename_ct, file_type, object_key, lifecycle"
                " from documents where id = %s",
                [doc_id],
            ).fetchone()
            if row is None or row["lifecycle"] in (
                "uploading",
                "quarantined",
                "deleting",
                "deleted",
            ):
                raise NotFound("Document not found.")
            item = open_document(self._keys, scope, dict(row))
            m = p.membership
            assert m is not None
            lmqa_audit.append(
                scope,
                org_id=m.org_id,
                workspace_id=m.workspace_id,
                actor_id=p.user_id,
                action="document.downloaded",
                target_type="document",
                target_id=doc_id,
                payload={"type": row["file_type"]},
            )
        data = self._store.get(row["object_key"])
        name = item.get("filename") or f"document{EXTENSIONS.get(row['file_type'], '')}"
        return {
            "filename": name,
            "content_type": CONTENT_TYPES.get(row["file_type"], "application/octet-stream"),
            "data": base64.b64encode(data).decode(),
        }

    # --- the holding queue (R-17.6, R-17.7, R-74.1) -------------------------------------------------------------

    def _require_admin(self, p: Principal) -> None:
        m = p.membership
        if m is None or m.role != "admin" or m.workspace_id is None:
            raise NotFound("Not found")

    def held_documents(self, p: Principal) -> list[dict[str, Any]]:
        self._require_admin(p)
        with self._db.as_service("ingestion", _claims(p)) as conn:
            rows = conn.execute(
                "select id, size_bytes, created_at, matter_id, matter_label, on_hold from app_held_documents()"
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "size_bytes": int(r["size_bytes"]),
                "created_at": r["created_at"].isoformat(),
                "matter_id": str(r["matter_id"]) if r["matter_id"] else None,
                "matter_label": r["matter_label"],
                "legal_hold": bool(r["on_hold"]),
            }
            for r in rows
        ]

    def reassign_held(self, p: Principal, doc_id: str, user_id: str) -> dict[str, Any]:
        self._require_admin(p)
        m = p.membership
        assert m is not None
        with self._db.as_service("ingestion", _claims(p)) as conn:
            known = conn.execute(
                "select 1 from app_held_documents() where id = %s", [doc_id]
            ).fetchone()
            if known is None:
                raise NotFound("Not found")
            ok = conn.execute(
                "select app_held_reassign(%s, %s) as ok", [doc_id, user_id]
            ).fetchone()
            if not ok or not ok["ok"]:
                raise BadRequest(
                    "Choose an active member of this workspace who can read the document's matter."
                )
            lmqa_audit.append(
                conn,
                org_id=m.org_id,
                workspace_id=m.workspace_id,
                actor_id=p.user_id,
                action="document.reassigned",
                target_type="document",
                target_id=doc_id,
                payload={"to_user": user_id},
            )
        return {"id": doc_id, "status": "reassigned", "owner_id": user_id}

    def delete_held(self, p: Principal, doc_id: str) -> None:
        self._require_admin(p)
        m = p.membership
        assert m is not None
        with self._db.as_service("ingestion", _claims(p)) as conn:
            if (
                conn.execute(
                    "select 1 from app_held_documents() where id = %s", [doc_id]
                ).fetchone()
                is None
            ):
                raise NotFound("Not found")
            try:
                ok = conn.execute("select app_held_shred(%s) as object_key", [doc_id]).fetchone()
            except psycopg.errors.RaiseException as exc:  # P0001: a legal hold applies
                raise Conflict(
                    "A legal hold applies to this document, so it cannot be deleted."
                ) from exc
            if not ok or not ok["object_key"]:
                raise NotFound("Not found")
            object_key = str(ok["object_key"])
            lmqa_audit.append(
                conn,
                org_id=m.org_id,
                workspace_id=m.workspace_id,
                actor_id=p.user_id,
                action="document.erased",
                target_type="document",
                target_id=doc_id,
                payload={"reason": "held_document_deleted"},
            )
        # Committed: the key is shredded, so the original is already unreadable. The object goes next, then
        # `deleting -> deleted` (app_retention_finish checks the tombstone and the destroyed key). A failure here
        # leaves the document `deleting` with its tombstone, which the reconciler and retention sweep finish.
        self._store.delete(object_key)
        with self._db.as_service("ingestion", _claims(p)) as conn:
            conn.execute("select app_retention_finish(%s)", [doc_id])


def create_document_controls(
    settings: Settings, db: Database, keys: FieldCipher, ingestor: Ingestor
) -> DocumentControls:
    """The controls with their own handle on the originals store (the same store `create_ingestion` selects)."""
    from ingestion.objects import originals_store

    return DocumentControls(settings, db, keys, ingestor, originals_store(settings, db, keys.ring))
