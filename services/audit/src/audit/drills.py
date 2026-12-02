"""Backup, restore, escrow and destruction drills as automated jobs (task 19.7; blueprint 12.7 to 12.9, 22; R-56.6,
R-56.7, R-57.5, R-58.5).

Every drill runs on its own scratch target and never on the live database or object store:

* a throwaway database `lmqa_drill_<hex>` (and `lmqa_drill_<hex>_bak` for the backup copy), created on the local
  PostgreSQL server, migrated to head with db/policies and grants (`lmqa_db.migrate.apply`), and dropped at the end;
* throwaway OpenBao transit keys `lmqa-drill-<hex>-*`, destroyed at the end; drills refuse any provider other than
  OpenBao, so they never create or schedule AWS keys;
* a temporary directory standing in for the tombstone ledger bucket (same S3 calls as `TOMBSTONE_BUCKET`).

The live database name (LMQA_DB_NAME) is refused as a target, and every name is checked against the drill pattern
before it is created, copied or dropped. Destructive steps use the production paths: KeyGuard
(`destroy_workspace_keys`, `destroy_org_keys` with the drill window, `finalize_org_keys`) behind a seeded, approved
`platform_destroy` request, `KeyRing.shred_document`, `mirror_tombstones` and `replay_tombstones`.

Drills:

  restore-shred   annual (R-57.5): back up, crypto-shred a document, mirror the ledger, restore the backup, replay the
                  ledger before "traffic", and check the shredded key stays unreadable while the other still opens
  escrow          quarterly (R-57.5, R-57.2): seal a workspace (CMK copies removed), check its content is unreadable,
                  release the escrow copy into the isolated scratch database and check the content opens again
  destroy         annual full destroy (R-56.6, R-56.7): a sealed drill organization with the 7-day drill window runs
                  the key stage and R6 through KeyGuard; decryption must fail, the tombstones must exist, and a
                  restore of the pre-destruction backup must come back destroyed after the replay
  all             the three in sequence

The provider window cannot be waited out in a job, so the destroy drill schedules with KeyGuard's `now` set one
drill window in the past (the request's wait is seeded to have elapsed by then); the database trigger still checks
the recorded window against its own clock. A JSON report (IDs, counts and pass/fail only) is written to
`data/drills/<drill>-<UTC time>.json`; the exit code is 1 when any check fails.

    python -m audit.drills restore-shred | escrow | destroy | all [--keep]      # `make drill DRILL=...`
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import re
import secrets
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from audit.anchor import mirror_tombstones, replay_tombstones
from lmqa_db import connect_role
from lmqa_db.migrate import NOLOGIN_OWNERS, apply
from lmqa_keys.keyguard import (
    destroy_org_keys,
    destroy_workspace_keys,
    destruction_record,
    finalize_org_keys,
)
from lmqa_keys.keyring import KeyRing, encryption_context
from lmqa_keys.providers import DRILL_DELETION_WINDOW_DAYS, KeyProvider, provider_from_settings
from lmqa_models.policy import load_policy
from lmqa_models.settings import Settings, load_settings
from lmqa_security.redact import configure_logging

log = logging.getLogger("audit.drills")
SCRATCH = re.compile(r"^lmqa_drill_[0-9a-f]{12}(_bak)?$")
KEY_PREFIX = "lmqa-drill-"
LEDGER_BUCKET = "drill-ledger"
ACTOR = "audit:drill"
MAINTENANCE_DB = "postgres"


class DrillError(RuntimeError):
    """The drill refused to run (unsafe target or provider)."""


# --- scratch targets ------------------------------------------------------------------------------------------


class LocalLedger:
    """The S3 calls the ledger uses (put, get, list), on a temporary directory instead of TOMBSTONE_BUCKET."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, bucket: str, key: str) -> Path:
        path = (self._root / bucket / key).resolve()
        if not path.is_relative_to(self._root.resolve()):
            raise DrillError("ledger key escapes the drill directory")
        return path

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **_: Any) -> dict[str, Any]:
        path = self._path(Bucket, Key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Body)
        return {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Body": io.BytesIO(self._path(Bucket, Key).read_bytes())}

    def get_paginator(self, name: str) -> LocalLedger:
        if name != "list_objects_v2":
            raise DrillError(f"unsupported ledger call {name}")
        return self

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        base = self._root / Bucket
        keys = (
            sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())
            if base.exists()
            else []
        )
        return [{"Contents": [{"Key": k} for k in keys if k.startswith(Prefix)]}]


class Scratch:
    """Throwaway databases and drill keys; everything created here is removed by `cleanup`."""

    def __init__(self, settings: Settings, provider: KeyProvider) -> None:
        if getattr(provider, "name", "") != "openbao" or not hasattr(provider, "destroy_now"):
            raise DrillError("drills run only on OpenBao drill keys (KMS_PROVIDER=openbao)")
        self.settings = settings
        self.provider = provider
        self.tag = secrets.token_hex(6)
        self.databases: list[str] = []
        self.keys: list[str] = []
        self.ledger_dir = Path(tempfile.mkdtemp(prefix="lmqa-drill-ledger-"))
        self.ledger = LocalLedger(self.ledger_dir)

    def _guard(self, name: str) -> str:
        if not SCRATCH.fullmatch(name) or name == self.settings.db_name:
            raise DrillError("refusing a database that is not a drill scratch target")
        return name

    def _admin(self) -> psycopg.Connection[Any]:
        return connect_role(self.settings, "postgres", database=MAINTENANCE_DB, autocommit=True)

    def create(self) -> str:
        """A new scratch database at schema head with policies and grants (roles already exist: `make migrate`)."""
        name = self._guard(f"lmqa_drill_{self.tag}")
        with self._admin() as conn:
            conn.execute(
                sql.SQL("create database {} owner lmqa_owner").format(sql.Identifier(name))
            )
        self.databases.append(name)
        with connect_role(self.settings, "postgres", database=name, autocommit=True) as conn:
            conn.execute("create extension if not exists vector")
            conn.execute("revoke all on schema public from public")
            conn.execute("grant all on schema public to lmqa_owner")
            for owner in NOLOGIN_OWNERS:
                conn.execute(
                    sql.SQL("grant usage, create on schema public to {}").format(
                        sql.Identifier(owner)
                    )
                )
        apply(self.settings, name)
        return name

    def backup(self, source: str) -> str:
        """A copy of `source` as it is now (CREATE DATABASE ... TEMPLATE): the backup that is later restored."""
        target = self._guard(f"{self._guard(source)}_bak")
        with self._admin() as conn:
            conn.execute(
                sql.SQL("create database {} template {} owner lmqa_owner").format(
                    sql.Identifier(target), sql.Identifier(source)
                )
            )
        self.databases.append(target)
        return target

    def tx(self, name: str) -> Callable[[], AbstractContextManager[Any]]:
        """A connection factory on scratch database `name`: one transaction per use, as the drill actor."""
        database = self._guard(name)

        @contextmanager
        def factory() -> Iterator[Any]:
            with connect_role(
                self.settings, "postgres", database=database, row_factory=dict_row
            ) as conn:
                conn.execute("select set_config('app.actor', %s, false)", [ACTOR])
                yield conn

        return factory

    def key(self, purpose: str) -> str:
        ref = self.provider.create_key(
            alias=f"{KEY_PREFIX}{self.tag}-{purpose}", tags={"drill": "true"}, drill=True
        )
        self.keys.append(ref)
        return ref

    def cleanup(self, *, keep: bool = False) -> None:
        shutil.rmtree(self.ledger_dir, ignore_errors=True)
        for ref in self.keys:
            if not ref.startswith(KEY_PREFIX):
                continue
            try:
                self.provider.destroy_now(ref)  # type: ignore[attr-defined]
            except Exception as exc:
                log.debug("drill key %s: %s", ref, type(exc).__name__)
        if keep:
            log.warning("scratch databases kept: %s", ", ".join(self.databases))
            return
        with self._admin() as conn:
            for name in reversed(self.databases):
                conn.execute(
                    sql.SQL("drop database if exists {} with (force)").format(
                        sql.Identifier(self._guard(name))
                    )
                )


# --- seeding --------------------------------------------------------------------------------------------------


def _seed(conn: Any, s: Scratch, *, escrow_ref: str | None = None) -> tuple[str, str, str]:
    """A drill organization, one workspace, its CMK (drill key) and workspace key v1. Returns (org, ws, org key)."""
    org = str(
        conn.execute(
            "insert into organizations (name, kind) values (%s, 'legal') returning id",
            [f"Drill {s.tag}"],
        ).fetchone()["id"]
    )
    ws = str(
        conn.execute(
            "insert into workspaces (org_id, name) values (%s, %s) returning id",
            [org, f"Drill {s.tag}"],
        ).fetchone()["id"]
    )
    ref = s.key("org")
    conn.execute(
        "insert into org_keys (org_id, key_version, provider, key_ref, escrow_ref) values (%s, 1, %s, %s, %s)",
        [org, s.provider.name, ref, escrow_ref],
    )
    KeyRing(s.provider).create_workspace_key(
        conn, org, ws, escrow=(s.provider, escrow_ref) if escrow_ref else None
    )
    return org, ws, ref


def _opens(provider: KeyProvider, conn: Any, scope: tuple[str, str, str], material: bytes) -> bool:
    """Whether the document key of (org, workspace, document) still opens (a fresh ring: nothing from a cache)."""
    org, ws, doc = scope
    try:
        return KeyRing(provider).document_key(conn, org, ws, doc, 1) == material
    except Exception:
        return False


def _check(report: dict[str, Any], name: str, ok: bool) -> None:
    report["checks"][name] = bool(ok)
    log.info("%-40s %s", name, "pass" if ok else "FAIL")


# --- drills ---------------------------------------------------------------------------------------------------


def restore_and_shred(s: Scratch) -> dict[str, Any]:
    report: dict[str, Any] = {"drill": "restore-shred", "checks": {}}
    live = s.create()
    with s.tx(live)() as conn:
        org, ws, _ = _seed(conn, s)
        docs = [str(uuid4()), str(uuid4())]
        ring = KeyRing(s.provider)
        materials = {d: ring.create_document_key(conn, org, ws, d)[1] for d in docs}
    backup = s.backup(live)
    with s.tx(live)() as conn:
        KeyRing.shred_document(conn, org, ws, docs[0])
        _check(
            report,
            "shredded key unreadable",
            not _opens(s.provider, conn, (org, ws, docs[0]), materials[docs[0]]),
        )
    report["mirrored"] = mirror_tombstones(s.tx(live), s.ledger, LEDGER_BUCKET)
    _check(report, "tombstone mirrored to the ledger", report["mirrored"] >= 1)
    with s.tx(backup)() as conn:
        _check(
            report,
            "backup holds the key before replay",
            _opens(s.provider, conn, (org, ws, docs[0]), materials[docs[0]]),
        )
    report["replayed"] = replay_tombstones(s.tx(backup), s.ledger, LEDGER_BUCKET, org)
    with s.tx(backup)() as conn:
        _check(
            report,
            "restored key shredded after replay",
            not _opens(s.provider, conn, (org, ws, docs[0]), materials[docs[0]]),
        )
        _check(
            report,
            "other document restored and readable",
            _opens(s.provider, conn, (org, ws, docs[1]), materials[docs[1]]),
        )
    policy = load_policy()
    _check(report, "backups expire within 35 days", policy.backup_retention_days <= 35)
    return report


def escrow(s: Scratch) -> dict[str, Any]:
    report: dict[str, Any] = {"drill": "escrow", "checks": {}}
    isolated = s.create()
    escrow_ref = s.key("escrow")
    with s.tx(isolated)() as conn:
        org, ws, _ = _seed(conn, s, escrow_ref=escrow_ref)
        doc = str(uuid4())
        material = KeyRing(s.provider).create_document_key(conn, org, ws, doc)[1]
        has_escrow = conn.execute(
            "select count(*) as n from workspace_keys where workspace_id = %s and escrow_wrapped is not null",
            [ws],
        ).fetchone()["n"]
        _check(report, "workspace key has an escrow copy", has_escrow >= 1)
    with s.tx(isolated)() as conn:
        KeyRing(s.provider).seal_workspace(conn, ws)
        _check(
            report,
            "sealed workspace content unreadable",
            not _opens(s.provider, conn, (org, ws, doc), material),
        )
    with s.tx(isolated)() as conn:
        report["versions_restored"] = KeyRing(s.provider).unseal_workspace(
            conn, org, ws, (s.provider, escrow_ref)
        )
        _check(
            report,
            "content opens after escrow release",
            _opens(s.provider, conn, (org, ws, doc), material),
        )
    return report


def _seed_destroy_request(conn: Any, org: str, start: datetime) -> str:
    """A `platform_destroy` request already approved by the KeyGuard role set (a verified signatory, a security
    officer and two key custodians on distinct authenticators) whose wait elapsed before `start`."""
    request = str(
        conn.execute(
            "insert into governance_requests (org_id, kind, target_type, target_id, reason_code, initiator_id,"
            " initiator_kind, state, approvals_required, wait_seconds, wait_until, expires_at)"
            " values (%s, 'platform_destroy', 'organization', %s, 'drill', %s, 'operator', 'executable', 4, 0,"
            " %s, %s) returning id",
            [
                org,
                org,
                str(uuid4()),
                start - timedelta(hours=1),
                datetime.now(UTC) + timedelta(days=1),
            ],
        ).fetchone()["id"]
    )
    for role, kind in (
        ("signatory", "user"),
        ("security_officer", "operator"),
        ("key_custodian", "operator"),
        ("key_custodian", "operator"),
    ):
        conn.execute(
            "insert into governance_approvals (request_id, approver_id, approver_kind, authenticator_id,"
            " step_up_at, decision, approver_role) values (%s, %s, %s, %s, %s, 'approve', %s)",
            [request, str(uuid4()), kind, f"drill-{secrets.token_hex(4)}", start, role],
        )
    return request


def destroy(s: Scratch) -> dict[str, Any]:
    report: dict[str, Any] = {"drill": "destroy", "checks": {}}
    live = s.create()
    escrow_ref = s.key("escrow")
    start = datetime.now(UTC) - timedelta(days=DRILL_DELETION_WINDOW_DAYS + 1)
    with s.tx(live)() as conn:
        org, ws, org_ref = _seed(conn, s, escrow_ref=escrow_ref)
        doc = str(uuid4())
        material = KeyRing(s.provider).create_document_key(conn, org, ws, doc)[1]
        ctx = encryption_context(org, ws, "drill_sample")
        sample = s.provider.wrap(org_ref, b"drill", ctx)
        # R1 to R4 through the state machines: deletion_pending, the grace over, sealed (CMK copies removed).
        conn.execute(
            "update organizations set status = 'deletion_pending', deletion_requested_at = now() where id = %s",
            [org],
        )
        conn.execute(
            "update workspaces set status = 'frozen', frozen_at = now() where id = %s", [ws]
        )
        KeyRing(s.provider).seal_workspace(conn, ws)
        conn.execute(
            "update workspaces set status = 'sealed', sealed_at = now() where id = %s", [ws]
        )
        conn.execute("update organizations set status = 'sealed' where id = %s", [org])
        request = _seed_destroy_request(conn, org, start)
    with s.tx(live)() as conn:
        # The key stage, as the governance effect runs it while the request is executable.
        approvals = destroy_workspace_keys(conn, ws, request)
        conn.execute(
            "select app_tombstone_record('workspace', %s, %s, '{}'::text[], %s::uuid[])",
            [org, ws, [a.approver_id for a in approvals]],
        )
        plan = destroy_org_keys(conn, s.provider, org, request, drill=True, now=start)
        _check(report, "drill window is 7 days", plan.window_days == DRILL_DELETION_WINDOW_DAYS)
        conn.execute(
            "update governance_requests set state = 'executed', executed_at = now() where id = %s",
            [request],
        )
    backup = s.backup(live)
    with s.tx(live)() as conn:
        plan = finalize_org_keys(conn, s.provider, org, request)
        conn.execute(
            "update workspaces set status = 'destroyed' where org_id = %s and status = 'sealed'",
            [org],
        )
        conn.execute("update organizations set status = 'destroyed' where id = %s", [org])
        record = destruction_record(plan, datetime.now(UTC))
        conn.execute(
            "select app_tombstone_record('organization', %s, %s, %s::text[], %s::uuid[])",
            [org, org, plan.key_refs, [a.approver_id for a in plan.approvals]],
        )
        report["record_sha256"] = record["sha256"]
        report["approver_roles"] = sorted(a.approver_role for a in plan.approvals)
        _check(
            report,
            "record has custodian and security officer",
            {"key_custodian", "security_officer"} <= set(report["approver_roles"]),
        )
        tombs = conn.execute(
            "select count(*) as n from deletion_tombstones where org_id = %s"
            " and scope in ('workspace', 'organization')",
            [org],
        ).fetchone()["n"]
        _check(report, "workspace and organization tombstones", tombs >= 2)
        _check(
            report,
            "document key unreadable",
            not _opens(s.provider, conn, (org, ws, doc), material),
        )
    try:
        s.provider.unwrap(org_ref, sample, ctx)
        decrypt_fails = False
    except Exception:
        decrypt_fails = True
    _check(report, "decryption under the CMK fails", decrypt_fails)
    report["mirrored"] = mirror_tombstones(s.tx(live), s.ledger, LEDGER_BUCKET)
    report["replayed"] = replay_tombstones(s.tx(backup), s.ledger, LEDGER_BUCKET, org)
    with s.tx(backup)() as conn:
        left = conn.execute(
            "select (select count(*) from org_keys where org_id = %s and state <> 'destroyed')"
            " + (select count(*) from workspace_keys where org_id = %s and state <> 'destroyed') as n",
            [org, org],
        ).fetchone()["n"]
        _check(report, "restored backup destroyed after replay", left == 0)
    report["note"] = (
        "no vectors or objects are seeded in the scratch target; the purge is ingestion.retention"
    )
    return report


DRILLS: dict[str, Callable[[Scratch], dict[str, Any]]] = {
    "restore-shred": restore_and_shred,
    "escrow": escrow,
    "destroy": destroy,
}


def run(kind: str, *, keep: bool = False, settings: Settings | None = None) -> list[dict[str, Any]]:
    settings = settings or load_settings()
    provider = provider_from_settings()
    reports: list[dict[str, Any]] = []
    for name in DRILLS if kind == "all" else [kind]:
        scratch = Scratch(settings, provider)
        started = datetime.now(UTC)
        try:
            report = DRILLS[name](scratch)
        except Exception as exc:
            log.exception("drill %s failed", name)
            report = {"drill": name, "checks": {"completed": False}, "error": type(exc).__name__}
        finally:
            scratch.cleanup(keep=keep)
        report.update(
            started_at=started.isoformat(),
            finished_at=datetime.now(UTC).isoformat(),
            passed=bool(report["checks"]) and all(report["checks"].values()),
        )
        _write(settings, report)
        reports.append(report)
    return reports


def _write(settings: Settings, report: dict[str, Any]) -> None:
    out = settings.data_dir / "drills"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{report['drill']}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    log.info("drill %s: %s (%s)", report["drill"], "passed" if report["passed"] else "FAILED", path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("drill", choices=[*DRILLS, "all"])
    parser.add_argument(
        "--keep", action="store_true", help="keep the scratch databases for inspection"
    )
    args = parser.parse_args()
    configure_logging(logging.INFO)
    reports = run(args.drill, keep=args.keep)
    return 0 if all(r["passed"] for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
