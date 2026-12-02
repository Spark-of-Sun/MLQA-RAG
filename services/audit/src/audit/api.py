"""Audit deployable (blueprint 4.2 port 8007, R-83.2, KD-1): data plane, own role `svc_audit_reader`.

    uvicorn audit.asgi:app --host 0.0.0.0 --port 8007

Besides the shared `/v1/health`, `/v1/ready` and `/internal/v1/context` (`lmqa_auth.service_app`), it serves:

  GET /internal/v1/chain/verify   chain verification for the caller's organization (`lmqa_audit.verify_chain`)
  GET /internal/v1/audit/events   the caller's role-scoped audit view (`AuditService.events`)
  GET /internal/v1/audit/verify   chain verification with the caller's in-scope count (`AuditService.verify`)

Task 19.5 (read scopes, blueprint 13.5; anchors, 13.3 and 15.9):

  GET  /internal/v1/audit/events/counts               Super Admin only: workspace activity as aggregate counts
  GET  /internal/v1/audit/payloads/{event_id}         decrypting read of one sealed payload in the caller's scope
  GET  /internal/v1/audit/anchors                     recent hourly anchors (period, root, leaf count)
  GET  /internal/v1/audit/anchors/{id}/proof          inclusion proofs of the caller's in-scope chain heads
  POST /internal/v1/audit/anchors/{id}/verify         check a supplied inclusion proof against the anchor's root

Task 23.6 (`audit.exports_api`): POST /internal/v1/exports and GET /internal/v1/exports/{id}, the caller's own
audit history and answers as a background job whose result is a presigned download.

`audit/events` and `audit/verify` back the gateway's `SERVICE_TRANSPORT=http` client (task 7.6,
`gateway.clients.audit`). Every internal
route needs the gateway's service credential and a context token for audience `audit`. The caller's principal comes
only from the verified token and the database (`lmqa_auth.rpc.require_current`, R-1.10).
"""

# No `from __future__ import annotations`: route signatures use local `Depends(...)` aliases that FastAPI must
# resolve (Python 3.14 defers annotations natively).

import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, HTTPException, Path, Query
from pydantic import BaseModel, Field

import lmqa_audit
from audit.anchor import (
    AnchorConfigError,
    AnchorReader,
    AnchorStoreConfig,
    anchor_client,
    anchor_config_from_env,
    verify_inclusion,
)
from audit.exports import ExportService
from audit.exports_api import register_export_routes
from audit.service import AuditService
from lmqa_auth.context import ContextClaims
from lmqa_auth.rpc import principal_from_context, require_current
from lmqa_auth.service_app import create_service_app
from lmqa_db import Database, StalePrincipalError, connect_router, scoped_context
from lmqa_keys import field_cipher_from_settings
from lmqa_models.errors import NotFound, Unavailable
from lmqa_models.infra import InfraConfigError
from lmqa_models.principal import Principal
from lmqa_models.settings import load_settings

SERVICE = "audit"
log = logging.getLogger("audit.api")


class ProofStep(BaseModel):
    side: Literal["left", "right"]
    hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class InclusionCheck(BaseModel):
    leaf: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    proof: Annotated[list[ProofStep], Field(max_length=64)]


def _anchor_config() -> AnchorStoreConfig | None:
    """The anchor store, or None (anchor proofs answer 503) when it is off or misconfigured; never a start failure."""
    try:
        return anchor_config_from_env()
    except (AnchorConfigError, InfraConfigError) as exc:
        log.warning("audit anchor store unavailable: %s", exc)
        return None


def create_app() -> FastAPI:  # noqa: C901, PLR0915 - one route table; splitting it is a DEV-33 follow-up
    settings = load_settings()
    router = connect_router(SERVICE, settings)
    # `AuditService` reads through the facade's `audit` role pool (`Database.as_service("audit", ...)`) and opens
    # actor contact fields with the field cipher, as the gateway's in-process `Services` builds it.
    # The lmqa_app pool (principal version check) and this service's own role only; no identity or ingestion pool.
    db = Database(settings, services=(SERVICE,))
    audit = AuditService(db, field_cipher_from_settings())

    def start() -> None:
        router.open()
        db.open()

    def stop() -> None:
        db.close()
        router.close()

    def ready() -> None:
        router.ping()
        db.ping()

    app, context = create_service_app(
        SERVICE,
        ready=ready,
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
    register_export_routes(
        app, ExportService(db, field_cipher_from_settings(), audit), P
    )  # task 23.6

    @app.get("/internal/v1/chain/verify")
    def verify(claims: Annotated[ContextClaims, Depends(context)]) -> dict[str, Any]:
        """Recompute the organization's chains; event IDs outside a member's own view are withheld."""
        with scoped_context(router, claims) as conn:
            status = lmqa_audit.verify_chain(conn, claims.org_id)
        return {
            "ok": status.ok,
            "checked": status.checked,
            "first_bad_id": status.first_bad_id if claims.role != "tenant" else None,
        }

    @app.get("/internal/v1/audit/events")
    def audit_events(  # noqa: PLR0913, PLR0917 - the gateway route's filters (`gateway.app.audit_events`)
        p: P,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        before: Annotated[int | None, Query(ge=1)] = None,
        category: Annotated[str | None, Query(max_length=40)] = None,
        action: Annotated[str | None, Query(max_length=80)] = None,
        actor: Annotated[str | None, Query(max_length=40)] = None,
        since: Annotated[datetime | None, Query()] = None,
        until: Annotated[datetime | None, Query()] = None,
        q: Annotated[str | None, Query(max_length=100)] = None,
    ) -> list[dict[str, Any]]:
        return audit.events(
            p,
            limit,
            before,
            category=category,
            action=action,
            actor=actor,
            since=since,
            until=until,
            q=q,
        )

    @app.get("/internal/v1/audit/verify")
    def audit_verify(p: P) -> dict[str, Any]:
        return audit.verify(p)

    # --- task 19.5: read scopes for payloads and aggregates; anchors with inclusion proofs (§15.9) -------------

    @app.get("/internal/v1/audit/events/counts")
    def audit_event_counts(
        p: P, since: Annotated[datetime | None, Query()] = None
    ) -> list[dict[str, Any]]:
        """Super Admin: workspace activity as aggregate counts only (R-62.2)."""
        return audit.activity_counts(p, since)

    @app.get("/internal/v1/audit/payloads/{event_id}")
    def audit_payload(p: P, event_id: Annotated[int, Path(ge=1)]) -> dict[str, Any]:
        """Decrypting read of one sealed payload within the caller's read scope (R-62.2 to R-62.4)."""
        return audit.payload(p, event_id)

    anchor_cfg = _anchor_config()
    anchor_s3: list[Any] = []

    def anchors(p: Principal) -> AnchorReader:
        if anchor_cfg is None:
            raise Unavailable("Audit anchoring is not configured.")
        if not anchor_s3:
            anchor_s3.append(anchor_client(anchor_cfg))
        return AnchorReader(lambda: db.as_service(SERVICE, p), anchor_s3[0], anchor_cfg.bucket)

    @app.get("/internal/v1/audit/anchors")
    def audit_anchors(
        p: P, limit: Annotated[int, Query(ge=1, le=500)] = 24
    ) -> list[dict[str, Any]]:
        """Recent hourly anchors: period, Merkle root and leaf count (hashes only)."""
        return AnchorReader(lambda: db.as_service(SERVICE, p), None, "").list(limit)

    @app.get("/internal/v1/audit/anchors/{anchor_id}/proof")
    def audit_anchor_proof(
        p: P,
        anchor_id: Annotated[int, Path(ge=1)],
        chain_id: Annotated[uuid.UUID | None, Query()] = None,
    ) -> dict[str, Any]:
        """Inclusion proofs of the caller's in-scope chain heads in one anchor, each checked against its root, and
        whether every anchored event is unchanged (`ok`)."""
        try:
            out = anchors(p).proofs(p, anchor_id, str(chain_id) if chain_id else None)
        except ClientError as exc:
            raise Unavailable("The anchor object could not be read.") from exc
        if out is None:
            raise NotFound("Anchor not found.")
        return out

    @app.post("/internal/v1/audit/anchors/{anchor_id}/verify")
    def audit_anchor_verify(
        p: P, anchor_id: Annotated[int, Path(ge=1)], body: InclusionCheck
    ) -> dict[str, Any]:
        """Stateless check of an inclusion proof against the anchor's recorded root (no object store needed)."""
        with db.as_service(SERVICE, p) as conn:
            row = conn.execute(
                "select merkle_root from audit_anchors where id = %s", [anchor_id]
            ).fetchone()
        if row is None:
            raise NotFound("Anchor not found.")
        proof = [s.model_dump() for s in body.proof]
        return {
            "anchor_id": anchor_id,
            "root": row["merkle_root"],
            "valid": verify_inclusion(body.leaf, proof, row["merkle_root"]),
        }

    return app
