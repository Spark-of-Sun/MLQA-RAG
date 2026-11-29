"""Scoped answer cache (R-37; blueprint 10.7, 11.4 step 4, D12, G6.5). Behind the `answer_cache` flag, off.

Generation owns the cache and consults it only after retrieval has written the ledger and generation has read it
back under the caller's RLS (R-37.1). An entry holds the model's draft, never a released result: the gateway runs
the citation validator and the V3 hash re-read on a cached draft exactly as on a fresh one (R-37.3), so the cache
saves the model call and nothing else.

Bucket = SHA-256 over org, workspace, the caller's scope (`scope_hash`, `scope_version`, `principal_version`), the
ledger's chunk set (alias -> chunk ID, content hash, document, title, section, pages, in rank order), the prompt
version digest, the model chain and the other prompt inputs (budget, earlier turns, standalone question, note)
(R-37.2). A scope change moves `scope_hash`/`scope_version` (database triggers) or `principal_version`; a document
change moves the chunk set (a changed chunk has another hash, a removed or hidden one leaves the ledger). The old
entry is then unreachable and expires within the hour. A membership whose `scope_hash` was never computed ('')
gets a bucket of its own user, so an unknown scope is never shared.

Near-duplicate matching happens only inside one bucket: the question is reduced to a canonical form (Unicode NFKC,
case, punctuation, whitespace and the filler words in `FILLER`); two questions with the same canonical form share
the entry. Similarity by embedding or word overlap is not used: "is the landlord liable" and "is the tenant liable"
are close by both measures and are different questions.

Values are AES-256-GCM under the workspace's daily cache key (`KeyRing.cache_key`, version YYYYMMDD) with
associated data naming the Valkey key, so Valkey never holds plaintext and an entry moved to another key, workspace
or day does not open (R-37.4). Entries live at most `TTL_SECONDS` (Valkey expiry, re-checked on read). Medical and
`both` organizations are off unless listed in `ANSWER_CACHE_MEDICAL_ORGS` (R-37.5). Any Valkey or key error means a
normal model call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import valkey
from valkey.exceptions import ValkeyError

from lmqa_keys import FieldCipher
from lmqa_keys.envelope import Binding, DecryptionError, decrypt_value, encrypt_value
from lmqa_models.contracts import feature_enabled
from lmqa_models.envfile import merged_env
from lmqa_models.infra import InfraConfigError, load_infra_settings
from lmqa_models.principal import Principal
from lmqa_models.rag import Source

log = logging.getLogger(__name__)

FEATURE = "answer_cache"
FORMAT = "lmqa-answer-cache/1"
PREFIX = "cache:"  # the `generation` Valkey ACL user holds `~cache:*` (tools/infra_config.py)
TTL_SECONDS = 3600  # R-37.4: at most one hour
MEDICAL_KINDS = frozenset({"medical", "both"})
FILLER = frozenset({"a", "an", "the", "please", "kindly"})
_WORD = re.compile(r"[^\W_]+(?:[.,/:-][^\W_]+)*|§")
_ERRORS = (ValkeyError, OSError)


@dataclass(frozen=True)
class CacheScope:
    """The caller's scope as the cache sees it, from the principal resolved from the database on this request."""

    org_id: str
    org_kind: str
    workspace_id: str
    partition: str  # scope_hash, or the user's own bucket while no scope hash was ever computed
    scope_version: int
    principal_version: int

    @classmethod
    def of(cls, p: Principal) -> CacheScope | None:
        m = p.membership
        if m is None or not m.active or not m.workspace_id:
            return None
        return cls(
            org_id=m.org_id,
            org_kind=m.org_kind,
            workspace_id=m.workspace_id,
            partition=m.scope_hash or f"user:{p.user_id}:{m.role}",
            scope_version=m.scope_version,
            principal_version=m.principal_version,
        )

    def parts(self) -> list[str]:
        return [
            self.org_id,
            self.workspace_id,
            self.partition,
            str(self.scope_version),
            str(self.principal_version),
        ]


@dataclass(frozen=True)
class CacheTicket:
    """One request's right to use the cache: its scope and today's workspace cache key."""

    scope: CacheScope
    key_version: int
    key: bytes = field(repr=False)


def _digest(items: Any) -> str:
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode()).hexdigest()


def canonical_question(question: str) -> str:
    """The near-duplicate form: NFKC, case-folded, punctuation and filler words removed. Numbers, `§` and
    negations stay, so "dose 5 mg" and "dose 50 mg", or "may" and "may not", never meet."""
    words = _WORD.findall(unicodedata.normalize("NFKC", question).casefold())
    return " ".join(w for w in words if w not in FILLER)


def chunk_set_hash(sources: Sequence[Source]) -> str:
    """Everything of the ledger that reaches the prompt, in rank order: the aliases a cached draft cites must name
    the same chunks with the same content."""
    return _digest(
        [
            [
                s.alias,
                s.chunk_id,
                s.sha256,
                s.document_id,
                s.document_title,
                s.section or "",
                s.pages(),
            ]
            for s in sources
        ]
    )


def bucket_key(
    scope: CacheScope,
    *,
    sources: Sequence[Source],
    prompt_sha256: str,
    model: str,
    context: Sequence[str] = (),
) -> str:
    return _digest(
        [FORMAT, *scope.parts(), chunk_set_hash(sources), prompt_sha256, model, *context]
    )


def _client_from_env() -> valkey.Valkey | None:
    try:
        infra = load_infra_settings()
        return valkey.Valkey.from_url(  # pyright: ignore[reportUnknownMemberType]  # valkey leaves **kwargs untyped
            infra.valkey_url,
            username="generation",
            password=infra.valkey_password("generation"),
            socket_timeout=1,
        )
    except InfraConfigError as exc:
        log.warning("answer cache off: %s", exc)
        return None


@dataclass
class AnswerCache:
    client: valkey.Valkey | None
    medical_opt_in: frozenset[str] = frozenset()  # organization IDs (R-37.5)
    ttl: int = TTL_SECONDS
    prefix: str = PREFIX
    clock: Callable[[], float] = time.time

    @classmethod
    def from_env(cls) -> AnswerCache:
        """Off (no client) unless the `answer_cache` flag is on."""
        if not feature_enabled(FEATURE):
            return cls(None)
        env = merged_env()
        orgs = frozenset(
            o.strip() for o in env.get("ANSWER_CACHE_MEDICAL_ORGS", "").split(",") if o.strip()
        )
        return cls(_client_from_env(), medical_opt_in=orgs)

    def enabled(self, scope: CacheScope) -> bool:
        if self.client is None:
            return False
        return scope.org_kind not in MEDICAL_KINDS or scope.org_id in self.medical_opt_in

    def ticket(self, conn: Any, keys: FieldCipher, p: Principal) -> CacheTicket | None:
        """Call inside the caller's scoped transaction (the cache key is read under RLS). None: no cache."""
        scope = CacheScope.of(p)
        if scope is None or not self.enabled(scope):
            return None
        day = datetime.fromtimestamp(self.clock(), UTC).date()
        try:
            version, key = keys.ring.cache_key(conn, scope.org_id, scope.workspace_id, day)
        except Exception:  # an optimization: any key problem means a normal model call
            log.warning("answer cache key unavailable; continuing without the cache", exc_info=True)
            return None
        return CacheTicket(scope, version, key)

    def entry_key(self, ticket: CacheTicket, bucket: str, question: str) -> str:
        q = hashlib.sha256(canonical_question(question).encode()).hexdigest()
        return f"{self.prefix}{ticket.scope.workspace_id}:{bucket}:{q}"

    def _binding(self, ticket: CacheTicket, key: str) -> Binding:
        s = ticket.scope
        return Binding(s.org_id, s.workspace_id, key, ticket.key_version, "answer_cache")

    def get(self, ticket: CacheTicket, key: str, question: str) -> dict[str, Any] | None:
        if self.client is None:
            return None
        try:
            blob = self.client.get(key)
        except _ERRORS:
            return None
        if not isinstance(blob, bytes):
            return None
        try:
            entry = json.loads(decrypt_value(ticket.key, blob, self._binding(ticket, key)))
        except DecryptionError, ValueError:
            return None  # yesterday's key, or not ours: expired with it
        if (
            entry.get("v") != FORMAT
            or entry.get("q") != canonical_question(question)
            or self.clock() - float(entry.get("at", 0)) > self.ttl
        ):
            return None
        return entry

    def put(self, ticket: CacheTicket, key: str, question: str, value: dict[str, Any]) -> None:
        if self.client is None:
            return
        entry = {**value, "v": FORMAT, "q": canonical_question(question), "at": self.clock()}
        blob = encrypt_value(
            ticket.key,
            ticket.key_version,
            json.dumps(entry).encode(),
            self._binding(ticket, key),
        )
        try:
            self.client.set(key, blob, ex=self.ttl)
        except _ERRORS:
            log.warning("answer cache write failed", exc_info=True)

    def invalidate_workspace(self, workspace_id: str) -> int:
        """Drop every entry of a workspace (key-based invalidation already makes stale entries unreachable)."""
        if self.client is None:
            return 0
        keys: Iterable[Any] = self.client.scan_iter(
            match=f"{self.prefix}{workspace_id}:*", count=500
        )
        return sum(int(self.client.delete(k)) for k in keys)  # pyright: ignore[reportArgumentType]
