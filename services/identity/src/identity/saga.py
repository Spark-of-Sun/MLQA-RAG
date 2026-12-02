"""Organization provisioning saga (blueprint 7.2, G2.1, G2.2; R-12).

Steps, each persisted before the next starts, so a crash at any point resumes where it stopped:

  1 org_row        organizations row in state `pending` with its deployment type and data region (invisible: no
                   active membership can reach it)
  2 kms_key        organization CMK (multi-Region, KeyGuard policy) and its replica; org_keys row
  3 audit_key      this month's control-chain audit key pair: public key stored, private key wrapped by the CMK
  4 auth0_org      Auth0 Organization with the connection enabled (idempotent by a name derived from the saga)
  5 auth0_member   the creator added to the Auth0 Organization with the super_admin role
  6 membership     super_admin membership `active`, approved by the system (16.2 CHECK)
  7 activate       organization `pending` -> `active`, audit event `org.created`

Replaying a request with the same idempotency key returns the existing saga and creates nothing (G2.1).

Retry rule (Q-31, resolved by assumption): a failed step is retried by the identity worker with exponential backoff
(`backoff_seconds`). It is permanent on a non-retryable error (`is_permanent`) or on the `max_attempts`-th failure
(default 5). A permanent failure compensates the completed steps in reverse order: remove the membership, remove the
Auth0 Organization, schedule the CMK's deletion with the policy window (a key is never destroyed immediately), and
leave the organization `pending` (G2.2: the inventory diff after compensation is empty).
"""

from __future__ import annotations

import contextlib
import hashlib
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg

import lmqa_audit
from identity.auth0_mgmt import Auth0Error, Auth0Management
from lmqa_keys.keyguard import compensate_unactivated
from lmqa_keys.keyring import KeyRing
from lmqa_keys.providers import KeyProvider, KeyProviderError

ConnFactory = Callable[[], AbstractContextManager[Any]]
STEPS = ("org_row", "kms_key", "audit_key", "auth0_org", "auth0_member", "membership", "activate")
DEPLOYMENT_TYPES = ("legal", "medical", "both")
# Data regions an organization may be pinned to. Assumed list (the design names the field, not the values).
DATA_REGIONS = ("us-east-1", "us-west-2", "eu-west-1", "eu-central-1")
MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 30.0
BACKOFF_CAP_SECONDS = 3600.0
KEY_DELETION_WINDOW_DAYS = 30
_RETRYABLE_HTTP = {408, 409, 425, 429}


class SagaError(RuntimeError):
    """A saga invariant failed. Permanent: retrying cannot fix it."""


@dataclass(frozen=True)
class SagaResult:
    saga_id: str
    org_id: str | None
    state: str
    step: str
    attempts: int = 0


def is_permanent(exc: BaseException) -> bool:
    """Q-31 error classes: client errors from Auth0 (except timeouts, conflicts and rate limits), integrity and data
    errors from the database, and saga invariants are permanent. Provider outages, 5xx and transport errors are
    retried."""
    if isinstance(exc, SagaError):
        return True
    if isinstance(exc, Auth0Error):
        return (
            exc.status is not None and 400 <= exc.status < 500 and exc.status not in _RETRYABLE_HTTP
        )
    return isinstance(exc, psycopg.errors.IntegrityError | psycopg.errors.DataError)


def backoff_seconds(
    attempts: int, base: float = BACKOFF_BASE_SECONDS, cap: float = BACKOFF_CAP_SECONDS
) -> float:
    """Delay before the next attempt after `attempts` failures: base, 2*base, 4*base, ... capped."""
    return min(cap, base * 2 ** max(attempts - 1, 0))


def auth0_org_name(saga_id: str, display: str) -> str:
    """Deterministic Auth0 Organization name (lowercase, digits, hyphens, at most 50 characters), so a retry after a
    crash finds the organization it created instead of creating a second one."""
    base = re.sub(r"[^a-z0-9-]+", "-", display.lower()).strip("-")[:30].strip("-") or "org"
    return f"{base}-{hashlib.sha256(saga_id.encode()).hexdigest()[:12]}"


class OrganizationSaga:
    def __init__(  # noqa: PLR0913 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        conn: ConnFactory,
        provider: KeyProvider,
        auth0: Auth0Management | None,
        *,
        alias_prefix: str = "alias/lmqa-dev-org-",
        key_policy: Callable[[str], str] | None = None,
        replica_region: str | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        backoff_base: float = BACKOFF_BASE_SECONDS,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._conn = conn
        self._provider = provider
        self._ring = KeyRing(provider)
        self._auth0 = auth0
        self._alias_prefix = alias_prefix
        self._key_policy = key_policy
        self._replica_region = replica_region
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base

    # --- public ---------------------------------------------------------------------------------------------

    def start(  # noqa: PLR0913 - the R-12.1 request fields
        self,
        *,
        user_id: str,
        user_sub: str,
        name: str,
        deployment_type: str,
        data_region: str,
        idempotency_key: str,
    ) -> SagaResult:
        """Record the saga (or find the one this idempotency key already started) and run it as far as it goes."""
        if deployment_type not in DEPLOYMENT_TYPES:
            raise SagaError(f"deployment type must be one of {', '.join(DEPLOYMENT_TYPES)}")
        if data_region not in DATA_REGIONS:
            raise SagaError(f"data region must be one of {', '.join(DATA_REGIONS)}")
        with self._conn() as conn:
            row = conn.execute(
                "insert into provisioning_sagas (kind, idempotency_key, user_id, input)"
                " values ('organization', %s, %s, jsonb_build_object('name', %s::text,"
                " 'deployment_type', %s::text, 'data_region', %s::text, 'sub', %s::text))"
                " on conflict (kind, user_id, idempotency_key) do update set updated_at = provisioning_sagas.updated_at"
                " returning id",
                [idempotency_key, user_id, name, deployment_type, data_region, user_sub],
            ).fetchone()
        return self.resume(str(row["id"]))

    def resume(self, saga_id: str) -> SagaResult:
        saga = self._load(saga_id)
        if saga["state"] == "compensating":
            return self.compensate(saga_id)
        if saga["state"] != "running":
            return self._result(saga)
        try:
            for step in STEPS[STEPS.index(saga["step"]) + 1 if saga["step"] in STEPS else 0 :]:
                getattr(self, f"_step_{step}")(saga)
                saga = self._advance(saga_id, step)
            return self._finish(saga_id, "completed")
        except (Auth0Error, KeyProviderError, SagaError, psycopg.Error) as exc:
            attempts = self._bump(saga_id, f"{type(exc).__name__}: {exc}")
            if is_permanent(exc) or attempts >= self.max_attempts:
                # a compensation that fails stays `compensating`; the worker resumes it (`due`)
                with contextlib.suppress(Auth0Error, KeyProviderError, psycopg.OperationalError):
                    return self.compensate(saga_id)
            return self._result(self._load(saga_id))

    def due(self) -> list[str]:
        """Sagas the worker should pick up now: running sagas whose backoff elapsed (a request that crashed counts as
        one failure), and compensations that did not finish."""
        with self._conn() as conn:
            rows = conn.execute(
                "select id from provisioning_sagas where kind = 'organization' and ("
                " state = 'compensating' and updated_at < now() - make_interval(secs => %s)"
                " or state = 'running' and updated_at < now() - make_interval(secs =>"
                " least(%s, %s * power(2, greatest(attempts - 1, 0))))"
                ") order by updated_at limit 100",
                [self.backoff_base, BACKOFF_CAP_SECONDS, self.backoff_base],
            ).fetchall()
        return [str(r["id"]) for r in rows]

    def compensate(self, saga_id: str) -> SagaResult:
        """Undo the completed steps in reverse order. Idempotent: an interrupted compensation resumes."""
        saga = self._load(saga_id)
        if saga["state"] in {"completed", "compensated"}:
            return self._result(saga)
        self._set(saga_id, state="compensating")
        org_id = saga["org_id"]
        if org_id:  # membership (6)
            with self._conn() as conn:
                conn.execute(
                    "delete from memberships where org_id = %s and user_id = %s",
                    [org_id, saga["user_id"]],
                )
        if saga["auth0_org_id"] and self._auth0:  # auth0_member (5) goes with auth0_org (4)
            self._auth0.delete_organization(saga["auth0_org_id"])
            self._set(saga_id, auth0_org_id=None)
            if org_id:
                with self._conn() as conn:
                    conn.execute(
                        "update organizations set auth0_org_id = null where id = %s", [org_id]
                    )
        for ref in (
            saga["kms_replica_ref"],
            saga["kms_key_ref"],
        ):  # audit_key (3) is wrapped by kms_key (2)
            if ref:
                # already pending deletion: the inventory diff still shows it scheduled. KeyGuard refuses unless
                # the organization never became active.
                with contextlib.suppress(KeyProviderError), self._conn() as conn:
                    compensate_unactivated(conn, self._provider, org_id, [ref])
        if org_id:  # org_row (1) stays `pending`
            with self._conn() as conn:
                conn.execute(
                    "update org_keys set state = 'pending_deletion' where org_id = %s and state <> 'destroyed'",
                    [org_id],
                )
        return self._finish(saga_id, "compensated")

    # --- steps ----------------------------------------------------------------------------------------------

    def _step_org_row(self, saga: dict[str, Any]) -> None:
        if saga["org_id"]:
            return
        data = saga["input"]
        with self._conn() as conn:
            org = conn.execute(
                "insert into organizations (name, kind, region, status, created_by)"
                " values (%s, %s, %s, 'pending', %s) returning id",
                [data["name"], data["deployment_type"], data["data_region"], saga["user_id"]],
            ).fetchone()
            conn.execute(
                "update provisioning_sagas set org_id = %s where id = %s", [org["id"], saga["id"]]
            )
        saga["org_id"] = str(org["id"])

    def _step_kms_key(self, saga: dict[str, Any]) -> None:
        org_id = str(saga["org_id"])
        if not saga["kms_key_ref"]:
            policy = self._key_policy(org_id) if self._key_policy else None
            ref = self._provider.create_key(
                alias=f"lmqa-org-{org_id}"
                if self._provider.name == "openbao"
                else f"{self._alias_prefix}{org_id}",
                tags={"org_id": org_id, "project": "lmqa"},
                policy=policy,
            )
            self._set(saga["id"], kms_key_ref=ref)
            saga["kms_key_ref"] = ref
        replica = saga["kms_replica_ref"]
        if not replica and self._replica_region and hasattr(self._provider, "replicate"):
            replica = self._provider.replicate(saga["kms_key_ref"], self._replica_region)  # type: ignore[attr-defined]
            self._set(saga["id"], kms_replica_ref=replica)
            saga["kms_replica_ref"] = replica
        with self._conn() as conn:
            conn.execute(
                "insert into org_keys (org_id, key_version, provider, key_ref, replica_ref)"
                " values (%s, 1, %s, %s, %s) on conflict do nothing",
                [org_id, self._provider.name, saga["kms_key_ref"], replica],
            )
            conn.execute(
                "update organizations set kms_key_ref = %s where id = %s",
                [saga["kms_key_ref"], org_id],
            )

    def _step_audit_key(self, saga: dict[str, Any]) -> None:
        # the key ring's audit key format and encryption context, so the audit chain can open it (KD-10)
        with self._conn() as conn:
            self._ring.ensure_audit_key(conn, str(saga["org_id"]), None, datetime.now(UTC).date())

    def _step_auth0_org(self, saga: dict[str, Any]) -> None:
        if not self._auth0 or saga["auth0_org_id"]:
            return
        name = auth0_org_name(str(saga["id"]), saga["input"]["name"])
        auth0_id = self._auth0.find_organization(name) or self._auth0.create_organization(
            name=name,
            display_name=saga["input"]["name"],
            metadata={"lmqa_org_id": str(saga["org_id"])},
        )
        self._set(saga["id"], auth0_org_id=auth0_id)
        saga["auth0_org_id"] = auth0_id
        with self._conn() as conn:
            conn.execute(
                "update organizations set auth0_org_id = %s where id = %s",
                [auth0_id, saga["org_id"]],
            )

    def _step_auth0_member(self, saga: dict[str, Any]) -> None:
        if not self._auth0 or not saga["auth0_org_id"]:
            return
        self._auth0.add_member(saga["auth0_org_id"], saga["input"]["sub"])
        self._auth0.assign_role(saga["auth0_org_id"], saga["input"]["sub"], "super_admin")

    def _step_membership(self, saga: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "insert into memberships (user_id, org_id, role, status, state_reason, decided_at)"
                " select %s, %s, 'super_admin', 'active', 'approved', now()"
                " where not exists (select 1 from memberships where user_id = %s and org_id = %s)",
                [saga["user_id"], saga["org_id"], saga["user_id"], saga["org_id"]],
            )

    def _step_activate(self, saga: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "update organizations set status = 'active', state_changed_at = now()"
                " where id = %s and status = 'pending'",
                [saga["org_id"]],
            )
            lmqa_audit.append(
                conn,
                org_id=saga["org_id"],
                action="org.created",
                actor_id=saga["user_id"],
                target_type="organization",
                target_id=saga["org_id"],
                payload={
                    "saga": str(saga["id"]),
                    "kind": saga["input"]["deployment_type"],
                    "region": saga["input"]["data_region"],
                },
            )

    # --- persistence ----------------------------------------------------------------------------------------

    def _load(self, saga_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "select * from provisioning_sagas where id = %s", [saga_id]
            ).fetchone()
        if not row:
            raise SagaError(f"saga {saga_id} not found")
        saga = dict(row)
        for key in ("id", "org_id", "user_id"):
            if isinstance(saga.get(key), UUID):
                saga[key] = str(saga[key])
        return saga

    def _set(self, saga_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = %s" for k in fields)
        with self._conn() as conn:
            conn.execute(
                f"update provisioning_sagas set {cols}, updated_at = now() where id = %s",  # noqa: S608 - column names are keyword args from this module; values bound
                [*fields.values(), saga_id],
            )

    def _advance(self, saga_id: str, step: str) -> dict[str, Any]:
        self._set(saga_id, step=step)
        return self._load(saga_id)

    def _bump(self, saga_id: str, error: str) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "update provisioning_sagas set attempts = attempts + 1, error = %s, updated_at = now()"
                " where id = %s returning attempts",
                [error[:500], saga_id],
            ).fetchone()
        return int(row["attempts"])

    def _finish(self, saga_id: str, state: str) -> SagaResult:
        self._set(saga_id, state=state)
        return self._result(self._load(saga_id))

    @staticmethod
    def _result(saga: dict[str, Any]) -> SagaResult:
        return SagaResult(
            str(saga["id"]),
            saga["org_id"],
            saga["state"],
            saga["step"],
            int(saga.get("attempts") or 0),
        )
