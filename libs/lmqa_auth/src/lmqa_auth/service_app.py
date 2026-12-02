"""The HTTP shell every split deployable runs (KD-1, R-83, R-84; closes DEV-01 together with task 7.6).

`create_service_app(name)` returns a FastAPI app with:

  GET /v1/health             liveness only, no dependency is checked (R-34)
  GET /v1/ready              the service's readiness probe (its own database pool), 503 when it fails
  GET /internal/v1/context   the verified context token's non-secret claims, for the gateway's HTTP clients (7.6)

and the `context` dependency that internal routes use: the caller's service credential (`X-Service-Name` and
`X-Service-Credential`, compared with `SERVICE_CREDENTIAL_<CALLER>`) and a context token for this service's audience,
verified against the trust bundle the gateway publishes (`LMQA_TRUST_BUNDLE_FILE`, default
`<LMQA_DATA_DIR>/trust/bundle.json`). The bundle holds public keys only; it is reloaded when the file changes, so a
gateway restart with a new trust root does not need the services restarted. Without a bundle every internal call is
refused (401), never accepted.
"""

# No `from __future__ import annotations`: `whoami` uses the local `context` dependency, which FastAPI must resolve
# when it builds the OpenAPI document (Python 3.14 defers annotations natively).

import contextlib
import json
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from lmqa_auth.context import ContextClaims, ContextTokenError, ContextVerifier, ReplayCache
from lmqa_auth.internal import context_dependency
from lmqa_auth.rpc import REQUEST_ID_HEADER, error_body
from lmqa_models.envfile import ROOT, merged_env
from lmqa_models.errors import ServiceError

# R-83.2: one port per deployable (frontend is 3000).
SERVICE_PORTS: dict[str, int] = {
    "gateway": 8000,
    "ingestion": 8001,
    "retrieval": 8002,
    "generation": 8003,
    "citation_validator": 8004,
    "identity": 8005,
    "ops": 8006,
    "audit": 8007,
    # The answer flow host (task 7.6): the gateway's query orchestration on the data plane, so the edge gateway
    # holds no content pool (`gateway_inprocess.answers`).
    "answers": 8008,
}
# Services that call other services (blueprint 4.7): the gateway, and ops for identity.
CALLERS = ("gateway", "ops")


def trust_bundle_path(env: Mapping[str, str]) -> Path:
    explicit = env.get("LMQA_TRUST_BUNDLE_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path(env.get("LMQA_DATA_DIR", str(ROOT / "data"))) / "trust" / "bundle.json"


def ops_trust_bundle_path(env: Mapping[str, str]) -> Path:
    """The operator plane's own trust bundle (task 19.4, R-66, R-68): public keys of the ops trust root, which is
    never the gateway's. Identity verifies ops calls against this bundle only, on its `/internal/v1/ops/*` routes."""
    explicit = env.get("LMQA_OPS_TRUST_BUNDLE_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path(env.get("LMQA_DATA_DIR", str(ROOT / "data"))) / "trust" / "ops-bundle.json"


def service_credentials(env: Mapping[str, str]) -> dict[str, str]:
    """caller -> its service credential (`SERVICE_CREDENTIAL_<CALLER>`); unset callers are refused."""
    return {
        caller: value
        for caller in CALLERS
        if (value := env.get(f"SERVICE_CREDENTIAL_{caller.upper()}", "").strip())
    }


def _read_bundle(path: Path) -> list[tuple[str, bytes]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [(str(kid), str(pem).encode()) for kid, pem in data.items()]


class BundleVerifier:
    """A `ContextVerifier` over the published trust bundle, rebuilt when the file changes. The replay cache is kept
    across rebuilds, so a reload never re-admits a used `jti`."""

    def __init__(self, audience: str, path: Path, *, issuer_identity: str = "gateway") -> None:
        self._aud = audience
        self._path = path
        self._issuer_identity = issuer_identity
        self._lock = threading.Lock()
        self._replay = ReplayCache()
        self._mtime: float | None = None
        self._verifier: ContextVerifier | None = None

    def _current(self) -> ContextVerifier:
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            raise ContextTokenError("no trust bundle") from None
        with self._lock:
            if self._verifier is None or mtime != self._mtime:
                try:
                    bundle = _read_bundle(self._path)
                except OSError, ValueError, AttributeError:
                    raise ContextTokenError("unreadable trust bundle") from None
                if not bundle:
                    raise ContextTokenError("empty trust bundle")
                self._verifier = ContextVerifier(
                    self._aud,
                    bundle,
                    issuer_identity=self._issuer_identity,
                    replay=self._replay,
                )
                self._mtime = mtime
            return self._verifier

    def verify(self, token: str, *, state_changing: bool = False) -> ContextClaims:
        return self._current().verify(token, state_changing=state_changing)


async def _echo_request_id(request: Request, call_next: Callable[[Request], Any]) -> Any:
    """Echo the gateway's request id (a UUID only), so one id names the call end to end (R-16.10)."""
    response = await call_next(request)
    with contextlib.suppress(ValueError):
        response.headers[REQUEST_ID_HEADER] = str(
            uuid.UUID(request.headers.get(REQUEST_ID_HEADER, ""))
        )
    return response


def create_service_app(  # noqa: PLR0913 - keyword-only wiring of one app
    name: str,
    *,
    audience: str | None = None,
    ready: Callable[[], None] | None = None,
    on_startup: Iterable[Callable[[], Any]] = (),
    on_shutdown: Iterable[Callable[[], Any]] = (),
    allowed_callers: frozenset[str] = frozenset({"gateway"}),
    refused: tuple[type[Exception], ...] = (),
) -> tuple[FastAPI, Callable[..., ContextClaims]]:
    """The app and its `context` dependency (use it as `Annotated[ContextClaims, Depends(context)]`). `refused`:
    exceptions that mean the token no longer holds (`lmqa_db.StalePrincipalError`), answered 401 like a bad token."""
    env = merged_env()
    verifier = BundleVerifier(audience or name, trust_bundle_path(env))
    context = context_dependency(verifier, service_credentials(env), allowed_callers)
    app = FastAPI(
        title=f"LMQA {name}",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        on_startup=list(on_startup),
        on_shutdown=list(on_shutdown),
    )
    app.state.service = name

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        # The gateway's HTTP client maps this back to the same ServiceError subclass (lmqa_auth.rpc).
        return JSONResponse(error_body(exc), status_code=exc.status)

    app.middleware("http")(_echo_request_id)

    for exc_type in refused:

        @app.exception_handler(exc_type)
        async def _refused(_: Request, __: Exception) -> JSONResponse:
            return JSONResponse({"detail": "invalid context token"}, status_code=401)

    @app.get("/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": name}

    @app.get("/v1/ready", response_model=None)
    def readiness() -> dict[str, str] | JSONResponse:
        try:
            if ready is not None:
                ready()
        except Exception:  # fail closed; the reason stays in the service log, not the response
            return JSONResponse({"status": "unavailable", "service": name}, status_code=503)
        return {"status": "ready", "service": name}

    @app.get("/internal/v1/context")
    def whoami(claims: Annotated[ContextClaims, Depends(context)]) -> dict[str, Any]:
        return {
            "aud": claims.aud,
            "sub": claims.sub,
            "org_id": claims.org_id,
            "workspace_id": claims.workspace_id,
            "role": claims.role,
            "request_id": claims.request_id,
        }

    return app, context
