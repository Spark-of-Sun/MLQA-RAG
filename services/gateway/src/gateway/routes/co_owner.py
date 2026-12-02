"""Co-owner management (task 23.2; §15.4; R-1.9, R-15, R-24.1, R-72.1, R-72.2).

The service is `prod.co_owner`: `identity.co_owner_api.CoOwnerService` in process (`gateway_inprocess.co_owner`),
or `gateway.clients.co_owner.CoOwnerClient` with `SERVICE_TRANSPORT=http` (created here on first use). Every route is
in contracts/authz-matrix.yaml (block "Task 23.2") and gated by `governance_requests`.

`POST /v1/org/co-owner/accept` is open to any authenticated caller (the invitee has no membership yet), so the guard
does not step it up; the route does, at the strength of the role the invitee will hold (`super_admin`), and identity
checks the same proof again before the acceptance counts as the request's approval.
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import time
from typing import Any

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field

from gateway.clients.co_owner import CoOwnerClient
from gateway.trust import step_up_decision
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import ServiceError
from lmqa_models.principal import Principal

CO_OWNER_ROLE = "super_admin"  # R-15.4: the role the accepted invitee holds


class InviteBody(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class AcceptBody(BaseModel):
    code: str = Field(min_length=8, max_length=100)


def co_owner_service(svc: Any) -> Any:
    prod: Any = svc.production
    service = getattr(prod, "co_owner", None)
    if service is None:  # SERVICE_TRANSPORT=http: the identity deployable serves it
        service = CoOwnerClient(svc.client("identity"))
        prod.co_owner = service
    return service


def me_capabilities(svc: Any, p: Principal) -> dict[str, Any]:
    """R-15.5 for `GET /v1/me`: `capabilities.designate_co_owner` for an active Super Admin whose organization has
    had no co-owner for 14 days after activation. Empty for everyone else, and while `governance_requests` is off."""
    m = p.membership
    if (
        m is None
        or m.role != "super_admin"
        or not m.active
        or not feature_enabled("governance_requests")
    ):
        return {}
    try:
        due = bool(co_owner_service(svc).prompt(p))
    except ServiceError:
        due = False  # a prompt is advice; it never fails /v1/me
    return {"designate_co_owner": due}


def with_co_owner_prompt(svc: Any, p: Principal, me: dict[str, Any]) -> dict[str, Any]:
    """`GET /v1/me` with `designate_co_owner` merged into its `capabilities` (task 23.3 owns the other ones)."""
    extra = me_capabilities(svc, p)
    if not extra:
        return me
    current = me.get("capabilities")
    return {**me, "capabilities": {**current, **extra} if isinstance(current, dict) else extra}


def register_co_owner_routes(app: FastAPI, svc: Any, P: Any) -> None:
    # gateway.production imports this module: its step-up error and Actor builder are imported at call time.
    from gateway.production import StepUpRequired
    from gateway.production import _actor as actor_of  # the production routes' Actor builder

    prod: Any = svc.production

    @app.get("/v1/org/co-owner")
    def co_owner_status(p: P) -> dict[str, Any]:
        # State and dates only (not in §15): never the invitee's email or the code.
        return co_owner_service(svc).status(p)

    @app.post("/v1/org/co-owner/invite", status_code=201)
    def co_owner_invite(p: P, body: InviteBody, request: Request) -> dict[str, Any]:
        actor = actor_of(p, request, prod.policy.step_up_strength)
        return co_owner_service(svc).invite(actor, p, body.email)

    @app.post("/v1/org/co-owner/accept")
    def co_owner_accept(p: P, body: AcceptBody, request: Request) -> dict[str, Any]:
        claims = request.state.claims
        challenge = step_up_decision(
            CO_OWNER_ROLE,
            claims.auth_strength,
            claims.auth_time,
            policy=prod.step_up,
            now=time.time(),
            max_age=svc.policy.step_up_max_age,
        )
        if challenge is not None:
            raise StepUpRequired(challenge.max_age, challenge.required)
        actor = actor_of(p, request, prod.policy.step_up_strength)
        return co_owner_service(svc).accept(actor, p, body.code)

    @app.delete("/v1/org/co-owner")
    def co_owner_remove(p: P, request: Request) -> dict[str, Any]:
        actor = actor_of(p, request, prod.policy.step_up_strength)
        return co_owner_service(svc).remove(actor, p)
