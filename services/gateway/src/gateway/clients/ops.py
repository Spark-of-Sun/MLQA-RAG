"""The customer side of operator JIT access over HTTP (task 23.6; R-67.2, R-67.3, R-67.6): the ops deployable's
`/internal/v1/customer/access-requests` routes (`ops.app`), which `ops.jit.JitAccess` serves.

The call carries the gateway's service credential and a context token for audience `ops`; ops takes the customer's
organization, workspace, role and user from that token only. In process, `gateway_inprocess.remaining.CustomerJit`
has the same methods. The ops deployable is not in `gateway.clients.base.CALLED` (it is the operator plane, reached
from the customer gateway only for these decisions), so its URL is read here: `OPS_SERVICE_URL`, default
http://127.0.0.1:8006.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from gateway.clients.base import ServiceClient, url_env
from lmqa_auth.service_app import SERVICE_PORTS
from lmqa_models.envfile import merged_env
from lmqa_models.principal import Principal

BASE = "/internal/v1/customer/access-requests"


class OpsClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def list(self, p: Principal) -> list[dict[str, Any]]:
        return self._c.call("GET", BASE, p) or []

    def decide(self, p: Principal, grant_id: str, action: str) -> dict[str, Any]:
        return self._c.call("POST", f"{BASE}/{grant_id}/{action}", p)


def ops_client(svc: Any) -> OpsClient:
    """An `OpsClient` on the edge's HTTP transport (`gateway.transport.HttpServices`)."""
    url = (merged_env().get(url_env("ops")) or f"http://127.0.0.1:{SERVICE_PORTS['ops']}").strip()
    transport = replace(svc.transport, urls={**svc.transport.urls, "ops": url.rstrip("/")})
    return OpsClient(ServiceClient("ops", transport, svc._minting, audience="ops"))
