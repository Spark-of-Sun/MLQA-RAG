"""Raise a detection signal as an `alerts` row (blueprint 13.6, R-63, task 19.8).

Every caller goes through the database function `alert_raise` (db/policies/40_alerts.sql). It fixes each rule's
severity and summary, so an alert can never carry document, question or answer text or a secret; the caller passes
only the rule, the organization and workspace IDs and a subject token (IDs, hashes, an hour) that deduplicates the
alert while it is open. Each database role may raise only its own rules.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger("lmqa.alerts")
SUBJECT = re.compile(r"[A-Za-z0-9:._-]{1,160}")


def hour_bucket(now: datetime | None = None) -> str:
    """The current UTC hour as a subject part: one alert per subject and hour."""
    return (now or datetime.now(UTC)).strftime("%Y%m%d%H")


def raise_alert(
    conn: Any,
    rule: str,
    *,
    subject: str,
    org_id: Any = None,
    workspace_id: Any = None,
) -> bool:
    """Insert one alert through `alert_raise` on `conn` (a connection or a scope); True when a new row was written,
    False when the same alert is already open."""
    if not SUBJECT.fullmatch(subject):
        raise ValueError("an alert subject is an id, hash or time token")
    row = conn.execute(
        "select alert_raise(%s, %s, %s, %s) as n",
        [
            rule,
            str(org_id) if org_id else None,
            str(workspace_id) if workspace_id else None,
            subject,
        ],
    ).fetchone()
    n = row["n"] if isinstance(row, dict) else (row[0] if row else 0)
    return bool(n)


def raise_alert_safely(
    open_conn: Callable[[], AbstractContextManager[Any]],
    rule: str,
    *,
    subject: str,
    org_id: Any = None,
    workspace_id: Any = None,
) -> bool:
    """`raise_alert` in its own transaction; a failure is logged (rule and exception type only) and never raised,
    so a lost alert cannot change the caller's answer."""
    try:
        with open_conn() as conn:
            return raise_alert(
                conn, rule, subject=subject, org_id=org_id, workspace_id=workspace_id
            )
    except Exception as exc:
        log.warning("alert %s not recorded (%s)", rule, type(exc).__name__)
        return False
