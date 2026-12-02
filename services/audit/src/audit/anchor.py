"""Audit anchoring, verification and sealed-payload reading (blueprint 13.1 to 13.3, 12.9, G1.8, G9.1, G9.2).

Hourly: the latest hash of every audit chain (one per workspace, one control chain per organization) is a Merkle
leaf; the root, the leaves and the period are written as one JSON object to the Object Lock bucket (compliance mode
in production), so anyone holding the bucket can later prove that no event before the anchor was changed, even by a
database superuser. Deleting an anchor object is refused by Object Lock.

The `audit` service is the only holder of audit private keys: each workspace-month (and control-chain-month) private
key is wrapped by the organization CMK (lmqa_keys.KeyRing.ensure_audit_key) and unwrapped here on demand, cached per
process for at most 15 minutes. Shredding a month (destroying its wrapped private keys) makes that month's payloads
unreadable while the chain still verifies.

Retention (R-61.5): `detach_month` anchors every chain's range in a past month, then `audit_detach_month` writes the
partition_detach checkpoints with the anchor reference and detaches that month's partitions; verification starts at
the checkpoint.

Tombstone mirror: deletion_tombstones rows are copied to the tombstone bucket (outside the backup set) and marked
mirrored; `replay_tombstones` re-applies them after any restore, before traffic is accepted.

Inclusion proofs (Property 34): `inclusion_proof` returns the sibling path from one chain head's leaf to the root and
`verify_inclusion` recomputes it, so a viewer can check their own chain head against an anchor without seeing any
other chain. `AnchorReader` serves this per role (task 19.5): a Super Admin may check every chain of their
organization, an admin or member only their workspace chain; only sibling hashes leave the service.

Store (task 19.5). Settings (names only; `anchor_config_from_env`):
  AUDIT_ANCHOR_STORE           local (default outside staging/production): SeaweedFS at OBJECT_STORE_ENDPOINT,
                               bucket created on start with Object Lock enabled when the server supports it;
                               aws: S3 through the AWS SDK credential chain (bucket from infra/aws, never created);
                               off: no anchoring
  AUDIT_ANCHOR_BUCKET          bucket name (local default `lmqa-audit-anchor`; required for aws)
  AUDIT_ANCHOR_LOCK_MODE       COMPLIANCE (default) | GOVERNANCE | off; production must be COMPLIANCE
  AUDIT_ANCHOR_RETENTION_DAYS  per-object retention (default 2190, the six-year baseline of R-61.7)
Outside production, a bucket or server without Object Lock is logged and anchors are written without a retention
lock (they are still verified); in production that is an error. Keys are not involved: anchors hold hashes only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

from lmqa_keys.keyring import audit_key_context
from lmqa_keys.providers import KeyProvider
from lmqa_models.envfile import is_placeholder, merged_env
from lmqa_models.principal import Principal
from lmqa_security.sealing import unseal

log = logging.getLogger("audit.anchor")

PRIVATE_KEY_TTL = 900.0
DEFAULT_ANCHOR_BUCKET = "lmqa-audit-anchor"
DEFAULT_RETENTION_DAYS = 2190
LOCK_MODES = ("COMPLIANCE", "GOVERNANCE")
CATCH_UP_HOURS = 24
# S3 error codes meaning "this bucket or server cannot lock objects" (SeaweedFS without Object Lock, a bucket created
# without it). Anything else (access denied, network) is a real failure.
_LOCK_UNSUPPORTED = {
    "InvalidRequest",
    "InvalidArgument",
    "InvalidBucketState",
    "NotImplemented",
    "ObjectLockConfigurationNotFoundError",
    "MethodNotAllowed",
}
_NOT_FOUND = {"404", "NoSuchBucket", "NotFound"}
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _pair(a: str, b: str) -> str:
    return hashlib.sha256(bytes.fromhex(a) + bytes.fromhex(b)).hexdigest()


def _next_level(level: list[str]) -> list[str]:
    return [
        _pair(level[i], level[i + 1]) if i + 1 < len(level) else level[i]
        for i in range(0, len(level), 2)
    ]


def merkle_root(leaves: list[str]) -> str:
    """SHA-256 Merkle root over hex leaves, sorted for determinism; odd nodes are promoted unchanged."""
    level = sorted(leaves) or [hashlib.sha256(b"").hexdigest()]
    while len(level) > 1:
        level = _next_level(level)
    return level[0]


def inclusion_proof(leaves: list[str], leaf: str) -> list[dict[str, str]]:
    """The sibling path from `leaf` to `merkle_root(leaves)`: each step names the sibling hash and its side. A node
    promoted without a sibling adds no step. Raises ValueError when `leaf` is not one of `leaves`."""
    level = sorted(leaves)
    idx = level.index(leaf)
    path: list[dict[str, str]] = []
    while len(level) > 1:
        sib = idx ^ 1
        if sib < len(level):
            path.append({"side": "left" if sib < idx else "right", "hash": level[sib]})
        level = _next_level(level)
        idx //= 2
    return path


def verify_inclusion(leaf: str, proof: Iterable[Mapping[str, str]], root: str) -> bool:
    """Recompute the root from `leaf` and its sibling path; False on any malformed step."""
    if not _HEX64.fullmatch(leaf) or not _HEX64.fullmatch(root):
        return False
    node = leaf
    for step in proof:
        side, sib = step.get("side"), step.get("hash", "")
        if not _HEX64.fullmatch(sib) or side not in {"left", "right"}:
            return False
        node = _pair(sib, node) if side == "left" else _pair(node, sib)
    return node == root


@dataclass(frozen=True)
class AnchorLock:
    """Object Lock settings for anchor objects. `mode` None writes without a retention lock; `required` (production)
    refuses to fall back when the bucket cannot lock."""

    mode: str | None = "COMPLIANCE"
    retention_days: int = DEFAULT_RETENTION_DAYS
    required: bool = False

    def put_args(self, now: datetime | None = None) -> dict[str, Any]:
        if self.mode is None:
            return {}
        until = (now or datetime.now(UTC)) + timedelta(days=self.retention_days)
        return {"ObjectLockMode": self.mode, "ObjectLockRetainUntilDate": until}


@dataclass(frozen=True)
class AnchorStoreConfig:
    store: str  # local | aws
    bucket: str
    lock: AnchorLock
    region: str = "us-east-1"
    endpoint: str | None = None
    access_key: str | None = field(default=None, repr=False)
    secret_key: str | None = field(default=None, repr=False)

    @property
    def creates_bucket(self) -> bool:
        return self.store == "local"


class AnchorConfigError(RuntimeError):
    """A missing or invalid anchor setting. The message names the setting, never its value."""


def _setting(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    value = value.strip() if value else value
    return None if not value or is_placeholder(value) else value


def anchor_config_from_env(env: Mapping[str, str] | None = None) -> AnchorStoreConfig | None:
    """The anchor store from settings (module docstring), or None when anchoring is off."""
    env = merged_env() if env is None else env
    app_env = (_setting(env, "APP_ENV") or "local").lower()
    production = app_env == "production"
    store = (
        _setting(env, "AUDIT_ANCHOR_STORE")
        or ("aws" if app_env in {"staging", "production"} else "local")
    ).lower()
    if store == "off":
        return None
    if store not in {"local", "aws"}:
        raise AnchorConfigError("AUDIT_ANCHOR_STORE must be local, aws or off")
    raw_mode = (_setting(env, "AUDIT_ANCHOR_LOCK_MODE") or "COMPLIANCE").upper()
    mode = None if raw_mode == "OFF" else raw_mode
    if mode is not None and mode not in LOCK_MODES:
        raise AnchorConfigError("AUDIT_ANCHOR_LOCK_MODE must be COMPLIANCE, GOVERNANCE or off")
    if production and mode != "COMPLIANCE":
        raise AnchorConfigError("AUDIT_ANCHOR_LOCK_MODE must be COMPLIANCE in production")
    try:
        days = int(_setting(env, "AUDIT_ANCHOR_RETENTION_DAYS") or DEFAULT_RETENTION_DAYS)
    except ValueError as exc:
        raise AnchorConfigError(
            "AUDIT_ANCHOR_RETENTION_DAYS must be a whole number of days"
        ) from exc
    if days < 1:
        raise AnchorConfigError("AUDIT_ANCHOR_RETENTION_DAYS must be at least 1")
    lock = AnchorLock(mode, days, required=production)
    bucket = _setting(env, "AUDIT_ANCHOR_BUCKET")
    if store == "aws":
        if not bucket:
            raise AnchorConfigError("AUDIT_ANCHOR_BUCKET is required with AUDIT_ANCHOR_STORE=aws")
        return AnchorStoreConfig(
            "aws", bucket, lock, region=_setting(env, "AWS_REGION") or "us-east-1"
        )
    from lmqa_models.infra import load_infra_settings

    infra = load_infra_settings(dict(env))
    # SeaweedFS knows the admin and ingestion identities only (tools/infra_config.py); the ingestion one is confined
    # to the documents bucket, so the local anchor store uses the setup identity.
    access, secret = infra.object_store_credentials("admin")
    return AnchorStoreConfig(
        "local",
        bucket or DEFAULT_ANCHOR_BUCKET,
        lock,
        region=infra.object_store_region,
        endpoint=infra.object_store_endpoint,
        access_key=access,
        secret_key=secret,
    )


def anchor_client(cfg: AnchorStoreConfig) -> Any:
    """An S3 client for the anchor store through lmqa_objectstore (SeaweedFS locally, the SDK chain on AWS)."""
    from lmqa_objectstore.s3 import s3_client

    return s3_client(
        endpoint=cfg.endpoint,
        access_key=cfg.access_key,
        secret_key=cfg.secret_key,
        region=cfg.region,
    )


@dataclass
class AnchorResult:
    period_start: datetime
    root: str
    leaves: int
    object_key: str
    locked: bool = False


class Anchorer:
    def __init__(
        self, conn_factory: Any, s3: Any, bucket: str, lock: AnchorLock | None = None
    ) -> None:
        self._conn = conn_factory
        self._s3 = s3
        self._bucket = bucket
        self._lock = lock or AnchorLock(None)
        self._lock_on = self._lock.mode is not None

    @property
    def locking(self) -> bool:
        """Whether anchors are currently written with an Object Lock retention."""
        return self._lock_on

    @property
    def store(self) -> tuple[Any, str]:
        """The anchor store client and bucket (partition-detach checkpoints are anchored there too)."""
        return self._s3, self._bucket

    def _lock_unsupported(self, why: str) -> None:
        if self._lock.required:
            raise RuntimeError(f"the anchor bucket cannot apply Object Lock ({why})")
        if self._lock_on:
            log.warning(
                "anchor bucket %s: Object Lock unavailable (%s); anchors are written without a retention lock",
                self._bucket,
                why,
            )
        self._lock_on = False

    def ensure_bucket(self, *, create: bool) -> bool:
        """Check the bucket (creating it with Object Lock enabled when `create`, i.e. SeaweedFS locally) and report
        whether Object Lock is available. A missing lock capability is logged, never raised, outside production."""
        try:
            self._s3.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            if _code(exc) not in _NOT_FOUND or not create:
                raise
            try:
                self._s3.create_bucket(Bucket=self._bucket, ObjectLockEnabledForBucket=True)
            except ClientError as lock_exc:
                if _code(lock_exc) not in _LOCK_UNSUPPORTED:
                    raise
                self._s3.create_bucket(Bucket=self._bucket)
                self._lock_unsupported(f"bucket created without it: {_code(lock_exc)}")
                return False
            log.info("anchor bucket %s created", self._bucket)
        if self._lock.mode is None:
            return False
        try:
            conf = self._s3.get_object_lock_configuration(Bucket=self._bucket)
        except ClientError as exc:
            if _code(exc) not in _LOCK_UNSUPPORTED | _NOT_FOUND:
                raise
            self._lock_unsupported(_code(exc))
            return False
        enabled = conf.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") == "Enabled"
        if not enabled:
            self._lock_unsupported("not enabled on the bucket")
        return enabled

    def _put(self, key: str, body: bytes) -> dict[str, Any]:
        args: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": body,
            "ContentType": "application/json",
            "ChecksumSHA256": _b64sha(body),
        }
        if self._lock_on:
            try:
                return self._s3.put_object(**args, **self._lock.put_args())
            except ClientError as exc:
                if _code(exc) not in _LOCK_UNSUPPORTED:
                    raise
                self._lock_unsupported(_code(exc))
        return self._s3.put_object(**args)

    def anchor(self, period_end: datetime | None = None) -> AnchorResult | None:
        end = (period_end or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(hours=1)
        with self._conn() as conn:
            if conn.execute(
                "select 1 from audit_anchors where period_start = %s", [start]
            ).fetchone():
                return None
            leaves_rows = conn.execute(
                "select chain_id, org_id, seq, hash from audit_anchor_leaves(%s)", [end]
            ).fetchall()
            leaves = [_leaf(r["chain_id"], r["seq"], r["hash"]) for r in leaves_rows]
            root = merkle_root(leaves)
            key = f"anchors/{start:%Y/%m/%d/%H}.json"
            body = json.dumps(
                {
                    "period_start": start.isoformat(),
                    "period_end": end.isoformat(),
                    "root": root,
                    "leaves": [
                        {
                            "chain_id": str(r["chain_id"]),
                            "org_id": str(r["org_id"]),
                            "seq": r["seq"],
                            "hash": r["hash"],
                        }
                        for r in leaves_rows
                    ],
                },
                sort_keys=True,
            ).encode()
            out = self._put(key, body)
            conn.execute(
                "insert into audit_anchors (period_start, period_end, merkle_root, leaf_count, object_key,"
                " object_version) values (%s, %s, %s, %s, %s, %s)",
                [start, end, root, len(leaves), key, out.get("VersionId")],
            )
            for r in leaves_rows:
                conn.execute(
                    "select audit_checkpoint(%s, %s, 'hourly', %s)", [r["chain_id"], r["seq"], key]
                )
        return AnchorResult(start, root, len(leaves), key, self._lock_on)

    def anchor_due(
        self, now: datetime | None = None, max_hours: int = CATCH_UP_HOURS
    ) -> list[AnchorResult]:
        """Anchor every complete hour not yet anchored, oldest first, at most `max_hours` back (a worker that was
        down catches up; events are immutable, so a late anchor of a past hour has the same root)."""
        end = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
        with self._conn() as conn:
            row = conn.execute("select max(period_end) as last from audit_anchors").fetchone()
        last = row["last"] if row else None
        first = end - timedelta(hours=max_hours - 1)
        if last is not None and last + timedelta(hours=1) > first:
            first = last + timedelta(hours=1)
        out: list[AnchorResult] = []
        at = first
        while at <= end:
            res = self.anchor(at)
            if res is not None:
                out.append(res)
            at += timedelta(hours=1)
        return out

    def _object(self, row: Mapping[str, Any]) -> dict[str, Any]:
        args = {"Bucket": self._bucket, "Key": row["object_key"]}
        if row["object_version"]:
            args["VersionId"] = row["object_version"]
        return json.loads(self._s3.get_object(**args)["Body"].read())

    @staticmethod
    def _root_ok(obj: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
        leaves = [_leaf(x["chain_id"], x["seq"], x["hash"]) for x in obj["leaves"]]
        return merkle_root(leaves) == obj["root"] == row["merkle_root"]

    def verify(self, period_start: datetime) -> bool:
        """The stored object, the recorded root and the current chain heads at that time must all agree."""
        with self._conn() as conn:
            row = conn.execute(
                "select * from audit_anchors where period_start = %s", [period_start]
            ).fetchone()
            if not row:
                return False
            obj = self._object(row)
            if not self._root_ok(obj, row):
                return False
            for x in obj["leaves"]:
                ev = conn.execute(
                    "select hash from audit_events where chain_id = %s and seq = %s",
                    [x["chain_id"], x["seq"]],
                ).fetchone()
                if ev is not None and ev["hash"] != x["hash"]:
                    return False  # an event that was anchored has changed
        return True

    def verify_recent(self, limit: int = 1) -> list[tuple[datetime, bool]]:
        """The scheduled verification (R-61.3): re-check the newest `limit` anchors end to end."""
        with self._conn() as conn:
            rows = conn.execute(
                "select period_start from audit_anchors order by period_start desc limit %s",
                [limit],
            ).fetchall()
        return [(r["period_start"], self.verify(r["period_start"])) for r in rows]


class AnchorReader:
    """Role-scoped anchor reads (blueprint 13.5, 15.9 `anchors`). `conn_factory()` opens a connection as the
    caller (`Database.as_service("audit", principal)`). Only hashes of in-scope chains and sibling hashes are
    returned; other organizations' chain IDs never leave the service."""

    def __init__(self, conn_factory: Any, s3: Any, bucket: str) -> None:
        self._conn = conn_factory
        self._anchorer = Anchorer(conn_factory, s3, bucket)

    @staticmethod
    def _chains(conn: Any, p: Principal, chain_id: str | None) -> list[str]:
        m = p.membership
        assert m is not None
        sql = "select id from audit_chains where org_id = %s"
        args: list[Any] = [m.org_id]
        if m.role != "super_admin":
            sql += " and workspace_id = %s"
            args.append(m.workspace_id)
        if chain_id is not None:
            sql += " and id = %s::uuid"
            args.append(chain_id)
        return [str(r["id"]) for r in conn.execute(sql + " order by id", args).fetchall()]

    def list(self, limit: int = 24) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "select id, period_start, period_end, merkle_root, leaf_count, created_at from audit_anchors"
                " order by period_start desc limit %s",
                [min(max(limit, 1), 500)],
            ).fetchall()
        return [
            {
                "id": r["id"],
                "period_start": r["period_start"].isoformat(),
                "period_end": r["period_end"].isoformat(),
                "root": r["merkle_root"],
                "leaf_count": r["leaf_count"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]

    def proofs(
        self, p: Principal, anchor_id: int, chain_id: str | None = None
    ) -> dict[str, Any] | None:
        """The anchor's root check plus, for every in-scope chain it covers, the inclusion proof and whether the
        anchored event is unchanged. None when the anchor or the requested chain is not visible."""
        with self._conn() as conn:
            row = conn.execute("select * from audit_anchors where id = %s", [anchor_id]).fetchone()
            if row is None:
                return None
            chains = set(self._chains(conn, p, chain_id))
            if chain_id is not None and not chains:
                return None
            obj = self._anchorer._object(row)
            leaves = [_leaf(x["chain_id"], x["seq"], x["hash"]) for x in obj["leaves"]]
            out = []
            for x, leaf in zip(obj["leaves"], leaves, strict=True):
                if x["chain_id"] not in chains:
                    continue
                proof = inclusion_proof(leaves, leaf)
                ev = conn.execute(
                    "select hash from audit_events where chain_id = %s and seq = %s",
                    [x["chain_id"], x["seq"]],
                ).fetchone()
                out.append(
                    {
                        "chain_id": x["chain_id"],
                        "seq": x["seq"],
                        "head_hash": x["hash"],
                        "leaf": leaf,
                        "proof": proof,
                        "included": verify_inclusion(leaf, proof, row["merkle_root"]),
                        # A detached partition no longer holds the event: its checkpoint vouches for it.
                        "unchanged": ev is None or ev["hash"] == x["hash"],
                    }
                )
        root_ok = Anchorer._root_ok(obj, row)
        return {
            "anchor_id": row["id"],
            "period_start": row["period_start"].isoformat(),
            "period_end": row["period_end"].isoformat(),
            "root": row["merkle_root"],
            "root_ok": root_ok,
            "ok": root_ok and all(c["included"] and c["unchanged"] for c in out),
            "chains": out,
        }


def _leaf(chain_id: Any, seq: Any, hash_: str) -> str:
    return hashlib.sha256(f"{chain_id}|{seq}|{hash_}".encode()).hexdigest()


def ensure_partitions(conn_factory: Any, months: int = 3) -> int:
    """Create this month's and the next months' audit partitions (audit_append fails closed without one)."""
    with conn_factory() as conn:
        row = conn.execute("select audit_ensure_partitions(null, %s) as n", [months]).fetchone()
    return int(row["n"]) if row else 0


def detach_expired(conn_factory: Any, s3: Any, bucket: str, months: int, today: date) -> int:
    """R-61.5 retention job: detach every audit month older than `months` whose payload keys are all shredded
    (`app_audit_retention_shred` ran past every organization's retention, and no legal hold kept a key). Each detach
    anchors its checkpoint first (`detach_month`). Returns the checkpoints written; 0 when `months` is 0 (off)."""
    if months <= 0:
        return 0
    index = today.year * 12 + today.month - 1 - months
    cutoff = date(index // 12, index % 12 + 1, 1)
    with conn_factory() as conn:
        rows = conn.execute(
            "select c.relname from pg_inherits i join pg_class c on c.oid = i.inhrelid"
            " where i.inhparent = 'audit_events'::regclass"
        ).fetchall()
        attached = sorted(
            date(int(m.group(1)), int(m.group(2)), 1)
            for r in rows
            if (m := re.search(r"_(\d{4})_(\d{2})$", str(r["relname"])))
        )
        expired = [
            m
            for m in attached
            if m < cutoff
            and not conn.execute(
                "select 1 from audit_keys where month = %s and state <> 'destroyed' limit 1", [m]
            ).fetchone()
        ]
    return sum(detach_month(conn_factory, s3, bucket, m) for m in expired)


def detach_month(conn_factory: Any, s3: Any, bucket: str, month: date) -> int:
    """Retention detach of one past month (R-61.5): anchor every chain's range in the month to the Object Lock
    bucket first, then write the checkpoints with that reference and detach the partitions. Returns the number of
    checkpoints written."""
    with conn_factory() as conn:
        heads = conn.execute(
            "select chain_id, org_id, workspace_id, first_seq, last_seq, last_hash, range_start, range_end"
            " from audit_month_heads(%s)",
            [month],
        ).fetchall()
        body = json.dumps(
            {
                "kind": "partition_detach",
                "month": month.isoformat(),
                "root": merkle_root(
                    [_leaf(h["chain_id"], h["last_seq"], h["last_hash"]) for h in heads]
                ),
                "checkpoints": [
                    {k: (str(v) if v is not None else None) for k, v in dict(h).items()}
                    for h in heads
                ],
            },
            sort_keys=True,
        ).encode()
        key = f"checkpoints/{month:%Y/%m}.json"
        out = s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            ChecksumSHA256=_b64sha(body),
        )
        ref = f"{key}@{out.get('VersionId')}" if out.get("VersionId") else key
        row = conn.execute("select audit_detach_month(%s, %s) as n", [month, ref]).fetchone()
    return int(row["n"]) if row else 0


def _b64sha(body: bytes) -> str:
    import base64

    return base64.b64encode(hashlib.sha256(body).digest()).decode()


class PayloadReader:
    """Opens sealed payloads for the views each role may see (13.5). Only the audit service constructs this."""

    def __init__(self, provider: KeyProvider) -> None:
        self._provider = provider
        self._keys: dict[int, tuple[float, bytes]] = {}

    def _private_key(self, conn: Any, key_id: int) -> bytes | None:
        hit = self._keys.get(key_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        row = conn.execute(
            "select k.org_id, k.workspace_id, k.month, k.wrapped_private_key, k.state, o.key_ref from audit_keys k"
            " join org_keys o on o.org_id = k.org_id and o.key_version = k.wrapped_by where k.id = %s",
            [key_id],
        ).fetchone()
        if not row or row["state"] == "destroyed" or not row["wrapped_private_key"]:
            return None  # shredded month: the payload is gone, the chain still verifies
        ws = str(row["workspace_id"]) if row["workspace_id"] else None
        key = self._provider.unwrap(
            row["key_ref"],
            bytes(row["wrapped_private_key"]),
            audit_key_context(str(row["org_id"]), ws, row["month"]),
        )
        self._keys[key_id] = (time.monotonic() + PRIVATE_KEY_TTL, key)
        return key

    def payload(self, conn: Any, event: dict[str, Any]) -> dict[str, Any] | None:
        """The event's opened content: {} when it has none, None when its month is shredded."""
        if event.get("payload_ct_sha256") is None:
            return {}
        row = conn.execute(
            "select p.ciphertext, k.month from audit_payloads p join audit_keys k on k.id = p.key_id"
            " where p.event_id = %s and p.created_at = %s",
            [event["id"], event["created_at"]],
        ).fetchone()
        if row is None:
            return None
        key = self._private_key(conn, int(event["payload_key_id"]))
        if key is None:
            return None
        return unseal(
            bytes(row["ciphertext"]),
            key,
            org_id=str(event["org_id"]),
            workspace_id=str(event["workspace_id"]) if event.get("workspace_id") else None,
            month=row["month"],
            action=event["action"],
        )

    @staticmethod
    def shred_month(conn: Any, org_id: str, month: date) -> None:
        conn.execute(
            "update audit_keys set wrapped_private_key = null, state = 'destroyed' where org_id = %s and month = %s",
            [org_id, month],
        )
        conn.execute(
            "insert into deletion_tombstones (org_id, scope, target_id) values (%s, 'audit_month', %s)",
            [org_id, month.isoformat()],
        )


def mirror_tombstones(conn_factory: Any, s3: Any, bucket: str, limit: int = 500) -> int:
    """Copy new ledger rows to the tombstone bucket (outside the backup set, R-58.4) and mark them mirrored. The
    audit role reads and marks them only through the definer functions in db/policies/45_retention.sql."""
    with conn_factory() as conn:
        rows = conn.execute("select * from app_tombstones_unmirrored(%s)", [limit]).fetchall()
        for r in rows:
            body = json.dumps(
                {k: (str(v) if v is not None else None) for k, v in dict(r).items()}
            ).encode()
            s3.put_object(
                Bucket=bucket,
                Key=f"tombstones/{r['org_id']}/{r['id']}.json",
                Body=body,
                ChecksumSHA256=_b64sha(body),
            )
            conn.execute("select app_tombstone_mirrored(%s)", [r["id"]])
    return len(rows)


def _key_refs(value: Any) -> list[str]:
    """`key_refs` as mirrored: a JSON list, or the str() of a PostgreSQL array (`['1']` / `{1}`)."""
    if isinstance(value, list):
        return [str(v) for v in value]
    text = str(value or "").strip("[]{} ")
    return [p.strip().strip("'\"") for p in text.split(",") if p.strip().strip("'\"")]


def replay_tombstones(conn_factory: Any, s3: Any, bucket: str, org_id: str) -> int:
    """After a restore: re-shred every key the ledger says was destroyed, before accepting traffic (12.9, R-58.5).

    Runs on the restore operator's connection to the restored database (no runtime role may re-shred from a ledger
    entry). Scopes: `document` (key overwritten, the document moved to `deleting` so the outbox purges its vectors),
    `workspace` and `organization` (the ledger row is re-imported first so the KeyGuard triggers of 0024 and 0028
    accept the change), `audit_month` (the listed audit key ids, or the whole month when none are listed)."""
    n = 0
    paginator = s3.get_paginator("list_objects_v2")
    with conn_factory() as conn:
        for page in paginator.paginate(Bucket=bucket, Prefix=f"tombstones/{org_id}/"):
            for obj in page.get("Contents", []):
                t = json.loads(s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read())
                if t["scope"] == "document":
                    n += conn.execute(
                        "update doc_keys set wrapped_key = '\\x00'::bytea, state = 'destroyed',"
                        " destroyed_at = coalesce(destroyed_at, now()) where document_id = %s"
                        " and state <> 'destroyed'",
                        [t["target_id"]],
                    ).rowcount
                    conn.execute(
                        "update documents set lifecycle = 'deleting' where id = %s"
                        " and lifecycle in ('indexed', 'failed', 'held', 'quarantined')",
                        [t["target_id"]],
                    )
                elif t["scope"] in ("workspace", "organization"):
                    # Re-import the ledger row first: the KeyGuard triggers allow `destroyed` on a tombstone.
                    conn.execute(
                        "insert into deletion_tombstones (org_id, workspace_id, scope, target_id, mirrored_at)"
                        " select %s, %s, %s, %s, now() where not exists (select 1 from"
                        " deletion_tombstones where scope = %s and target_id = %s)",
                        [
                            t["org_id"],
                            t["target_id"] if t["scope"] == "workspace" else None,
                            t["scope"],
                            t["target_id"],
                            t["scope"],
                            t["target_id"],
                        ],
                    )
                    if t["scope"] == "workspace":
                        n += conn.execute(
                            "update workspace_keys set wrapped_key = '\\x00'::bytea, escrow_wrapped = null,"
                            " state = 'destroyed' where workspace_id = %s and state <> 'destroyed'",
                            [t["target_id"]],
                        ).rowcount
                    else:
                        n += conn.execute(
                            "update org_keys set state = 'destroyed', deletion_protection = false"
                            " where org_id = %s and state <> 'destroyed'",
                            [t["target_id"]],
                        ).rowcount
                elif t["scope"] == "audit_month":
                    ids = _key_refs(t.get("key_refs"))
                    if ids:
                        n += conn.execute(
                            "update audit_keys set wrapped_private_key = null, state = 'destroyed'"
                            " where org_id = %s and id = any(%s::bigint[]) and state <> 'destroyed'",
                            [t["org_id"], ids],
                        ).rowcount
                    else:
                        n += conn.execute(
                            "update audit_keys set wrapped_private_key = null, state = 'destroyed'"
                            " where org_id = %s and month = %s and state <> 'destroyed'",
                            [t["org_id"], t["target_id"]],
                        ).rowcount
    return n
