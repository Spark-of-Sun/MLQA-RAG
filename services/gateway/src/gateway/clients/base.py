"""The gateway's HTTP transport to the split services (task 7.6, R-1.10, R-28; closes DEV-12).

`SERVICE_TRANSPORT=inprocess` (default) keeps today's single process. `SERVICE_TRANSPORT=http` replaces the in-process
service objects with the clients in `gateway.clients`, which call each deployable with:

  X-Service-Name / X-Service-Credential   the gateway's caller credential (`SERVICE_CREDENTIAL_GATEWAY`)
  X-Context-Token                         minted per call from the caller's `principal_v` row (one audience, 60 s)
  X-Request-Id                            the id `gateway.request_id` gave this request

The gateway's own database access is then the `svc_gateway` role only: `principal_v` (read here) and `audit_append`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx

from gateway import request_id as rid
from lmqa_auth.context import ContextMinter, ContextTokenMinter, Signer
from lmqa_auth.rpc import (
    AUTH0_SUB_CLAIM,
    CONTEXT_HEADER,
    PRINCIPAL_CLAIM,
    REQUEST_ID_HEADER,
    SERVICE_CREDENTIAL_HEADER,
    SERVICE_NAME_HEADER,
    UNSCOPED_ROLE,
    principal_to_wire,
    service_error_from,
)
from lmqa_auth.service_app import SERVICE_PORTS
from lmqa_auth.strength import normalize
from lmqa_db import Claims, Row, ServiceDatabase, scoped
from lmqa_models.envfile import merged_env
from lmqa_models.errors import Unavailable
from lmqa_models.principal import Principal
from lmqa_models.settings import ConfigError

log = logging.getLogger("gateway.clients")

TRANSPORTS = ("inprocess", "http")
# Deployables the gateway calls, with the env name of each base URL.
CALLED = (
    "identity",
    "ingestion",
    "retrieval",
    "generation",
    "citation_validator",
    "audit",
    "answers",
)
DEFAULT_TIMEOUT_S = 60.0

# The verified Auth0 token's strength and the resolved principal for this request; set by an async route dependency
# (gateway.app), so the endpoint's threadpool call and a streamed response see them.
_auth_strength: ContextVar[str | None] = ContextVar("auth_strength", default=None)
_principal: ContextVar[Principal | None] = ContextVar("principal", default=None)


def bind_request(p: Principal | None, auth_strength: str | None) -> None:
    _principal.set(p)
    _auth_strength.set(auth_strength)


def current_principal() -> Principal | None:
    """The guard's principal for this request (None on public routes and outside a request)."""
    return _principal.get()


def require_principal() -> Principal:
    p = _principal.get()
    if p is None:
        raise Unavailable("No caller is bound to this internal call.")
    return p


def url_env(service: str) -> str:
    return f"{service.upper()}_SERVICE_URL"


@dataclass(frozen=True)
class TransportSettings:
    mode: str = "inprocess"
    urls: Mapping[str, str] = field(default_factory=dict[str, str])
    credential: str = ""
    timeout: float = DEFAULT_TIMEOUT_S

    @property
    def http(self) -> bool:
        return self.mode == "http"


def load_transport(env: Mapping[str, str] | None = None) -> TransportSettings:
    """`SERVICE_TRANSPORT` (inprocess | http), `<SERVICE>_SERVICE_URL` (default http://127.0.0.1:<port>),
    `SERVICE_HTTP_TIMEOUT_S` and the caller credential `SERVICE_CREDENTIAL_GATEWAY` (by name, never logged)."""
    env = merged_env() if env is None else env
    mode = (env.get("SERVICE_TRANSPORT") or "inprocess").strip().lower()
    if mode not in TRANSPORTS:
        raise ConfigError(f"SERVICE_TRANSPORT must be one of {', '.join(TRANSPORTS)}")
    urls = {
        s: (env.get(url_env(s)) or f"http://127.0.0.1:{SERVICE_PORTS[s]}").strip().rstrip("/")
        for s in CALLED
    }
    try:
        timeout = float(env.get("SERVICE_HTTP_TIMEOUT_S") or DEFAULT_TIMEOUT_S)
    except ValueError:
        raise ConfigError("SERVICE_HTTP_TIMEOUT_S must be a number of seconds") from None
    credential = (env.get("SERVICE_CREDENTIAL_GATEWAY") or "").strip()
    if mode == "http" and not credential:
        raise ConfigError(
            "SERVICE_TRANSPORT=http needs SERVICE_CREDENTIAL_GATEWAY (make setup generates it)"
        )
    return TransportSettings(mode, urls, credential, timeout)


class PrincipalSource:
    """`principal_v` through the `svc_gateway` pool (the only relation the gateway reads, 16.2)."""

    _COLUMNS = (
        "user_id, auth0_sub, org_id, workspace_id, role, membership_status, workspace_status, org_status,"
        " auth0_org_id, principal_version, scope_version, scope_hash"
    )

    def __init__(self, db: ServiceDatabase) -> None:
        self.db = db

    def _one(self, where: str, value: str) -> Row | None:
        with scoped(self.db, Claims(actor="gateway:principal")) as conn:
            return conn.execute(
                f"select {self._COLUMNS} from principal_v where {where} = %s"  # noqa: S608 - fixed column names
                " order by (membership_status = 'active') desc limit 1",
                [value],
            ).fetchone()

    def by_user(self, user_id: str) -> Row | None:
        return self._one("user_id", user_id)

    def by_sub(self, auth0_sub: str) -> Row | None:
        return self._one("auth0_sub", auth0_sub)


class Minting:
    """Context tokens for one internal call: from the caller's `principal_v` row when it has a live, unsuspended
    membership (`ContextTokenMinter`, R-28.1), otherwise an unscoped token (role `none`, no organization) that only
    identity accepts for login and onboarding."""

    def __init__(self, signer: Signer, principals: PrincipalSource) -> None:
        self._scoped = ContextTokenMinter(signer)
        self._raw = ContextMinter(signer)
        self.principals = principals

    def mint(
        self,
        audience: str,
        p: Principal | None,
        *,
        auth0_sub: str | None = None,
        user_id: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        request_id = rid.current_request_id() or str(uuid.uuid4())
        strength = normalize(_auth_strength.get())
        uid = p.user_id if p else user_id
        row = self.principals.by_user(uid) if uid else None
        claims: dict[str, Any] = dict(extra or {})
        sub = auth0_sub or (p.sub if p else None) or (str(row["auth0_sub"]) if row else None)
        if sub:
            claims[AUTH0_SUB_CLAIM] = sub
        if row is not None and row["membership_status"] != "suspended":
            if p is not None:
                claims[PRINCIPAL_CLAIM] = principal_to_wire(p)
            return self._scoped.mint(
                row, audience=audience, auth_strength=strength, request_id=request_id, extra=claims
            )
        if p is not None:
            claims[PRINCIPAL_CLAIM] = {**principal_to_wire(p), "membership": None}
        return self._raw.mint(
            audience=audience,
            sub=uid or "",
            org_id="",
            workspace_id=None,
            role=UNSCOPED_ROLE,
            auth_strength=strength,
            scope_hash="",
            scope_version=0,
            pv=0,
            request_id=request_id,
            extra=claims,
        )


class ServiceClient:
    """httpx calls to one deployable. Errors come back as the same `ServiceError` subclass the service raised;
    a connection failure is `Unavailable` (503, fail closed)."""

    def __init__(
        self,
        service: str,
        transport: TransportSettings,
        minting: Minting,
        *,
        audience: str | None = None,
    ) -> None:
        self.service = service
        self.audience = audience or service
        self._minting = minting
        self._credential = transport.credential
        self._http = httpx.Client(base_url=transport.urls[service], timeout=transport.timeout)

    def close(self) -> None:
        self._http.close()

    def headers(
        self,
        p: Principal | None,
        *,
        auth0_sub: str | None = None,
        user_id: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        token = self._minting.mint(
            self.audience, p, auth0_sub=auth0_sub, user_id=user_id, extra=extra
        )
        return {
            SERVICE_NAME_HEADER: "gateway",
            SERVICE_CREDENTIAL_HEADER: self._credential,
            CONTEXT_HEADER: token,
            REQUEST_ID_HEADER: rid.current_request_id() or str(uuid.uuid4()),
        }

    def _raise_for(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        try:
            body: Any = response.json()
        except ValueError:
            body = None
        log.info(
            "%s answered %d to %s", self.service, response.status_code, response.request.url.path
        )
        raise service_error_from(response.status_code, body, service=self.service)

    def call(  # noqa: PLR0913 - the request parts
        self,
        method: str,
        path: str,
        p: Principal | None,
        *,
        json_body: Any = None,
        params: Mapping[str, Any] | None = None,
        files: Any = None,
        data: Mapping[str, Any] | None = None,
        auth0_sub: str | None = None,
        user_id: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Any:
        """One call; the parsed JSON body (None for an empty one)."""
        headers = self.headers(p, auth0_sub=auth0_sub, user_id=user_id, extra=extra)
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = self._http.request(
                method, path, headers=headers, json=json_body, params=clean, files=files, data=data
            )
        except httpx.HTTPError as exc:
            log.warning("%s unreachable: %s", self.service, type(exc).__name__)
            raise Unavailable(f"The {self.service} service is unavailable.") from exc
        self._raise_for(response)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def stream(  # noqa: PLR0913 - the request parts
        self,
        method: str,
        path: str,
        p: Principal,
        *,
        json_body: Any = None,
        headers: Mapping[str, str] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Iterator[bytes]:
        """Open a streamed call now (a refusal raises before the gateway's response starts) and return its bytes;
        closing the iterator closes the upstream response, which stops the service's work."""
        request = self._http.build_request(
            method,
            path,
            json=json_body,
            headers={**self.headers(p, extra=extra), **(headers or {})},
        )
        try:
            response = self._http.send(request, stream=True)
        except httpx.HTTPError as exc:
            log.warning("%s unreachable: %s", self.service, type(exc).__name__)
            raise Unavailable(f"The {self.service} service is unavailable.") from exc
        if response.status_code >= 400:
            with contextlib.closing(response):
                response.read()
                self._raise_for(response)

        def chunks() -> Iterator[bytes]:
            try:
                yield from response.iter_raw()
            except httpx.HTTPError as exc:
                log.warning("%s stream broke: %s", self.service, type(exc).__name__)
            finally:
                response.close()

        return chunks()

    def public(self, path: str) -> Any:
        """An unauthenticated GET (`/v1/health`, `/v1/info`); None when the service does not answer."""
        try:
            response = self._http.get(path, timeout=3.0)
            return response.json() if response.status_code == 200 else None
        except httpx.HTTPError, json.JSONDecodeError, ValueError:
            return None
