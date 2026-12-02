"""audit-anchor and alerting worker (blueprint 4.2, 13.3, 13.6, 12.9): monthly audit partitions created ahead of
time, hourly Merkle anchors to the Object Lock bucket, tombstone mirroring to the ledger outside backups, alert
evaluation and delivery.

Anchors (task 19.5): every cycle anchors each complete hour not yet anchored (up to 24 back after downtime) to the
store chosen by `AUDIT_ANCHOR_STORE` (SeaweedFS locally, S3 Object Lock on AWS; see `audit.anchor`), then re-verifies
the newest anchor hourly and logs and alerts on a mismatch. This is the anchor job's entrypoint; the audit service has
no Procrastinate queue (the only Procrastinate app is ingestion's, on its own database role).

Retention (task 19.7): once a day, months older than AUDIT_PARTITION_RETENTION_MONTHS (0 or unset: off) whose
payload keys are all shredded are detached after their checkpoint is anchored (`audit.anchor.detach_expired`).
Tombstones are mirrored every cycle when TOMBSTONE_BUCKET is set.

    python -m audit.worker [--once]
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from audit.alerts import Alerting, schema_audit_interval, thresholds_from_env
from audit.anchor import (
    AnchorConfigError,
    Anchorer,
    anchor_client,
    anchor_config_from_env,
    detach_expired,
    ensure_partitions,
    mirror_tombstones,
)
from lmqa_audit.alerts import raise_alert_safely
from lmqa_db import Claims, Database
from lmqa_models.envfile import merged_env
from lmqa_models.infra import InfraConfigError
from lmqa_models.settings import load_settings
from lmqa_security.redact import configure_logging

log = logging.getLogger("audit.worker")
VERIFY_EVERY = 3600.0  # seconds between scheduled anchor verifications
DETACH_EVERY = (
    86400.0  # seconds between partition-retention passes (AUDIT_PARTITION_RETENTION_MONTHS)
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    configure_logging(logging.INFO)
    env = merged_env()
    db = Database(load_settings(), services=("audit",))
    db.open()

    @contextmanager
    def conn() -> Iterator[Any]:
        with db.as_service("audit", Claims(actor="audit:worker")) as c:
            yield c

    tomb_bucket = env.get("TOMBSTONE_BUCKET")
    s3 = None
    if tomb_bucket:
        import boto3

        s3 = boto3.client("s3", region_name=env.get("AWS_REGION", "us-east-1"))
    anchorer = _anchorer(conn)
    verified_at = -VERIFY_EVERY
    detached_at = -DETACH_EVERY
    detach_months = _int(env.get("AUDIT_PARTITION_RETENTION_MONTHS"), 0)
    alerting = Alerting(
        conn,
        env.get("ONCALL_WEBHOOK_URL"),
        thresholds=thresholds_from_env(env),
        schema_audit_every=schema_audit_interval(env),
    )
    try:
        while True:
            created = ensure_partitions(conn)
            if created:
                log.info("audit partitions created: %d", created)
            if anchorer:
                verified_at = _anchor_cycle(conn, anchorer, verified_at)
                if detach_months and time.monotonic() - detached_at >= DETACH_EVERY:
                    detached_at = _detach_cycle(conn, anchorer, detach_months, detached_at)
            if s3 and tomb_bucket:
                log.info("tombstones mirrored: %d", mirror_tombstones(conn, s3, tomb_bucket))
            log.info("alerts raised %d, delivered %d", alerting.evaluate(), alerting.deliver())
            if args.once:
                return 0
            time.sleep(60)
    finally:
        db.close()


def _int(value: str | None, default: int) -> int:
    try:
        return max(0, int(value)) if value not in (None, "") else default
    except ValueError:
        log.warning(
            "AUDIT_PARTITION_RETENTION_MONTHS is not an integer; partition retention is off"
        )
        return default


def _detach_cycle(conn: Any, anchorer: Anchorer, months: int, detached_at: float) -> float:
    """Daily: detach audit months older than AUDIT_PARTITION_RETENTION_MONTHS whose payload keys are all shredded,
    each after its checkpoint is anchored (R-61.5)."""
    s3, bucket = anchorer.store
    try:
        n = detach_expired(conn, s3, bucket, months, datetime.now(UTC).date())
        if n:
            log.info("audit retention: %d checkpoint(s) written, partitions detached", n)
        return time.monotonic()
    except (ClientError, BotoCoreError) as exc:
        log.warning("partition detach skipped: anchor store unavailable (%s)", type(exc).__name__)
    return detached_at


def _anchorer(conn: Any) -> Anchorer | None:
    """The hourly anchor job on the configured store (`audit.anchor.anchor_config_from_env`): SeaweedFS locally,
    S3 Object Lock on AWS. A store that cannot lock objects is logged and anchoring continues unlocked (outside
    production); a store that cannot be reached is logged and retried next cycle."""
    try:
        cfg = anchor_config_from_env()
    except (AnchorConfigError, InfraConfigError) as exc:
        log.warning("audit anchoring disabled: %s", exc)
        return None
    if cfg is None:
        log.info("audit anchoring is off (AUDIT_ANCHOR_STORE=off)")
        return None
    anchorer = Anchorer(conn, anchor_client(cfg), cfg.bucket, cfg.lock)
    try:
        locked = anchorer.ensure_bucket(create=cfg.creates_bucket)
        log.info("anchor store %s, Object Lock %s", cfg.store, cfg.lock.mode if locked else "off")
    except (ClientError, BotoCoreError) as exc:
        log.warning("anchor bucket check failed (%s); retrying on each cycle", type(exc).__name__)
    return anchorer


def _anchor_cycle(conn: Any, anchorer: Anchorer, verified_at: float) -> float:
    """Anchor every due hour, then (hourly, and after each new anchor) re-verify the newest anchor (R-61.3)."""
    try:
        written = anchorer.anchor_due()
        for res in written:
            log.info(
                "anchored %s: %d chain heads, locked=%s", res.period_start, res.leaves, res.locked
            )
        if written or time.monotonic() - verified_at >= VERIFY_EVERY:
            for period, ok in anchorer.verify_recent():
                if ok:
                    log.info("anchor %s verified", period)
                else:
                    _anchor_failed(conn, period)
            return time.monotonic()
    except (ClientError, BotoCoreError) as exc:
        log.warning("anchor store unavailable (%s); retrying next cycle", type(exc).__name__)
    return verified_at


def _anchor_failed(conn: Any, period: Any) -> None:
    """Failed anchor verification is a high-severity signal (blueprint 13.6)."""
    log.error("anchor verification FAILED for the hour starting %s", period)
    subject = period.strftime("%Y%m%d%H") if hasattr(period, "strftime") else str(period)
    raise_alert_safely(conn, "audit_anchor_failed", subject=subject)


if __name__ == "__main__":
    raise SystemExit(main())
