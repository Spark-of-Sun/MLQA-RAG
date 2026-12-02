"""Citation resolution and the grants preview over HTTP (task 23.6, `SERVICE_TRANSPORT=http`).

`retrieval.citations.CitationResolver` and `retrieval.grants_preview.GrantsPreview` read content tables under the
caller's RLS with the field cipher, so they run where retrieval runs today: on the answer host
(`gateway_inprocess.answers`, audience `answers`), whose internal routes are registered by
`gateway_inprocess.remaining.register_retrieval_routes`. Same method signatures as the in-process objects.
"""

from __future__ import annotations

from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.principal import Principal

BASE = "/internal/v1/retrieval"


class RetrievalClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def citation(self, p: Principal, request_id: str, alias: str) -> dict[str, Any]:
        return self._c.call("GET", f"{BASE}/citations/{request_id}/{alias}", p)

    def grants_preview(
        self,
        p: Principal,
        user_id: str,
        grants: list[dict[str, Any]],
        *,
        include_existing: bool = True,
    ) -> dict[str, Any]:
        return self._c.call(
            "POST",
            f"{BASE}/grants-preview/{user_id}",
            p,
            json_body={"grants": grants, "include_existing": include_existing},
        )
