"""Ops -> identity over identity's internal HTTP API only (task 19.4, blueprint 4.7, R-68). Ops never imports
identity and holds no grant on identity's tables (organizations, workspaces, memberships, governance).

Each call carries:

  X-Service-Name: ops / X-Service-Credential   `SERVICE_CREDENTIAL_OPS`
  X-Context-Token                              audience `identity`, 60 s, one `jti`, role `operator`, signed by an
                                               ephemeral key certified by the ops trust root for identity `ops`

The ops trust root is separate from the gateway's (R-68.1: an operator never signs a customer context token):

* `KMS_PROVIDER=aws` and `OPS_KMS_TRUST_ROOT_ID`: an ECC_NIST_P256 KMS key used only by ops;
* `OPS_TRUST_ROOT_PEM_FILE` (default `<LMQA_DATA_DIR>/trust/ops-root.pem`, generated on first start outside
  production): a local P-256 key.

Its public key is published to `LMQA_OPS_TRUST_BUNDLE_FILE` (default `<LMQA_DATA_DIR>/trust/ops-bundle.json`), which
only identity's `/internal/v1/ops/*` routes trust. Ops refuses to start when its root is also in the gateway bundle.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization

from lmqa_auth.context import (
    ContextMinter,
    Signer,
    TrustRoot,
    generate_trust_root_pem,
    trust_root_from_env,
)
from lmqa_auth.rpc import (
    CONTEXT_HEADER,
    REQUEST_ID_HEADER,
    SERVICE_CREDENTIAL_HEADER,
    SERVICE_NAME_HEADER,
    service_error_from,
)
from lmqa_auth.service_app import SERVICE_PORTS, ops_trust_bundle_path, trust_bundle_path
from lmqa_models.envfile import ROOT
from lmqa_models.errors import Unavailable
from lmqa_models.settings import ConfigError

log = logging.getLogger("ops.identity_client")
OPERATOR_ROLE = "operator"
DEFAULT_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class OperatorContext:
    """Who the call is for: the operator account, its roles from `ops.operator_accounts` and its passkey proof."""

    id: str
    roles: frozenset[str]
    authenticator_id: str | None = None
    step_up_at: datetime | None = None


def _aws_kms(region: str) -> Any:
    from lmqa_keys.providers import AwsKmsProvider

    return AwsKmsProvider(region=region)


def ops_trust_root(env: Mapping[str, str], *, kms_provider: str, production: bool) -> TrustRoot:
    """The ops trust root, chosen like the gateway's but from the `OPS_*` names only."""
    data = Path(env.get("LMQA_DATA_DIR", str(ROOT / "data")))
    pem_file = env.get("OPS_TRUST_ROOT_PEM_FILE", "").strip() or str(
        data / "trust" / "ops-root.pem"
    )
    kms_id = env.get("OPS_KMS_TRUST_ROOT_ID", "").strip()
    if not kms_id and not Path(pem_file).exists():
        if production:
            raise ConfigError(
                "ops needs OPS_KMS_TRUST_ROOT_ID or OPS_TRUST_ROOT_PEM_FILE in production"
            )
        Path(pem_file).parent.mkdir(parents=True, exist_ok=True)
        generate_trust_root_pem(pem_file)
    scoped = {
        "KMS_TRUST_ROOT_ID": kms_id,
        "LMQA_TRUST_ROOT_PEM_FILE": "" if kms_id else pem_file,
        "AWS_REGION": env.get("AWS_REGION", "us-east-1"),
    }
    try:
        return trust_root_from_env(scoped, kms_provider=kms_provider, kms_factory=_aws_kms)
    except (ValueError, OSError) as exc:
        raise ConfigError(f"ops trust root: {exc}") from None


def publish_ops_bundle(root: TrustRoot, env: Mapping[str, str]) -> Path:
    """Write the ops root's public key (only) to the ops bundle; refuse a root the gateway bundle also holds."""
    gateway_bundle = trust_bundle_path(env)
    if gateway_bundle.exists():
        try:
            if root.key_id in json.loads(gateway_bundle.read_text(encoding="utf-8")):
                raise ConfigError("the ops trust root must not be the gateway trust root")
        except ValueError:
            pass
    pem = root.public_pem()
    serialization.load_pem_public_key(pem)  # refuse to publish anything but a public key
    path = ops_trust_bundle_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({root.key_id: pem.decode()}), encoding="utf-8")
    return path


class IdentityClient:
    """The identity routes ops uses (`identity.ops_api`). Errors come back as the `ServiceError` identity raised;
    a connection failure is `Unavailable` (503, fail closed)."""

    def __init__(self, signer: Signer, env: Mapping[str, str]) -> None:
        self._minter = ContextMinter(signer)
        self._credential = (env.get("SERVICE_CREDENTIAL_OPS") or "").strip()
        base = (
            env.get("OPS_IDENTITY_URL")
            or env.get("IDENTITY_SERVICE_URL")
            or f"http://127.0.0.1:{SERVICE_PORTS['identity']}"
        )
        try:
            timeout = float(env.get("SERVICE_HTTP_TIMEOUT_S") or DEFAULT_TIMEOUT_S)
        except ValueError:
            raise ConfigError("SERVICE_HTTP_TIMEOUT_S must be a number of seconds") from None
        self._http = httpx.Client(base_url=base.strip().rstrip("/"), timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def _headers(
        self, op: OperatorContext, org_id: str, extra: Mapping[str, Any]
    ) -> dict[str, str]:
        if not self._credential:
            raise Unavailable("SERVICE_CREDENTIAL_OPS is not set; ops cannot reach identity.")
        request_id = str(uuid.uuid4())
        claim = {
            "roles": sorted(op.roles),
            "authenticator_id": op.authenticator_id,
            "step_up_at": op.step_up_at.isoformat() if op.step_up_at else None,
            **extra,
        }
        token = self._minter.mint(
            audience="identity",
            sub=op.id,
            org_id=org_id,
            workspace_id=None,
            role=OPERATOR_ROLE,
            auth_strength="passkey",
            scope_hash="",
            scope_version=0,
            pv=0,
            request_id=request_id,
            extra={"operator": claim},
        )
        return {
            SERVICE_NAME_HEADER: "ops",
            SERVICE_CREDENTIAL_HEADER: self._credential,
            CONTEXT_HEADER: token,
            REQUEST_ID_HEADER: request_id,
        }

    def _call(  # noqa: PLR0913 - the request parts
        self,
        method: str,
        path: str,
        op: OperatorContext,
        *,
        org_id: str = "",
        body: Any = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Any:
        headers = self._headers(op, org_id, extra or {})
        try:
            response = self._http.request(method, path, headers=headers, json=body)
        except httpx.HTTPError as exc:
            log.warning("identity unreachable: %s", type(exc).__name__)
            raise Unavailable("The identity service is unavailable.") from exc
        if response.status_code >= 400:
            try:
                payload: Any = response.json()
            except ValueError:
                payload = None
            raise service_error_from(response.status_code, payload, service="identity")
        return response.json() if response.content else None

    def orgs(self, op: OperatorContext) -> list[dict[str, Any]]:
        return self._call("GET", "/internal/v1/ops/orgs", op)

    def org(self, op: OperatorContext, org_id: str, *, grant_id: str) -> dict[str, Any]:
        return self._call(
            "GET",
            f"/internal/v1/ops/orgs/{org_id}",
            op,
            org_id=org_id,
            extra={"grant_id": grant_id},
        )

    def hold(self, op: OperatorContext, org_id: str) -> dict[str, Any]:
        return self._call("POST", f"/internal/v1/ops/orgs/{org_id}/hold", op, org_id=org_id)

    def release(
        self, op: OperatorContext, org_id: str, *, workspace_ids: list[str], requested_by: str
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/internal/v1/ops/orgs/{org_id}/release",
            op,
            org_id=org_id,
            body={"workspace_ids": workspace_ids},
            extra={"release_requested_by": requested_by},
        )

    def governance_create(  # noqa: PLR0913 - the request fields
        self,
        op: OperatorContext,
        *,
        org_id: str,
        kind: str,
        target_id: str,
        reason_code: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/internal/v1/ops/governance",
            op,
            org_id=org_id,
            body={
                "kind": kind,
                "target_id": target_id,
                "reason_code": reason_code,
                "workspace_id": workspace_id,
            },
        )

    def governance_decide(
        self, op: OperatorContext, request_id: str, action: str
    ) -> dict[str, Any]:
        return self._call("POST", f"/internal/v1/ops/governance/{request_id}/{action}", op)
