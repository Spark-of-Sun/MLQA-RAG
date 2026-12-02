"""Personal exports: the caller's own audit history and answers (task 23.6; §15.7; R-17.9, R-56.2, R-62.4).

`POST /v1/exports` (step-up in the matrix) queues one export for the caller and starts it in the background;
`GET /v1/exports/{id}` (not in §15) reports its state and, once ready, a presigned GET for the result.

Only the caller's own data is ever read, and only in the caller's own database context:

* audit history: `AuditService.events` with the caller's principal. A member gets their own view (their actions,
  their membership, break-glass on their documents, R-62.4); an admin gets only the events they performed
  (`actor = me`), never the workspace view.
* answers: the caller's `queries` rows under `queries_own` (only the asker, in the active workspace), opened with the
  field cipher. Citation chunk IDs and hashes are left out; titles, pages, sections and highlights stay.

The JSON result goes to the object store (`lmqa_objectstore.s3`, SeaweedFS locally) under
`exports/org_<id>/ws_<id>/user_<id>/<export id>.json`, a key built from database UUIDs only. The download is a
5-minute presigned GET, offered until the export expires (24 hours), and only to its owner (`exports_own`, migration
0034). The `exports` row is the job's state; a process that stops mid-job leaves a `running` row, which reads as
`failed` after `STALE_AFTER`.

Audit metadata carries the export ID and an error class name only (R-60.5).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import lmqa_audit
from audit.service import AuditService
from lmqa_db import Database
from lmqa_keys import Field, FieldCipher
from lmqa_models.errors import Conflict, NotFound, Unavailable
from lmqa_models.principal import Principal

log = logging.getLogger("audit.exports")

PREFIX = "exports"
URL_TTL_S = 300
STALE_AFTER = timedelta(minutes=30)
MAX_EVENTS = 20_000
MAX_ANSWERS = 5_000
PAGE = 500
EXPORT_COLUMNS = "id, state, size_bytes, sha256, error_code, created_at, completed_at, expires_at"


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise NotFound("Not found") from None


def _require_member(p: Principal) -> tuple[str, str]:
    m = p.membership
    if m is None or m.role not in {"admin", "tenant"} or not m.active or not m.workspace_id:
        raise NotFound("Not found")
    return m.org_id, m.workspace_id


class ExportStore:
    """The object store client for exports (boto3 through lmqa_objectstore), built on first use."""

    def __init__(self) -> None:
        self._client: Any = None
        self._lock = threading.Lock()

    def _s3(self) -> tuple[Any, str]:
        from lmqa_models.infra import OBJECT_STORE_BUCKET, load_infra_settings
        from lmqa_objectstore.s3 import s3_client

        with self._lock:
            if self._client is None:
                infra = load_infra_settings()
                access, secret = infra.object_store_credentials("ingestion")
                self._client = s3_client(
                    endpoint=infra.object_store_endpoint,
                    access_key=access,
                    secret_key=secret,
                    region=infra.object_store_region,
                )
        return self._client, OBJECT_STORE_BUCKET

    def put(self, key: str, data: bytes) -> None:
        client, bucket = self._s3()
        client.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/json")

    def presign_get(self, key: str, filename: str) -> str:
        client, bucket = self._s3()
        return str(
            client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": bucket,
                    "Key": key,
                    "ResponseContentType": "application/json",
                    "ResponseContentDisposition": f'attachment; filename="{filename}"',
                    "ResponseCacheControl": "no-store",
                },
                ExpiresIn=URL_TTL_S,
            )
        )

    def delete(self, key: str) -> None:
        client, bucket = self._s3()
        client.delete_object(Bucket=bucket, Key=key)


class ExportService:
    def __init__(
        self,
        db: Database,
        keys: FieldCipher,
        audit: AuditService,
        store: ExportStore | None = None,
        *,
        background: bool = True,
    ) -> None:
        self._db = db
        self._keys = keys
        self._audit = audit
        self._store = store or ExportStore()
        self._background = background

    # ------------------------------------------------------------------ routes
    def create(self, p: Principal) -> dict[str, Any]:
        org_id, ws = _require_member(p)
        with self._db.scoped(p.user_id) as scope:
            busy = scope.execute(
                "select 1 from exports where user_id = %s and state in ('queued', 'running')"
                " and created_at > now() - %s",
                [p.user_id, STALE_AFTER],
            ).fetchone()
            if busy:
                raise Conflict("An export is already being prepared. Try again when it is ready.")
            row = scope.execute(
                "insert into exports (org_id, workspace_id, user_id) values (%s, %s, %s)"  # noqa: S608 - constant columns
                f" returning {EXPORT_COLUMNS}",
                [org_id, ws, p.user_id],
            ).fetchone()
            assert row is not None
            lmqa_audit.append(
                scope,
                org_id=org_id,
                workspace_id=ws,
                actor_id=p.user_id,
                action="export.requested",
                target_type="export",
                target_id=str(row["id"]),
            )
        export_id = str(row["id"])
        if self._background:
            threading.Thread(
                target=self.run, args=(p, export_id), name="audit-export", daemon=True
            ).start()
        else:
            self.run(p, export_id)
        return self._view(dict(row))

    def get(self, p: Principal, export_id: str) -> dict[str, Any]:
        _require_member(p)
        eid = _uuid(export_id)
        with self._db.scoped(p.user_id) as scope:
            row = scope.execute(
                f"select {EXPORT_COLUMNS}, object_key from exports where id = %s and user_id = %s",  # noqa: S608 - constant columns
                [eid, p.user_id],
            ).fetchone()
            if row is None:
                raise NotFound("Not found")
            item = dict(row)
            now = datetime.now(UTC)
            if item["state"] == "ready" and item["expires_at"] <= now:
                scope.execute("update exports set state = 'expired' where id = %s", [eid])
                item["state"] = "expired"
                self._forget(item.get("object_key"))
        out = self._view(item)
        if item["state"] == "ready" and item.get("object_key"):
            stamp = item["created_at"].strftime("%Y%m%d-%H%M%S")
            try:
                out["download_url"] = self._store.presign_get(
                    item["object_key"], f"cyte-export-{stamp}.json"
                )
            except Exception as exc:
                log.warning("export presign failed: %s", type(exc).__name__)
                raise Unavailable("The export store is unavailable.") from None
            out["download_expires_in"] = URL_TTL_S
        return out

    # ------------------------------------------------------------------ the job
    def run(self, p: Principal, export_id: str) -> None:
        org_id, ws = _require_member(p)
        key = f"{PREFIX}/org_{org_id}/ws_{ws}/user_{p.user_id}/{export_id}.json"
        try:
            self._mark(p, export_id, "running")
            data = json.dumps(self._document(p), default=str, ensure_ascii=False).encode()
            self._store.put(key, data)
            with self._db.scoped(p.user_id) as scope:
                scope.execute(
                    "update exports set state = 'ready', object_key = %s, size_bytes = %s, sha256 = %s,"
                    " completed_at = now() where id = %s",
                    [key, len(data), hashlib.sha256(data).hexdigest(), export_id],
                )
                self._event(scope, p, export_id, "export.ready", {"bytes": len(data)})
        except (
            Exception
        ) as exc:  # the job's failure is the export's state, never a crash of the process
            log.warning("export failed: %s", type(exc).__name__)
            try:
                with self._db.scoped(p.user_id) as scope:
                    scope.execute(
                        "update exports set state = 'failed', error_code = %s, completed_at = now()"
                        " where id = %s",
                        [type(exc).__name__[:60], export_id],
                    )
                    self._event(scope, p, export_id, "export.failed", {"failure": "job_failed"})
            except Exception as again:
                log.warning("export state update failed: %s", type(again).__name__)

    def _document(self, p: Principal) -> dict[str, Any]:
        m = p.membership
        assert m is not None
        actor = "me" if m.role == "admin" else None
        events: list[dict[str, Any]] = []
        before: int | None = None
        while len(events) < MAX_EVENTS:
            page = self._audit.events(p, limit=PAGE, before=before, actor=actor)
            events += page
            if len(page) < PAGE:
                break
            before = int(page[-1]["id"])
        return {
            "format": "cyte-export/1",
            "generated_at": datetime.now(UTC).isoformat(),
            "user_id": p.user_id,
            "role": m.role,
            "audit_events": events[:MAX_EVENTS],
            "answers": self._answers(p),
        }

    def _answers(self, p: Principal) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        with self._db.scoped(p.user_id) as scope:
            rows = scope.execute(
                "select id, org_id, workspace_id, conversation_id, question_ct, result_ct, created_at"
                " from queries where user_id = %s order by created_at desc limit %s",
                [p.user_id, MAX_ANSWERS],
            ).fetchall()
            for r in rows:

                def field(purpose: str, r: Any = r) -> Field:
                    return Field.workspace(purpose, r["org_id"], r["workspace_id"], r["id"])

                result = self._keys.open_json(scope, field("query.result"), r["result_ct"]) or {}
                cites = [
                    {
                        k: v
                        for k, v in c.items()
                        if k not in {"chunk_id", "chunk_sha256", "document_id"}
                    }
                    for c in result.get("citations") or []
                ]
                out.append(
                    {
                        "id": str(r["id"]),
                        "created_at": r["created_at"].isoformat(),
                        "conversation_id": str(r["conversation_id"])
                        if r["conversation_id"]
                        else None,
                        "question": self._keys.open(
                            scope, field("query.question"), r["question_ct"]
                        ),
                        "outcome": result.get("outcome"),
                        "segments": result.get("segments") or [],
                        "citations": cites,
                    }
                )
        return out

    # ------------------------------------------------------------------ helpers
    def _mark(self, p: Principal, export_id: str, state: str) -> None:
        with self._db.scoped(p.user_id) as scope:
            scope.execute("update exports set state = %s where id = %s", [state, export_id])

    @staticmethod
    def _event(scope: Any, p: Principal, export_id: str, action: str, meta: dict[str, Any]) -> None:
        m = p.membership
        assert m is not None
        lmqa_audit.append(
            scope,
            org_id=m.org_id,
            workspace_id=m.workspace_id,
            actor_id=p.user_id,
            action=action,
            target_type="export",
            target_id=export_id,
            payload=meta,
        )

    def _forget(self, key: str | None) -> None:
        if not key:
            return
        try:
            self._store.delete(key)
        except Exception as exc:
            log.warning("expired export not deleted: %s", type(exc).__name__)

    @staticmethod
    def _view(row: dict[str, Any]) -> dict[str, Any]:
        state = row["state"]
        if state in {"queued", "running"} and datetime.now(UTC) - row["created_at"] > STALE_AFTER:
            state = "failed"
        return {
            "id": str(row["id"]),
            "state": state,
            "size_bytes": row.get("size_bytes"),
            "sha256": row.get("sha256"),
            "error_code": row.get("error_code"),
            "created_at": row["created_at"].isoformat(),
            "completed_at": row["completed_at"].isoformat() if row.get("completed_at") else None,
            "expires_at": row["expires_at"].isoformat(),
        }
