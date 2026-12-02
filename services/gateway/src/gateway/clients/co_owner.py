"""`identity.co_owner_api.CoOwnerService` over HTTP (task 23.2, `SERVICE_TRANSPORT=http`).

Same method signatures as the in-process service. The step-up proof travels as the signed `actor` claim; the
invitee's acceptance is minted as an unscoped token (no membership yet), which identity accepts for this route.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from gateway.clients.base import ServiceClient
from lmqa_models.principal import Actor, Principal

BASE = "/internal/v1/org/co-owner"


def _actor_claim(actor: Actor) -> dict[str, Any]:
    at: datetime | None = actor.step_up_at
    return {
        "actor": {
            "authenticator_id": actor.authenticator_id,
            "step_up_at": at.isoformat() if at else None,
        }
    }


class CoOwnerClient:
    def __init__(self, client: ServiceClient) -> None:
        self._c = client

    def status(self, p: Principal) -> dict[str, Any]:
        return self._c.call("GET", BASE, p)

    def prompt(self, p: Principal) -> bool:
        body = self._c.call("GET", f"{BASE}/prompt", p)
        return bool(body and body.get("designate_co_owner"))

    def invite(self, actor: Actor, p: Principal, email: str) -> dict[str, Any]:
        return self._c.call(
            "POST", f"{BASE}/invite", p, json_body={"email": email}, extra=_actor_claim(actor)
        )

    def accept(self, actor: Actor, p: Principal, code: str) -> dict[str, Any]:
        return self._c.call(
            "POST", f"{BASE}/accept", p, json_body={"code": code}, extra=_actor_claim(actor)
        )

    def remove(self, actor: Actor, p: Principal) -> dict[str, Any]:
        return self._c.call("DELETE", BASE, p, extra=_actor_claim(actor))
