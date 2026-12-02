"""In-process services for the remaining §15 routes (task 23.6; `gateway.routes.remaining`).

`attach_remaining(prod)` sets, on `gateway_inprocess.production.ProductionServices`:

* `quotas_policy`: `identity.quotas_api.QuotaAdmin` and `identity.policy_api.WorkspacePolicy` on the identity
  connection (`gateway.clients.identity.QuotasPolicyClient` over HTTP);
* `exports`: `audit.exports.ExportService` (`gateway.clients.audit.ExportsClient` over HTTP);
* `citations` and `grants_preview`: `retrieval.citations.CitationResolver` and `retrieval.grants_preview.
  GrantsPreview` (`gateway.clients.retrieval.RetrievalClient` over HTTP, served by the answer host through
  `register_retrieval_routes`);
* `customer_jit`: `ops.jit.JitAccess` on its own `svc_ops` pool, opened on first use, so the gateway needs no ops
  credential while `operator_plane` is off (`gateway.clients.ops.OpsClient` over HTTP).

The field cipher is wrapped here (`_Opener`) so retrieval keeps importing no key provider (blueprint 18).
"""

# No `from __future__ import annotations`: `register_retrieval_routes` signatures use the alias `P`.

import threading
import uuid
from datetime import datetime
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from audit.exports import ExportService
from identity.policy_api import WorkspacePolicy
from identity.quotas_api import QuotaAdmin
from lmqa_db import Claims, Database
from lmqa_keys import Field as KeyField
from lmqa_models.principal import Principal
from ops.jit import JitAccess
from retrieval.citations import CitationResolver
from retrieval.grants_preview import GrantsPreview


class _Opener:
    """The parts of the field cipher the citation panel and the grants preview use."""

    def __init__(self, keys: Any) -> None:
        self._keys = keys

    def open_chunk_row(self, conn: Any, row: dict[str, Any]) -> dict[str, Any]:
        return self._keys.open_chunk_row(conn, row)

    def open_query_result(self, conn: Any, row: dict[str, Any]) -> dict[str, Any]:
        field = KeyField.workspace("query.result", row["org_id"], row["workspace_id"], row["id"])
        return self._keys.open_json(conn, field, row["result_ct"]) or {}

    def title(self, conn: Any, row: dict[str, Any]) -> str | None:
        field = KeyField.document("document.title", row["org_id"], row["workspace_id"], row["id"])
        return self._keys.open(conn, field, row.get("title_ct"))


class QuotasPolicy:
    def __init__(self, conn: Any) -> None:
        self._quotas = QuotaAdmin(conn)
        self._policy = WorkspacePolicy(conn)

    def org_quotas(self, p: Principal) -> dict[str, Any]:
        return self._quotas.org_quotas(p)

    def set_admin_quotas(
        self,
        p: Principal,
        membership_id: str,
        workspace: dict[str, Any] | None,
        tenant: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return self._quotas.set_admin_quotas(p, membership_id, workspace, tenant)

    def get_policy(self, p: Principal) -> dict[str, Any]:
        return self._policy.get_policy(p)

    def update_policy(self, p: Principal, changes: dict[str, Any]) -> dict[str, Any]:
        return self._policy.update_policy(p, changes)


class Retrieval:
    """`citation` and `grants_preview`, the surface of `gateway.clients.retrieval.RetrievalClient`."""

    def __init__(self, db: Any, keys: Any, conn: Any) -> None:
        opener = _Opener(keys)
        self._citations = CitationResolver(db, opener)
        self._preview = GrantsPreview(db, conn, opener.title)

    def citation(self, p: Principal, request_id: str, alias: str) -> dict[str, Any]:
        return self._citations.resolve(p, request_id, alias)

    def grants_preview(
        self,
        p: Principal,
        user_id: str,
        grants: list[dict[str, Any]],
        *,
        include_existing: bool = True,
    ) -> dict[str, Any]:
        return self._preview.preview(p, user_id, grants, include_existing=include_existing)


class CustomerJit:
    """`list` and `decide`, the surface of `gateway.clients.ops.OpsClient`; the customer is the caller."""

    def __init__(self, settings: Any, policy: Any) -> None:
        self._settings = settings
        self._policy = policy
        self._lock = threading.Lock()
        self._jit: JitAccess | None = None

    def _access(self) -> JitAccess:
        with self._lock:
            if self._jit is None:
                db = Database(self._settings, services=("ops",), app_pool=False)
                db.open()

                def conn() -> Any:
                    return db.as_service("ops", Claims(actor="gateway:customer_jit"))

                self._jit = JitAccess(conn, self._policy)
            return self._jit

    @staticmethod
    def _who(p: Principal) -> tuple[str, str, str | None]:
        m = p.membership
        if m is None or not m.active:
            from lmqa_models.errors import NotFound

            raise NotFound("Not found")
        return m.org_id, m.role, m.workspace_id

    def list(self, p: Principal) -> list[dict[str, Any]]:
        org_id, role, ws = self._who(p)
        return self._access().list_for_customer(org_id=org_id, role=role, workspace_id=ws)

    def decide(self, p: Principal, grant_id: str, action: str) -> dict[str, Any]:
        org_id, role, ws = self._who(p)
        return self._access().decide_as_customer(
            grant_id,
            action,
            customer_user_id=p.user_id,
            customer_role=role,
            customer_org_id=org_id,
            customer_workspace_id=ws,
        )


def attach_remaining(prod: Any) -> None:
    """`prod` is `gateway_inprocess.production.ProductionServices`; its `_conn` runs as the identity service."""
    mvp = prod.mvp
    prod.quotas_policy = QuotasPolicy(prod._conn)
    prod.exports = ExportService(mvp.db, mvp.keys, mvp.audit)
    retrieval = Retrieval(mvp.db, mvp.keys, prod._conn)
    prod.citations = retrieval
    prod.grants_preview = retrieval
    prod.customer_jit = CustomerJit(prod.settings, prod.policy)


# ---------------------------------------------------------------------------------------------------- answer host
class _Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matter_id: uuid.UUID
    max_tier: int | None = Field(default=None, ge=1, le=4)
    expires_at: datetime | None = None


class _PreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grants: list[_Grant] = Field(default_factory=list, max_length=200)
    include_existing: bool = True


def register_retrieval_routes(app: FastAPI, svc: Any, P: Any) -> None:
    """The answer host's internal routes behind `gateway.clients.retrieval.RetrievalClient` (`SERVICE_TRANSPORT=http`);
    `svc` is that host's `gateway_inprocess.app.Services`."""
    retrieval: Any = svc.production.citations

    @app.get("/internal/v1/retrieval/citations/{request_id}/{alias}")
    def citation(p: P, request_id: str, alias: str) -> dict[str, Any]:
        return retrieval.citation(p, request_id, alias)

    @app.post("/internal/v1/retrieval/grants-preview/{user_id}")
    def grants_preview(p: P, user_id: str, body: _PreviewBody) -> dict[str, Any]:
        grants = [g.model_dump() for g in body.grants]
        for g in grants:
            g["matter_id"] = str(g["matter_id"])
        return retrieval.grants_preview(p, user_id, grants, include_existing=body.include_existing)
