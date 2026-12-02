"""The in-process composition: every service object in this process (`SERVICE_TRANSPORT=inprocess`, the default).

The gateway edge (`gateway`) holds the routes, the guard and the HTTP clients and imports no service package
(import-linter, R-84). This module is the composition root that wires identity, ingestion, retrieval, generation,
the citation validator and audit into it for local runs (`make start`, `make dev`: `python -m gateway_inprocess`)
and for the answer host (`gateway_inprocess.answers`). With `SERVICE_TRANSPORT=http` it builds the edge's HTTP
clients instead (`gateway.app.edge_services`).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI

from audit import AuditService
from gateway import app as edge
from gateway.clients.base import load_transport
from gateway.limits import IdempotencyStore, ValkeyLimits
from gateway.quotas import Quotas
from gateway.readiness import Check, dependency_checks, failing
from gateway.token_checks import check_token_against_db
from gateway_inprocess.conversations import Conversations
from gateway_inprocess.production import ProductionServices
from gateway_inprocess.query_flow import QueryFlow
from generation import GenerationService
from identity import IdentityService
from identity.auth0_mgmt import management_from_env
from ingestion import create_ingestion
from lmqa_auth import TokenVerifier
from lmqa_db import Claims, Database
from lmqa_keys import field_cipher_from_settings
from lmqa_models.envfile import merged_env
from lmqa_models.principal import Principal
from lmqa_models.settings import Settings
from retrieval import create_retrieval

log = logging.getLogger("gateway")


class Services:
    """The in-process transport (`SERVICE_TRANSPORT=inprocess`, the default): every service object in this process.
    `gateway_inprocess.answers` builds one too, with `publish_trust_bundle=False`, to host the answer flow on the
    data plane."""

    def __init__(
        self,
        settings: Settings,
        verifier: TokenVerifier | None,
        *,
        publish_trust_bundle: bool = True,
    ) -> None:
        self.settings = settings
        self.db = Database(settings)
        self.verifier = verifier or TokenVerifier(settings)
        # One field cipher (and key cache) for the process; a workspace without a content key gets one from
        # identity, which holds the key-table grants (R-51.2).
        self.keys = field_cipher_from_settings()
        self.identity = IdentityService(
            settings, self.db, self.keys, management_from_env(merged_env())
        )
        self.keys.set_provisioner(self.identity.ensure_keys)
        self.documents, self.ingestor = create_ingestion(settings, self.db, keys=self.keys)
        self.generation = GenerationService(settings)
        self.retrieval = create_retrieval(settings, self.db, self.keys, self.generation.reranker)
        self.queries = QueryFlow(settings, self.db, self.retrieval, self.generation, self.keys)
        self.conversations = Conversations(self.db, self.queries)
        self.audit = AuditService(self.db, self.keys)
        # Rate limits, quotas and idempotency keys in Valkey across replicas, failing closed (R-64, R-70.2).
        self.limits = ValkeyLimits()
        self.idempotency = IdempotencyStore()
        self.quotas = Quotas(
            self.limits,
            lambda: self.db.as_service("identity", Claims(actor="gateway:quotas")),
            tenant_default=settings.queries_per_minute,
        )
        self.production = ProductionServices(
            settings, self, publish_trust_bundle=publish_trust_bundle
        )
        self.policy = self.production.policy
        self._checks: dict[str, Check] | None = None

    transport_name = "inprocess"

    # ------------------------------------------------------------------ the surface create_app uses (HttpServices too)
    def start(self, *, resume_jobs: bool) -> None:
        self.db.open()
        self.production.start()  # revocation consumer (Valkey pub/sub)
        self.retrieval.warm()  # preloads only the local models the settings select
        if resume_jobs and (n := self.ingestor.resume_pending()):
            log.info("resumed %d pending ingestion job(s)", n)
        if not self.generation.configured:
            log.warning(
                "no answer model is configured (%s): questions will fail",
                ", ".join(self.generation.client.missing()),
            )
        if not self.settings.gemini_api_key:
            log.warning(
                "GEMINI_API_KEY is not set: uploads and search (Gemini embeddings) will fail until it is"
            )

    def stop(self) -> None:
        self.ingestor.shutdown()
        self.db.close()

    def health(self) -> dict[str, Any]:
        """Non-secret names; no public route returns them any more (DEV-39)."""
        self.db.ping()
        return {
            "llm_configured": self.generation.configured,
            "model": self.generation.client.model,
            "reranker": self.retrieval.reranker.model if self.retrieval.reranker else None,
        }

    def ready(self) -> list[str]:
        """The failing dependencies (empty when ready): gateway.readiness."""
        if self._checks is None:
            self._checks = dependency_checks(self.db.ping, keys=True)
        return failing(self._checks)

    def resolve_principal(self, token: str, claims: Any) -> Principal:
        email, name = claims.email, claims.name
        if email is None and not self.identity.known_email(claims.sub):
            email, name = self.verifier.userinfo(token)
        return self.identity.resolve(claims.sub, email, name or claims.name)

    def check_token(self, claims: Any, p: Principal) -> None:
        check_token_against_db(self.db, claims, p)


def services_for(settings: Settings, verifier: TokenVerifier | None) -> Any:
    """`SERVICE_TRANSPORT=inprocess` (default): `Services`; `http`: the edge's HTTP clients."""
    if load_transport().http:
        return edge.edge_services(settings, verifier)
    return Services(settings, verifier)


def create_app(
    settings: Settings | None = None,
    *,
    verifier: TokenVerifier | None = None,
    resume_jobs: bool = True,
    check_openapi: bool = True,
) -> FastAPI:
    """The gateway app (`gateway.app.create_app`) with the transport `SERVICE_TRANSPORT` selects."""
    return edge.create_app(
        settings,
        verifier=verifier,
        resume_jobs=resume_jobs,
        check_openapi=check_openapi,
        services=services_for,
    )
