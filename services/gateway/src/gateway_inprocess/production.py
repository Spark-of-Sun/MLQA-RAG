"""The in-process production services (blueprint 5.5 to 5.8, 6.7, 8.5, 8.6, 9, 11.6): trust wiring, governance,
scope admin and the sentence stream, built from the service objects of `gateway_inprocess.app.Services`.

The routes that call them are the edge's (`gateway.production.register_production_routes`); with
`SERVICE_TRANSPORT=http` the edge uses `gateway.transport.HttpProduction` instead, which has the same surface.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import valkey

from citation_validator.streaming import verdict_signer
from gateway.limits import gateway_client
from gateway.resume import ResumeBuffer
from gateway.trust import (
    PrincipalCache,
    RevocationConsumer,
    effective_step_up_policy,
)
from gateway_inprocess.account import Account
from gateway_inprocess.co_owner import co_owner_service
from gateway_inprocess.documents_extra import attach_documents_extra
from gateway_inprocess.lists import attach_lists
from gateway_inprocess.org import attach_org
from gateway_inprocess.remaining import attach_remaining
from gateway_inprocess.stream import SentenceStream, StreamDeps
from identity.governance import GovernanceService
from identity.lifecycle import Notifier, co_owner_set_effect, successor_transfer_effect
from identity.scope_admin import ScopeAdmin
from lmqa_auth.context import (
    ContextMinter,
    ContextVerifier,
    Signer,
    TrustRoot,
    trust_root_from_env,
)
from lmqa_db import Claims, connect_role
from lmqa_models.contracts import step_up_policy
from lmqa_models.envfile import merged_env
from lmqa_models.infra import load_infra_settings
from lmqa_models.policy import load_policy
from lmqa_models.principal import Principal
from lmqa_models.settings import Settings

log = logging.getLogger("gateway.production")


def _aws_kms(region: str) -> Any:
    from lmqa_keys.providers import AwsKmsProvider

    return AwsKmsProvider(region=region)


def _trust_root(settings: Settings) -> TrustRoot:
    """KMS (`KMS_PROVIDER=aws`, `KMS_TRUST_ROOT_ID`), else `LMQA_TRUST_ROOT_PEM_FILE`, else a per-process root,
    which is valid only while every signer and verifier runs in this process (MVP deviation 1)."""
    del settings
    return trust_root_from_env(
        merged_env(),
        kms_provider=load_infra_settings().kms_provider,
        kms_factory=_aws_kms,
        allow_ephemeral=True,
    )


class ProductionServices:
    def __init__(self, settings: Settings, mvp: Any, *, publish_trust_bundle: bool = True) -> None:
        self.settings = settings
        self.mvp = mvp
        self.policy = load_policy()
        # The contract's step-up policy with the testing-only POLICY_STEP_UP_STRENGTH; a weaker value with
        # APP_ENV=production raises ConfigError here, so the gateway does not start.
        self.step_up = effective_step_up_policy(
            step_up_policy(), self.policy.step_up_strength, app_env=settings.app_env
        )
        infra = load_infra_settings()
        self.root = _trust_root(settings)
        from cryptography.hazmat.primitives import serialization

        self.trust_bundle = [(self.root.key_id, self.root.public_pem())]
        self.trust_roots = {
            self.root.key_id: serialization.load_pem_public_key(self.root.public_pem())
        }
        if (
            publish_trust_bundle
        ):  # the edge gateway publishes; the answer host (gateway_inprocess.answers) only reads
            self._publish_trust_bundle(settings)
        self.gateway_signer = Signer(self.root, "gateway")
        self.validator_signer = verdict_signer(self.root)  # signs verdicts (R-48.5)
        # verdict certificates revoked on `revocation:signer`
        self.revoked_signers: set[str] = set()
        self.minter = ContextMinter(self.gateway_signer)
        self.verifiers = {
            aud: ContextVerifier(aud, self.trust_bundle)
            for aud in ("retrieval", "generation", "citation_validator", "identity")
        }
        self.principals = PrincipalCache()
        self.valkey: valkey.Valkey | None = None
        try:
            password = infra.valkey_password("gateway")
            self.valkey = valkey.Valkey.from_url(
                infra.valkey_url, username="gateway", password=password, socket_timeout=2
            )
        except Exception:
            self.valkey = None
        # Valkey limits, quotas and idempotency are built once in `gateway_inprocess.app.Services` (task 7.10).
        self.limits = mvp.limits
        self.quotas = mvp.quotas
        self.idempotency = mvp.idempotency
        self.revocation = RevocationConsumer(
            self.principals,
            valkey_factory=(lambda: self.valkey) if self.valkey else None,
            on_signer_revoked=self._revoke_signer,
            # Fallbacks (R-23.5, R-23.6): the trigger's NOTIFY on a direct connection, and the status poll.
            pg_connect=lambda: connect_role(settings, "lmqa_app", autocommit=True),
            current_pv=self._current_pv,
        )
        self.governance = GovernanceService(
            self._conn,
            self.policy,
            {
                "wall_lift": ScopeAdmin.lift_wall_effect,
                "private_read_enable": ScopeAdmin.private_read_enable_effect,
                "successor_transfer": successor_transfer_effect,
                "co_owner_set": co_owner_set_effect,
            },
        )
        self.scope = ScopeAdmin(self._conn, self.policy, Notifier.enqueue)
        attach_lists(self)  # task 23.4: walls, break-glass, matters, emergency access, admin drawer
        attach_org(self)  # task 23.1: organization settings, workspaces, email-bound invites
        # task 23.3: authenticators, onboarding status, sign out everywhere
        self.account = Account(self)
        self.co_owner = co_owner_service(
            self.mvp.identity, self.governance, self._conn, self.policy
        )  # task 23.2
        attach_documents_extra(self)  # task 23.5: OCR review, document controls, holding queue
        attach_remaining(
            self
        )  # task 23.6: quotas, policy, operator approvals, citations, exports, preview
        self.stream = SentenceStream(
            StreamDeps(
                settings=settings,
                db=mvp.db,
                retrieval=mvp.retrieval,
                validator_signer=self.validator_signer,
                trust_roots=self.trust_roots,
                revoked_signers=self.revoked_signers,
                register_stream=self.revocation.register_stream,
                keys=mvp.keys,
                nli=self._nli(),
                on_fail=self._on_fail,
                # Lazily connected (the gateway ACL user, keys `sse:*`), so building the services needs no Valkey.
                resume=ResumeBuffer(gateway_client, mvp.db, mvp.keys),
            )
        )

    def _revoke_signer(self, kid: str) -> None:
        for v in self.verifiers.values():
            v.deny(kid)
        self.revoked_signers.add(kid)

    def _current_pv(self, user_id: str) -> int | None:
        """The user's principal_version now (None once removed); the status poll compares it (R-23.6)."""
        with self.mvp.db.scoped(user_id) as scope:
            row = scope.execute("select app_principal_version() as pv").fetchone()
        return None if row is None or row["pv"] is None else int(row["pv"])

    def _on_fail(self, workspace_id: str) -> str:
        """The workspace delivery policy (R-48.1, R-48.2): `strip` (sentence_gated, the default) or `regenerate`
        (buffered). Read through the identity pool: the app role has no grant on `workspaces`."""
        with self._conn() as conn:
            row = conn.execute(
                "select on_fail from workspaces where id = %s", [workspace_id]
            ).fetchone()
        return str(row["on_fail"]) if row else "strip"

    def _publish_trust_bundle(self, settings: Settings) -> None:
        """Public keys only: workers and services verify envelopes and tokens against this bundle (9.1)."""
        import json

        path = settings.data_dir / "trust" / "bundle.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({k: pem.decode() for k, pem in self.trust_bundle}), encoding="utf-8"
        )

    def _nli(self) -> Any:
        """V6: the pinned NLI model with feature `pinned_nli_validator` on (a missing model or NLI_MODEL_HASH fails
        V6 closed), else the LLM entailment judge that can only remove (gateway_inprocess.entailment). The buffered
        flow already built one; it is reused so the model loads once."""
        from gateway_inprocess.entailment import v6_judge

        return getattr(getattr(self.mvp, "queries", None), "nli", None) or v6_judge(self.settings)

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        with self.mvp.db.as_service("identity", Claims(actor="gateway:production")) as conn:
            yield conn

    def start(self) -> None:
        self.revocation.start()

    def context_for(self, p: Principal, audience: str, request_id: str) -> Any:
        """Mint and verify a context token for one internal call (9.1). In one process the verify step is the
        receiving service's check, run here so the same code path is exercised before the services split."""
        m = p.membership
        assert m is not None
        token = self.minter.mint(
            audience=audience,
            sub=p.user_id,
            org_id=m.org_id,
            workspace_id=m.workspace_id,
            role=m.role,
            auth_strength="unknown",
            scope_hash="",
            scope_version=0,
            pv=0,
            request_id=request_id,
        )
        return self.verifiers[audience].verify(token)
