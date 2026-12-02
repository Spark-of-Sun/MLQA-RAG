"""`SERVICE_TRANSPORT=http` (task 7.6, R-1.10, R-28; closes DEV-12): the gateway as an edge process.

`HttpServices` has the attribute surface of the in-process `gateway_inprocess.app.Services`, but every service object
is an HTTP client (`gateway.clients`) that mints a Context_Token per call from the caller's `principal_v` row and sends
the request's `X-Request-Id`. The only database pool is `svc_gateway` (`principal_v` and `audit_append`); rate limits,
quotas and idempotency keys stay in Valkey. Calls go to:

  identity :8005    login, profile, onboarding, admins and members, codes, quotas, alerts, governance, scope admin
  ingestion :8001   documents and uploads (the ingestion worker resumes its jobs there)
  audit :8007       audit events and chain verification
  answers :8008     the answer flow (`gateway_inprocess.answers`: queries, conversations, the sentence stream),
                    which calls retrieval, generation and the citation validator in its own process

The trust root must be shared (`LMQA_TRUST_ROOT_PEM_FILE`, or `KMS_TRUST_ROOT_ID` with `KMS_PROVIDER=aws`): a
per-process root could not be verified by the other deployables, so HTTP mode refuses to start without one.
"""

from __future__ import annotations

import logging
from typing import Any

from cryptography.hazmat.primitives import serialization

from gateway.clients.account import AccountClient
from gateway.clients.answers import AnswersInfo, ConversationsClient, QueriesClient, StreamClient
from gateway.clients.audit import AuditClient
from gateway.clients.base import (
    Minting,
    PrincipalSource,
    ServiceClient,
    TransportSettings,
)
from gateway.clients.documents import DocumentsClient
from gateway.clients.identity import GovernanceClient, IdentityClient, ListsClient, ScopeClient
from gateway.limits import IdempotencyStore, ValkeyLimits
from gateway.quotas import Quotas
from gateway.readiness import Check, dependency_checks, failing
from gateway.token_checks import check_token
from gateway.trust import effective_step_up_policy
from lmqa_auth import TokenVerifier
from lmqa_auth.context import Signer, trust_root_from_env
from lmqa_db import connect
from lmqa_models.contracts import step_up_policy
from lmqa_models.envfile import merged_env
from lmqa_models.infra import load_infra_settings
from lmqa_models.policy import load_policy
from lmqa_models.principal import Principal
from lmqa_models.settings import ConfigError, Settings

log = logging.getLogger("gateway.transport")


def _aws_kms(region: str) -> Any:
    from lmqa_keys.providers import AwsKmsProvider

    return AwsKmsProvider(region=region)


class HttpProduction:
    """What the production routes need from `ProductionServices`, with governance, scope admin and the sentence
    stream over HTTP. Revocation cuts open streams where they run (the answer host's consumer)."""

    def __init__(self, settings: Settings, svc: HttpServices, signer: Signer) -> None:
        self.settings = settings
        self.policy = load_policy()
        self.step_up = effective_step_up_policy(
            step_up_policy(), self.policy.step_up_strength, app_env=settings.app_env
        )
        self.gateway_signer = signer
        self.limits = svc.limits
        self.quotas = svc.quotas
        self.idempotency = svc.idempotency
        self.governance = GovernanceClient(svc.client("identity"))
        self.scope = ScopeClient(svc.client("identity"))
        self.lists = ListsClient(svc.client("identity"))  # task 23.4
        self.account = AccountClient(svc.client("identity"))  # task 23.3
        self.stream = StreamClient(svc.client("answers"))

    def start(self) -> None:
        """Nothing runs here: the answer host's `RevocationConsumer` (Valkey, PostgreSQL LISTEN and the 10 s
        status poll) cuts the streams it serves, and the proxied stream here ends with them (task 7.13)."""

    def context_for(self, p: Principal, audience: str, request_id: str) -> None:
        """In-process this mints and verifies a token as a self-check; over HTTP every client call mints one."""
        del p, audience, request_id


class _NoIngestor:
    """The ingestion deployable owns its worker; the edge has nothing to resume or shut down."""

    def resume_pending(self) -> int:
        return 0

    def shutdown(self) -> None:
        return None


class HttpServices:
    transport_name = "http"

    def __init__(
        self, settings: Settings, verifier: TokenVerifier | None, transport: TransportSettings
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.verifier = verifier or TokenVerifier(settings)
        # The gateway's only database role (16.2): principal_v and audit_append.
        self.db = connect("gateway", settings, via_pooler=True)
        self.principals = PrincipalSource(self.db)
        try:
            root = trust_root_from_env(
                merged_env(),
                kms_provider=load_infra_settings().kms_provider,
                kms_factory=_aws_kms,
                allow_ephemeral=False,
            )
        except ValueError as exc:
            raise ConfigError(f"SERVICE_TRANSPORT=http needs a shared trust root: {exc}") from None
        self.trust_root = root
        signer = Signer(root, "gateway")
        self._minting = Minting(signer, self.principals)
        self._clients: dict[str, ServiceClient] = {}
        self.identity = IdentityClient(self.client("identity"))
        self.documents = DocumentsClient(self.client("ingestion"))
        self.audit = AuditClient(self.client("audit"))
        self.queries = QueriesClient(self.client("answers"))
        self.conversations = ConversationsClient(self.client("answers"))
        self.answers = AnswersInfo(self.client("answers"))
        self.ingestor = _NoIngestor()
        self.limits = ValkeyLimits()
        self.idempotency = IdempotencyStore()
        self.quotas = Quotas(
            self.limits,
            lambda: None,  # unused: `lookup` reads the configured limits through identity
            tenant_default=settings.queries_per_minute,
            lookup=self.identity.quota,
        )
        self.production = HttpProduction(settings, self, signer)
        self.policy = self.production.policy
        self._checks: dict[str, Check] | None = None

    def client(self, service: str) -> ServiceClient:
        if service not in self._clients:
            self._clients[service] = ServiceClient(service, self.transport, self._minting)
        return self._clients[service]

    # ------------------------------------------------------------------ lifecycle and health
    def start(self, *, resume_jobs: bool) -> None:
        del resume_jobs  # the ingestion deployable resumes its own jobs
        self.db.open()  # boot self-test as svc_gateway (G1.3)
        self._publish_trust_bundle()
        info = self.answers.info()
        if not info.get("llm_configured"):
            log.warning(
                "the answer host reports no configured answer model (or is not reachable yet)"
            )

    def stop(self) -> None:
        for c in self._clients.values():
            c.close()
        self.db.close()

    def _publish_trust_bundle(self) -> None:
        """Public key only, as `ProductionServices._publish_trust_bundle` does (9.1)."""
        import json

        pem = self.trust_root.public_pem()
        serialization.load_pem_public_key(pem)  # refuse to publish anything but a public key
        path = self.settings.data_dir / "trust" / "bundle.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({self.trust_root.key_id: pem.decode()}), encoding="utf-8")

    def ready(self) -> list[str]:
        """The edge's own pool and Valkey, plus each deployable's `/v1/ready` (the answer host checks the key
        provider and, flag on, Qdrant). The failing names go to the log only (gateway.readiness)."""
        if self._checks is None:
            checks = dependency_checks(self.db.ping, keys=False)
            for name in ("identity", "ingestion", "audit", "answers"):
                checks[name] = self._service_ready(name)
            self._checks = checks
        return failing(self._checks)

    def _service_ready(self, name: str) -> Check:
        def check() -> None:
            if self.client(name).public("/v1/ready") is None:
                raise ConnectionError(f"{name} is not ready")

        return check

    def health(self) -> dict[str, Any]:
        self.db.ping()
        info = self.answers.info()
        return {
            "llm_configured": bool(info.get("llm_configured")),
            "model": info.get("model"),
            "reranker": info.get("reranker"),
        }

    # ------------------------------------------------------------------ guard
    def resolve_principal(self, token: str, claims: Any) -> Principal:
        email, name = claims.email, claims.name
        if email is None and not self.identity.known_email(claims.sub):
            email, name = self.verifier.userinfo(token)
        return self.identity.resolve(claims.sub, email, name or claims.name)

    def check_token(self, claims: Any, p: Principal) -> None:
        """The token's `org_id` against `principal_v.auth0_org_id`; a role-claim mismatch alert through identity."""

        def auth0_org(_org_id: str) -> str | None:
            row = self.principals.by_user(p.user_id)
            return str(row["auth0_org_id"]) if row and row["auth0_org_id"] else None

        check_token(claims, p, auth0_org=auth0_org, alert=self.identity.alert_role_mismatch)
