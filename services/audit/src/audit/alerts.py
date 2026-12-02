"""Detection signals and alert delivery (blueprint 13.6, R-63, G9.3; task 19.8).

Signals are `alerts` rows. Request-path signals are raised where they are observed, through `alert_raise`
(`lmqa_audit.alerts`): policy-rejected writes (42501, ingestion), vector hits PostgreSQL refused (retrieval) and 404
bursts (gateway `gateway.detection`). Other components raise their own (identity: review overdue 48/72 h, Auth0 role
drift, token role mismatch; reconciler: outbox lag, scope mismatch; KeyGuard responder). This module runs the
periodic checks of the audit worker and delivers open alerts:

* `app_alert_signals(thresholds)` (db/policies/40_alerts.sql) returns rule, IDs and a subject token for: code-failure
  bursts, admins pending beyond N days, an approval followed by bulk member creation, active break-glass, emergency
  and operator sessions, dead outbox rows, disabled or deletion-scheduled organization keys, unusual token spend per
  workspace and daily token budgets at the alert percentage. Thresholds are settings (`thresholds_from_env`).
* audit-chain verification for every organization with a chain, and the schema audit (`app_boot_self_test`: FORCE
  RLS and role-attribute drift, R-63.4) every `ALERT_SCHEMA_AUDIT_INTERVAL_SECONDS` (nightly by default).
* delivery to the on-call webhook (`ONCALL_WEBHOOK_URL`, https only): each open alert once, retried until it succeeds.

Alerts never carry document, question or answer text, or secrets: the database fixes every summary, and delivery
sends rule, severity, summary (redacted again), organization ID and time only.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

from lmqa_audit.alerts import raise_alert
from lmqa_security.redact import redact_text

ConnFactory = Callable[[], AbstractContextManager[Any]]
log = logging.getLogger("audit.alerts")

# setting name -> (app_alert_signals key, type, default). Documented in .env.example; listed in lmqa_models.catalog.
THRESHOLDS: dict[str, tuple[str, type, float]] = {
    "ALERT_CODE_FAILURE_BURST": ("code_failure_burst", int, 20),
    "ALERT_CODE_FAILURE_WINDOW_MINUTES": ("code_failure_window_minutes", int, 10),
    "ALERT_ADMIN_PENDING_DAYS": ("admin_pending_days", int, 7),
    "ALERT_BULK_TENANTS_AFTER_APPROVAL": ("bulk_tenants_after_approval", int, 20),
    "ALERT_BULK_TENANTS_WINDOW_HOURS": ("bulk_tenants_window_hours", int, 24),
    "ALERT_TOKEN_SPEND_FACTOR": ("token_spend_factor", float, 3.0),
    "ALERT_TOKEN_SPEND_MIN_TOKENS": ("token_spend_min_tokens", int, 100000),
    "ALERT_QUOTA_PERCENT": ("quota_percent", int, 80),
}
SCHEMA_AUDIT_SETTING = "ALERT_SCHEMA_AUDIT_INTERVAL_SECONDS"
SCHEMA_AUDIT_DEFAULT = 86400


def _number(env: Mapping[str, str], name: str, kind: type, default: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0")
    return value


def thresholds_from_env(env: Mapping[str, str]) -> dict[str, float]:
    """The periodic-check thresholds as the JSON object `app_alert_signals` reads. Names only in errors."""
    return {
        key: _number(env, name, kind, default) for name, (key, kind, default) in THRESHOLDS.items()
    }


def schema_audit_interval(env: Mapping[str, str]) -> float:
    return _number(env, SCHEMA_AUDIT_SETTING, int, SCHEMA_AUDIT_DEFAULT)


class Alerting:
    def __init__(
        self,
        conn: ConnFactory,
        webhook_url: str | None,
        *,
        thresholds: Mapping[str, float] | None = None,
        schema_audit_every: float = SCHEMA_AUDIT_DEFAULT,
    ) -> None:
        if webhook_url and not webhook_url.startswith("https://"):
            raise ValueError("ONCALL_WEBHOOK_URL must be an https URL")
        self._conn = conn
        self._webhook = webhook_url
        self._thresholds = dict(thresholds or thresholds_from_env({}))
        self._schema_every = schema_audit_every
        self._schema_at: float | None = None

    def evaluate(self) -> int:
        """Raise every periodic signal that holds now; returns the number of new alerts."""
        n = 0
        with self._conn() as conn:
            row = conn.execute(
                "select coalesce(sum(alert_raise(s.rule, s.org_id, s.workspace_id, s.subject)), 0) as n"
                " from app_alert_signals(%s::jsonb) s",
                [json.dumps(self._thresholds)],
            ).fetchone()
            n += int(row["n"]) if row else 0
            bad = conn.execute(
                "select c.org_id from (select distinct org_id from audit_chains) c,"
                " lateral audit_verify(c.org_id) v where not v.ok"
            ).fetchall()
            for r in bad:
                n += raise_alert(
                    conn, "audit_chain_failed", org_id=r["org_id"], subject=str(r["org_id"])
                )
            n += self._schema_audit(conn)
        return n

    def _schema_audit(self, conn: Any) -> int:
        """R-63.4: FORCE RLS and role-attribute drift (the boot self-test's checks), on its own schedule."""
        now = time.monotonic()
        if self._schema_at is not None and now - self._schema_at < self._schema_every:
            return 0
        self._schema_at = now
        problems = conn.execute("select problem from app_boot_self_test()").fetchall()
        if not problems:
            log.info("schema audit passed")
            return 0
        log.error("schema audit FAILED: %d problem(s)", len(problems))
        return int(raise_alert(conn, "schema_drift", subject=datetime.now(UTC).strftime("%Y%m%d")))

    def deliver(self) -> int:
        if not self._webhook:
            return 0
        sent = 0
        with self._conn() as conn:
            rows = conn.execute(
                "select id, rule, severity, summary, org_id, created_at from alerts where state = 'open'"
                " order by id limit 100 for update skip locked"
            ).fetchall()
            for r in rows:
                body = json.dumps(
                    {
                        "rule": r["rule"],
                        "severity": r["severity"],
                        "summary": redact_text(r["summary"]),
                        "org_id": str(r["org_id"]) if r["org_id"] else None,
                        "created_at": r["created_at"].isoformat(),
                    }
                ).encode()
                req = urllib.request.Request(  # noqa: S310 - webhook URL comes from operator config
                    self._webhook,
                    data=body,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                try:
                    urllib.request.urlopen(req, timeout=5).close()  # noqa: S310 - webhook URL comes from operator config
                except OSError:
                    continue
                conn.execute(
                    "update alerts set state = 'delivered', delivered_at = now() where id = %s",
                    [r["id"]],
                )
                sent += 1
        return sent
