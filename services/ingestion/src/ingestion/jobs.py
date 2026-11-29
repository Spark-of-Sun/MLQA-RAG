"""Ingestion job queue: signed envelopes and fair-share slots (blueprint 9.3, 10.8; R-30, R-38.1; task 9.4).

The request path defers a job by calling Procrastinate's SQL function inside the transaction that inserted the
document row (R-30.2), so a job never exists without its document. This module imports nothing heavy, so
`DocumentService` can defer without loading the worker (`ingestion.production`).

Fair share (R-38.1): each workspace has N job-lock slots `ws:{id}:slot:{k}`, N = `app_ingest_slots(workspace)` (the
workspace's `ingest_slots`, else its organization's, else 2; db/migrations/0022_ingest_queue.sql). A Procrastinate
lock lets one job per lock run at a time, so a workspace never runs more than N jobs at once and a flooding
workspace leaves the worker's other slots to everyone else. The lock mode is `mutex`: a job waiting for a retry does
not hold its slot.
"""

from __future__ import annotations

import json
from typing import Any

from lmqa_auth.context import Signer, sign_envelope

QUEUE = "ingest"
TASK = "ingestion.ingest"
DEFAULT_SLOTS = 2
ENVELOPE_TTL = 24 * 3600  # covers the retries (5 attempts with exponential back-off)

_DEFER_SQL = """
select procrastinate_defer_jobs_v2(array[
    row(%(queue)s, %(task)s, 0, %(lock)s, null, %(args)s::jsonb, null, 'mutex')
        ::procrastinate_job_to_defer_v2
])
"""


def slot_prefix(workspace_id: str) -> str:
    return f"ws:{workspace_id}:slot:"


def slot_lock(workspace_id: str, document_id: str, slots: int = DEFAULT_SLOTS) -> str:
    """The document's slot: stable for the document, so its retries keep the same lock."""
    k = int(str(document_id).replace("-", ""), 16) % max(1, slots)
    return f"{slot_prefix(str(workspace_id))}{k}"


def defer_ingest(  # noqa: PLR0913 - the envelope fields, passed explicitly
    conn: Any,
    signer: Signer,
    *,
    org_id: str,
    workspace_id: str,
    owner_id: str,
    document_id: str,
    version: int,
    visibility: str,
    pv: int,
    slots: int = DEFAULT_SLOTS,
) -> int:
    """Call inside the transaction that inserted the document row; returns the job id."""
    envelope = sign_envelope(
        signer,
        {
            "org_id": str(org_id),
            "workspace_id": str(workspace_id),
            "owner_user_id": str(owner_id),
            "doc_id": str(document_id),
            "doc_version": int(version),
            "visibility": visibility,
            "pv": int(pv),
        },
        ttl=ENVELOPE_TTL,
    )
    row = conn.execute(
        _DEFER_SQL,
        {
            "queue": QUEUE,
            "task": TASK,
            "lock": slot_lock(str(workspace_id), str(document_id), slots),
            "args": json.dumps({"envelope": envelope}),
        },
    ).fetchone()
    ids = row["procrastinate_defer_jobs_v2"] if isinstance(row, dict) else row[0]
    return int(ids[0])


class JobQueue:
    """Defers ingest jobs signed by this instance's certified `ingestion` key (R-30.1). The uploader's principal
    version and the workspace's slot count are read in the caller's transaction, whose claims name the uploader."""

    def __init__(self, signer: Signer) -> None:
        self._signer = signer

    def defer(  # noqa: PLR0913 - the document's scope, passed explicitly
        self,
        conn: Any,
        *,
        org_id: str,
        workspace_id: str,
        owner_id: str,
        document_id: str,
        visibility: str,
        version: int = 1,
    ) -> int:
        row = conn.execute(
            "select app_principal_version() as pv, app_ingest_slots(%s) as slots", [workspace_id]
        ).fetchone()
        if row is None or row["pv"] is None:
            raise RuntimeError("the uploader has no membership in this transaction")
        return defer_ingest(
            conn,
            self._signer,
            org_id=org_id,
            workspace_id=workspace_id,
            owner_id=owner_id,
            document_id=document_id,
            version=version,
            visibility=visibility,
            pv=int(row["pv"]),
            slots=int(row["slots"]),
        )


def _aws_kms(region: str) -> Any:
    from lmqa_keys.providers import AwsKmsProvider

    return AwsKmsProvider(region=region)


def queue_from_env() -> JobQueue:
    """A queue signing with the KMS trust root or `LMQA_TRUST_ROOT_PEM_FILE`. A per-process root is refused: the
    worker runs in another process and could never verify it."""
    from lmqa_auth.context import trust_root_from_env
    from lmqa_models.envfile import merged_env
    from lmqa_models.infra import load_infra_settings

    root = trust_root_from_env(
        merged_env(),
        kms_provider=load_infra_settings().kms_provider,
        kms_factory=_aws_kms,
        allow_ephemeral=False,
    )
    return JobQueue(Signer(root, "ingestion"))
