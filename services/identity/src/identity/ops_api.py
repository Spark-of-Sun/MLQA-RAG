"""Identity's internal routes for the operator plane (task 19.4; R-66, R-67, R-68, R-76; blueprint 4.7, 14).

The ops service reaches identity only here, over HTTP, never by importing identity. Every call needs:

  X-Service-Name: ops, X-Service-Credential   compared with `SERVICE_CREDENTIAL_OPS`
  X-Context-Token                             audience `identity`, from a signer certified by the ops trust root for
                                              the identity `ops`, verified against the ops bundle only
                                              (`LMQA_OPS_TRUST_BUNDLE_FILE`, default `<data>/trust/ops-bundle.json`)

The ops trust root is never the gateway's, so an ops token never verifies on a customer route, and a gateway token
never verifies here. The token's role is `operator`, its `sub` the operator account id, and its signed claim
`operator` carries the operator roles ops read from `ops.operator_accounts` plus the passkey proof.

    GET  /internal/v1/ops/orgs                          organization metadata without names (any operator)
    GET  /internal/v1/ops/orgs/{org_id}                 details; the token must name an active control-plane grant
    POST /internal/v1/ops/orgs/{org_id}/hold            security_officer: active -> frozen, freezes its workspaces
    POST /internal/v1/ops/orgs/{org_id}/release         {workspace_ids}; a second operator, not the requester
    POST /internal/v1/ops/governance                    {kind, target_id, reason_code, workspace_id?}
    POST /internal/v1/ops/governance/{request_id}/{action}   approve | reject

None of these routes reads documents, chunks, questions or answers (R-68.1).
"""

# No `from __future__ import annotations`: route signatures use the local alias `Op`.

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

import lmqa_audit
from identity.governance import Actor, GovernanceService
from identity.lifecycle import freeze_workspace_cascade, reactivate_workspace_cascade
from lmqa_auth.context import ContextClaims
from lmqa_auth.internal import context_dependency
from lmqa_auth.service_app import BundleVerifier, ops_trust_bundle_path, service_credentials
from lmqa_models.errors import BadRequest, Conflict, Forbidden, NotFound

OPERATOR_ROLE = "operator"
OPERATOR_CLAIM = "operator"
OPERATOR_ROLES = frozenset(
    {"operator_sre", "operator_support", "security_officer", "key_custodian", "operator_admin"}
)
# Governance rules (identity.governance.RULES) still name `support` and `sre`; both names are given to the actor.
_GOVERNANCE_ALIASES = {"operator_support": "support", "operator_sre": "sre"}
OPS_GOVERNANCE_KINDS = frozenset(
    {
        "owner_recovery",
        "workspace_unseal",
        "workspace_destroy",
        "org_delete",
        "org_key_destroy",
        "platform_destroy",
    }
)
ConnFactory = Callable[[], AbstractContextManager[Any]]


@dataclass(frozen=True)
class OperatorCall:
    id: str
    roles: frozenset[str]
    org_id: str
    authenticator_id: str | None
    step_up_at: datetime | None
    grant_id: str | None
    release_requested_by: str | None

    def actor(self) -> Actor:
        roles = set(self.roles) | {
            _GOVERNANCE_ALIASES[r] for r in self.roles if r in _GOVERNANCE_ALIASES
        }
        return Actor(self.id, "operator", frozenset(roles), self.authenticator_id, self.step_up_at)


class OpsGovernanceBody(BaseModel):
    kind: str = Field(max_length=40)
    target_id: str
    reason_code: str = Field(max_length=60)
    workspace_id: str | None = None


class ReleaseBody(BaseModel):
    workspace_ids: list[str] = Field(default_factory=list, max_length=10_000)


def _refuse() -> HTTPException:
    return HTTPException(401, "invalid context token")


def _time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        raise _refuse() from None


def operator_from(claims: ContextClaims) -> OperatorCall:
    """The operator named by a verified ops token; 401 unless it is an operator token with known roles only."""
    data = claims.extra.get(OPERATOR_CLAIM)
    if claims.role != OPERATOR_ROLE or not claims.sub or not isinstance(data, Mapping):
        raise _refuse()
    roles = data.get("roles")
    if not isinstance(roles, list) or not roles or not set(roles) <= OPERATOR_ROLES:
        raise _refuse()

    def text(key: str) -> str | None:
        v = data.get(key)
        if v is not None and not isinstance(v, str):
            raise _refuse()
        return v or None

    return OperatorCall(
        id=claims.sub,
        roles=frozenset(roles),
        org_id=claims.org_id,
        authenticator_id=text("authenticator_id"),
        step_up_at=_time(data.get("step_up_at")),
        grant_id=text("grant_id"),
        release_requested_by=text("release_requested_by"),
    )


def register_ops_routes(  # noqa: C901, PLR0915 - one route table
    app: FastAPI, *, conn: ConnFactory, governance: GovernanceService, env: Mapping[str, str]
) -> None:
    verifier = BundleVerifier("identity", ops_trust_bundle_path(env), issuer_identity="ops")
    ops_context = context_dependency(verifier, service_credentials(env), frozenset({"ops"}))

    def operator(claims: Annotated[ContextClaims, Depends(ops_context)]) -> OperatorCall:
        return operator_from(claims)

    Op = Annotated[OperatorCall, Depends(operator)]

    def bound(op: OperatorCall, org_id: str) -> None:
        if op.org_id != org_id:
            raise _refuse()

    @app.get("/internal/v1/ops/orgs")
    def ops_orgs(op: Op) -> list[dict[str, Any]]:
        with conn() as c:
            rows = c.execute(
                "select id, status, deployment, region, legal_hold, created_at, state_changed_at"
                " from organizations order by created_at desc limit 1000"
            ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/internal/v1/ops/orgs/{org_id}")
    def ops_org(op: Op, org_id: str) -> dict[str, Any]:
        bound(op, org_id)
        if not op.grant_id:
            raise Forbidden(
                "control-plane metadata needs an active grant approved by the Super Admin"
            )
        with conn() as c:
            org = c.execute(
                "select id, name, kind, status, deployment, region, legal_hold, retention_days, created_at,"
                " state_changed_at from organizations where id = %s",
                [org_id],
            ).fetchone()
            if not org:
                raise NotFound("Not found")
            workspaces = c.execute(
                "select status, count(*) as n from workspaces where org_id = %s group by status",
                [org_id],
            ).fetchall()
            members = c.execute(
                "select role, status, count(*) as n from memberships where org_id = %s group by role, status",
                [org_id],
            ).fetchall()
            lmqa_audit.append(
                c,
                org_id=org_id,
                action="operator.metadata_read",
                target_type="organization",
                target_id=org_id,
                payload={"operator": op.id, "grant": op.grant_id},
            )
        return {
            **dict(org),
            "workspaces": [dict(r) for r in workspaces],
            "memberships": [dict(r) for r in members],
        }

    @app.post("/internal/v1/ops/orgs/{org_id}/hold")
    def ops_hold(op: Op, org_id: str) -> dict[str, Any]:
        bound(op, org_id)
        if "security_officer" not in op.roles:
            raise Forbidden("a security hold is placed by a security_officer")
        with conn() as c:
            row = c.execute(
                "update organizations set status = 'frozen', state_changed_at = now()"
                " where id = %s and status = 'active' returning id",
                [org_id],
            ).fetchone()
            if not row:
                raise Conflict("the organization is not active")
            frozen = [
                str(r["id"])
                for r in c.execute(
                    "select id from workspaces where org_id = %s and status = 'active'", [org_id]
                ).fetchall()
            ]
            suspended = sum(freeze_workspace_cascade(c, ws, "org_frozen") for ws in frozen)
            lmqa_audit.append(
                c,
                org_id=org_id,
                action="operator.security_hold",
                target_type="organization",
                target_id=org_id,
                severity="warning",
                payload={"operator": op.id, "workspaces": len(frozen), "suspended": suspended},
            )
        return {"org_id": org_id, "status": "frozen", "workspace_ids": frozen}

    @app.post("/internal/v1/ops/orgs/{org_id}/release")
    def ops_release(op: Op, org_id: str, body: ReleaseBody) -> dict[str, Any]:
        bound(op, org_id)
        if not op.release_requested_by or op.release_requested_by == op.id:
            raise Forbidden("releasing a hold needs a second operator")
        with conn() as c:
            row = c.execute(
                "update organizations set status = 'active', state_changed_at = now()"
                " where id = %s and status = 'frozen' returning id",
                [org_id],
            ).fetchone()
            if not row:
                raise Conflict("the organization is not frozen")
            own = {
                str(r["id"])
                for r in c.execute(
                    "select id from workspaces where org_id = %s and id = any(%s::uuid[])",
                    [org_id, body.workspace_ids],
                ).fetchall()
            }
            restored = sum(
                reactivate_workspace_cascade(c, ws, frozenset({"org_frozen"})) for ws in sorted(own)
            )
            lmqa_audit.append(
                c,
                org_id=org_id,
                action="operator.security_hold_released",
                target_type="organization",
                target_id=org_id,
                payload={
                    "operator": op.id,
                    "requested_by": op.release_requested_by,
                    "workspaces": len(own),
                    "restored": restored,
                },
            )
        return {"org_id": org_id, "status": "active", "workspace_ids": sorted(own)}

    @app.post("/internal/v1/ops/governance")
    def ops_governance_create(op: Op, body: OpsGovernanceBody) -> dict[str, Any]:
        if body.kind not in OPS_GOVERNANCE_KINDS:
            raise BadRequest("unknown governance request kind")
        if not op.org_id:
            raise _refuse()
        # identity.governance decides whether an operator may start this kind (RULES.initiators).
        return governance.create(
            op.actor(),
            org_id=op.org_id,
            kind=body.kind,
            target_id=body.target_id,
            reason_code=body.reason_code,
            workspace_id=body.workspace_id,
        )

    @app.post("/internal/v1/ops/governance/{request_id}/{action}")
    def ops_governance_decide(op: Op, request_id: str, action: str) -> dict[str, Any]:
        fn = {"approve": governance.approve, "reject": governance.reject}.get(action)
        if fn is None:
            raise NotFound("Not found")
        return fn(op.actor(), request_id)
