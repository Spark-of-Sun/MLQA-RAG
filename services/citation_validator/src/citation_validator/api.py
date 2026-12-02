"""Citation validator deployable (blueprint 4.2 port 8004, R-83.2, KD-1): data plane, own role `svc_validator`.

    uvicorn citation_validator.asgi:app --host 0.0.0.0 --port 8004

Besides the shared `/v1/health`, `/v1/ready` and `/internal/v1/context` (`lmqa_auth.service_app`), it serves
`POST /internal/v1/validate`: V1 to V8 over a draft and its ledger (`validator.validate`), then V3 again against the
chunk hashes visible to the caller right now (`validator.recheck_integrity`, read under RLS as `svc_validator`).
Every internal route needs the gateway's service credential and a context token for audience `citation_validator`.

V6 uses the pinned NLI judge when `FEATURE_PINNED_NLI_VALIDATOR` is on; otherwise no judge is passed and V6 fails
closed. The gateway's flag-off Gemini entailment pass stays in the gateway until task 7.6 moves the query flow.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, FastAPI
from pydantic import BaseModel, Field

from citation_validator.validator import Verdict, recheck_integrity, validate
from lmqa_auth.context import ContextClaims
from lmqa_auth.service_app import create_service_app
from lmqa_db import StalePrincipalError, connect_router, scoped_context
from lmqa_models.contracts import feature_enabled
from lmqa_models.envfile import merged_env
from lmqa_models.rag import Source
from lmqa_models.settings import Settings, load_settings

SERVICE = "citation_validator"
DB_SERVICE = "validator"  # its NOBYPASSRLS role is svc_validator (lmqa_db.SERVICE_ROLES)
MAX_SOURCES = 200


class LedgerEntry(BaseModel):
    alias: str = Field(min_length=1, max_length=32)
    chunk_id: str
    document_id: str
    document_title: str = ""
    section: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    text: str
    sha256: str = Field(min_length=64, max_length=64)
    token_count: int = 0
    score: float = 0.0
    paginated: bool = True


class ValidateRequest(BaseModel):
    draft: dict[str, Any]
    ledger: list[LedgerEntry] = Field(max_length=MAX_SOURCES)
    recheck: bool = True


def _verdict(v: Verdict) -> dict[str, Any]:
    return {
        "index": v.index,
        "text": v.text,
        "aliases": v.aliases,
        "refusal": v.refusal,
        "heading": v.heading,
        "ok": v.ok,
        "checks": [c.as_dict() for c in v.checks],
    }


def _judge(settings: Settings) -> Any:
    """The pinned NLI judge, loaded once, with the flag on; None (V6 fails closed) otherwise."""
    if not feature_enabled("pinned_nli_validator"):
        return None
    from citation_validator.nli import pinned_judge

    return pinned_judge(settings.model_cache_dir, merged_env().get("NLI_MODEL_HASH"))


def create_app() -> FastAPI:
    settings = load_settings()
    judge = _judge(settings)
    router = connect_router(DB_SERVICE, settings)
    app, context = create_service_app(
        SERVICE,
        ready=router.ping,
        on_startup=[router.open],
        on_shutdown=[router.close],
        refused=(StalePrincipalError,),
    )

    @app.post("/internal/v1/validate")
    def check(
        body: ValidateRequest, claims: Annotated[ContextClaims, Depends(context)]
    ) -> dict[str, Any]:
        ledger = {e.alias: Source(**e.model_dump()) for e in body.ledger}
        answerable, verdicts = validate(body.draft, ledger, judge)
        if body.recheck and ledger:
            with scoped_context(router, claims) as conn:
                rows = conn.execute(
                    "select id, text_sha256 from chunks where id::text = any(%s)",
                    [[s.chunk_id for s in ledger.values()]],
                ).fetchall()
            recheck_integrity(verdicts, ledger, {str(r["id"]): r["text_sha256"] for r in rows})
        return {"answerable": answerable, "verdicts": [_verdict(v) for v in verdicts]}

    return app
