"""Production routes (blueprint 5.5 to 5.8, 6.7, 8.5, 8.6, 9, 11.6, 15). The services behind them are
`gateway_inprocess.production.ProductionServices` in process, or `gateway.transport.HttpProduction` over HTTP.

Every route here is listed in contracts/authz-matrix.yaml with the feature flag that gates it; while a feature is
disabled (contracts/features.toml) its routes answer 404, exactly like a route that does not exist (18). Routes with
`step_up: true` require the role's step-up strength within the matrix `step_up.max_age`; otherwise the guard
answers with the RFC 9470 challenge.
"""

# No `from __future__ import annotations`: route signatures use the local alias `P`, which FastAPI must resolve.

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from gateway.quotas import QuotaExceeded
from gateway.routes.account import register_account_routes
from gateway.routes.co_owner import register_co_owner_routes
from gateway.routes.documents import register_documents_routes
from gateway.routes.lists import register_lists_routes
from gateway.routes.org import register_org_routes
from gateway.routes.remaining import register_remaining_routes
from lmqa_auth import PHISHING_RESISTANT
from lmqa_auth.strength import at_least, normalize
from lmqa_models.errors import NotFound
from lmqa_models.principal import Actor, Principal

log = logging.getLogger("gateway.production")


class StepUpRequired(Exception):
    def __init__(self, max_age: int, required: str = "passkey") -> None:
        super().__init__("step_up_required")
        self.max_age = max_age
        self.required = required


class StreamBody(BaseModel):
    question: str = Field(max_length=4000)


class GovernanceBody(BaseModel):
    kind: str = Field(max_length=40)
    target_id: uuid.UUID
    reason_code: str = Field(max_length=60)
    workspace_id: uuid.UUID | None = None


class MatterBody(BaseModel):
    label: str = Field(max_length=200)
    kind: str = Field(pattern="^(matter|patient)$")


class GrantBody(BaseModel):
    """`PUT /v1/workspace/tenants/{user_id}/grants`: `max_tier` null removes the grant."""

    matter_id: uuid.UUID
    max_tier: int | None = Field(ge=1, le=4)
    expires_at: datetime | None = None


class WallBody(BaseModel):
    matter_id: uuid.UUID
    user_id: uuid.UUID
    reason_code: str = Field(max_length=60)


class EmergencyBody(BaseModel):
    matter_id: uuid.UUID
    reason_code: str = Field(max_length=60)
    note: str = Field(default="", max_length=2000)


class BreakGlassBody(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)


class ReviewBody(BaseModel):
    outcome: str = Field(min_length=3, max_length=2000)


def _actor(p: Principal, request: Request, step_up_strength: str = "") -> Actor:
    """`step_up_at` is the token's `auth_time` when the login was phishing-resistant, or, with the testing-only
    `POLICY_STEP_UP_STRENGTH` set (validated at startup), when it meets that strength. Freshness is checked by the
    caller against `Policy.step_up_max_age`."""
    claims = getattr(request.state, "claims", None)
    roles = {p.role} if p.role else set()
    if p.membership and p.membership.role == "super_admin":
        roles.add("super_admin")
    strong = claims is not None and (
        claims.auth_strength in PHISHING_RESISTANT
        or (bool(step_up_strength) and at_least(normalize(claims.auth_strength), step_up_strength))
    )
    step_up_at = (
        datetime.fromtimestamp(claims.auth_time, UTC)
        if claims is not None and claims.auth_time and strong
        else None
    )
    return Actor(
        id=p.user_id,
        kind="user",
        roles=frozenset(roles),
        authenticator_id=getattr(claims, "authenticator", None),
        step_up_at=step_up_at,
    )


def register_production_routes(app: FastAPI, svc: Any, P: Any) -> None:  # noqa: C901, PLR0915 - one linear flow; splitting it is a DEV-33 follow-up
    # `gateway_inprocess.production.ProductionServices` in process, or `gateway.transport.HttpProduction` with
    # SERVICE_TRANSPORT=http (same surface).
    prod: Any = svc.production

    @app.post("/v1/query/stream")
    def query_stream(
        p: P,
        body: StreamBody,
        request: Request,
        last_event_id: str | None = Header(default=None),
        query_id: str | None = Header(default=None, alias="x-query-id"),
    ) -> StreamingResponse:
        m = p.membership
        assert m is not None and m.workspace_id is not None
        decision = prod.quotas.admit_query(
            org_id=m.org_id, workspace_id=m.workspace_id, user_id=p.user_id
        )
        if not decision.allowed:
            raise QuotaExceeded(decision.scope or "tenant")
        prod.context_for(p, "retrieval", str(uuid.uuid4()))
        resume = int(last_event_id) if last_event_id and last_event_id.isdigit() else None
        if resume is not None and query_id:
            # Replays the Valkey resume buffer only (R-48.10): no generation, so no generation lease. A query that
            # is not the asker's, a malformed id and an expired buffer all answer the same 404.
            try:
                query_id = str(uuid.UUID(query_id))
            except ValueError:
                raise NotFound("Not found") from None
            events = prod.stream.resume(p, query_id, resume)
        else:
            # Question, vector scope (403) and delivery policy are checked before the response starts and before
            # a generation lease is taken, so a refusal is an HTTP status, not an SSE error (R-35.3, R-48.1).
            admitted = prod.stream.admit(p, body.question)
            request_id = getattr(request.state, "request_id", None)  # gateway.request_id middleware
            # Built before the lease: in-process this is a lazy generator; over HTTP (SERVICE_TRANSPORT=http) it opens
            # the answer host's stream now, so a refusal is still an HTTP status. Closed when no lease is free.
            upstream = prod.stream.run(p, admitted, request_id)
            try:
                events = prod.quotas.hold_generation(m.workspace_id, lambda: upstream)
            except BaseException:
                close = getattr(upstream, "close", None)
                if close is not None:
                    close()
                raise
        return StreamingResponse(
            events,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    # --- governance requests (§15.5, 6.7) ---------------------------------------------------------------------
    @app.get("/v1/governance-requests")
    def governance_list(p: P) -> list[dict[str, Any]]:
        assert p.membership is not None
        return prod.governance.list_for_org(
            p.membership.org_id, opaque=p.membership.role != "admin"
        )

    @app.get("/v1/governance-requests/{request_id}")
    def governance_get(p: P, request_id: uuid.UUID) -> dict[str, Any]:
        assert p.membership is not None
        return prod.governance.get(
            p.membership.org_id, str(request_id), opaque=p.membership.role != "admin"
        )

    @app.post("/v1/governance-requests")
    def governance_create(p: P, body: GovernanceBody, request: Request) -> dict[str, Any]:
        assert p.membership is not None
        return prod.governance.create(
            _actor(p, request, prod.policy.step_up_strength),
            org_id=p.membership.org_id,
            kind=body.kind,
            target_id=str(body.target_id),
            reason_code=body.reason_code,
            workspace_id=str(body.workspace_id) if body.workspace_id else p.membership.workspace_id,
        )

    @app.post("/v1/governance-requests/{request_id}/{action}")
    def governance_decide(
        p: P, request_id: uuid.UUID, action: str, request: Request
    ) -> dict[str, Any]:
        actor = _actor(p, request, prod.policy.step_up_strength)
        fn = {
            "approve": prod.governance.approve,
            "reject": prod.governance.reject,
            "cancel": prod.governance.cancel,
            "veto": prod.governance.veto,
        }.get(action)
        if fn is None:
            raise HTTPException(404, "Not found")
        return fn(actor, str(request_id))

    # --- matters, grants, walls (5.4 to 5.6) -----------------------------------------------------------------
    @app.get("/v1/workspace/matters")
    def matters_list(p: P) -> list[dict[str, Any]]:
        return prod.scope.list_matters(p)

    @app.post("/v1/workspace/matters")
    def matters_create(p: P, body: MatterBody) -> dict[str, Any]:
        return prod.scope.create_matter(p, body.label, body.kind)

    @app.put("/v1/workspace/tenants/{user_id}/grants")
    def grants_set(p: P, user_id: uuid.UUID, body: GrantBody) -> dict[str, Any]:
        # §15.6: one tenant's grant on one matter is set (max_tier 1 to 4) or removed (max_tier null).
        if body.max_tier is None:
            prod.scope.revoke_grant(p, str(body.matter_id), str(user_id))
            return {"status": "revoked"}
        return prod.scope.grant(
            p, str(body.matter_id), str(user_id), body.max_tier, body.expires_at
        )

    @app.post("/v1/workspace/walls")
    def walls_create(p: P, body: WallBody) -> dict[str, Any]:
        return prod.scope.create_wall(p, str(body.matter_id), str(body.user_id), body.reason_code)

    # --- emergency access (§15.7, 5.7), break-glass and the review queue (§15.6, 5.8) ------------------------
    @app.post("/v1/access/emergency")
    def emergency_start(p: P, body: EmergencyBody) -> dict[str, Any]:
        return prod.scope.request_emergency(p, str(body.matter_id), body.reason_code, body.note)

    @app.post("/v1/access/emergency/{exception_id}/end")
    def emergency_end(p: P, exception_id: uuid.UUID) -> dict[str, str]:
        prod.scope.end_exception(p, str(exception_id))
        return {"status": "ended"}

    @app.post("/v1/workspace/break-glass")
    def break_glass_start(p: P, body: BreakGlassBody, request: Request) -> dict[str, Any]:
        actor = _actor(p, request, prod.policy.step_up_strength)
        return prod.scope.start_break_glass(p, body.reason, actor.step_up_at)

    @app.post("/v1/workspace/break-glass/{session_id}/end")
    def break_glass_end(p: P, session_id: uuid.UUID) -> dict[str, str]:
        prod.scope.end_break_glass(p, str(session_id))
        return {"status": "ended"}

    @app.get("/v1/workspace/review-queue")
    def reviews_list(p: P) -> list[dict[str, Any]]:
        return prod.scope.list_reviews(p)

    @app.post("/v1/workspace/review-queue/{task_id}/close")
    def reviews_close(p: P, task_id: uuid.UUID, body: ReviewBody) -> dict[str, str]:
        prod.scope.close_review(p, str(task_id), body.outcome)
        return {"status": "closed"}

    register_lists_routes(app, svc, P)  # task 23.4
    register_account_routes(app, svc, P)  # task 23.3
    register_co_owner_routes(app, svc, P)  # task 23.2
    register_org_routes(app, svc, P)  # task 23.1
    register_documents_routes(app, svc, P)  # task 23.5
    register_remaining_routes(app, svc, P)  # task 23.6
