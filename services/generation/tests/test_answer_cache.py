# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""Task 13.7: the scoped answer cache never serves an entry across scopes or after a document change (R-37).

Real Valkey through the `test` ACL user under a per-run `lmqa-test:` prefix; skipped when Valkey is not running.
Every scope here uses the same cache key on purpose, so only the bucket key keeps them apart.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterator
from dataclasses import replace

import pytest
import valkey
from valkey.exceptions import ValkeyError

from generation.cache import AnswerCache, CacheScope, CacheTicket, bucket_key
from lmqa_models.infra import InfraConfigError
from lmqa_models.rag import Source
from lmqa_testing import infra as probes

pytestmark = [pytest.mark.stage6, pytest.mark.integration]

TEXT = "Either party may terminate this Agreement upon thirty (30) days' prior written notice."
Q = "How can the agreement be terminated?"


@pytest.fixture
def cache() -> Iterator[AnswerCache]:
    try:
        c = probes.valkey_client("test")
        c.ping()
    except (InfraConfigError, ValkeyError, OSError) as exc:  # pragma: no cover - no Valkey running
        pytest.skip(f"Valkey unavailable: {exc}")
    prefix = f"lmqa-test:cache:{uuid.uuid4().hex[:8]}:"
    yield AnswerCache(c, prefix=prefix)
    for key in c.scan_iter(f"{prefix}*"):
        c.delete(key)
    c.close()


def _source(text: str = TEXT) -> Source:
    return Source(
        chunk_id="c1",
        document_id="d1",
        document_title="Services Agreement",
        section="9.2",
        page_start=4,
        page_end=4,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        token_count=20,
        score=0.9,
        alias="chunk_1",
    )


SCOPE = CacheScope("org", "legal", "ws", "f" * 64, 3, 7)
KEY = os.urandom(32)


def _lookup(
    cache: AnswerCache, scope: CacheScope, sources: list[Source], question: str = Q
) -> object:
    ticket = CacheTicket(scope, 20990101, KEY)
    bucket = bucket_key(scope, sources=sources, prompt_sha256="p", model="gemini:m")
    return cache.get(ticket, cache.entry_key(ticket, bucket, question), question)


def test_no_cross_scope_hit(cache: AnswerCache) -> None:
    ticket = CacheTicket(SCOPE, 20990101, KEY)
    bucket = bucket_key(SCOPE, sources=[_source()], prompt_sha256="p", model="gemini:m")
    cache.put(ticket, cache.entry_key(ticket, bucket, Q), Q, {"data": {"answerable": True}})

    assert _lookup(cache, SCOPE, [_source()]) is not None  # same scope, same ledger
    assert _lookup(cache, SCOPE, [_source()], "how can THE agreement be terminated") is not None
    for other in (
        replace(SCOPE, partition="e" * 64),  # other scope hash
        replace(SCOPE, scope_version=4),  # scope bumped
        replace(SCOPE, principal_version=8),  # membership changed
        replace(SCOPE, workspace_id="ws2"),  # other workspace
        replace(SCOPE, org_id="org2"),
    ):
        assert _lookup(cache, other, [_source()]) is None, other
    assert _lookup(cache, SCOPE, [_source(TEXT + " Amended.")]) is None  # document changed
    assert _lookup(cache, SCOPE, [_source()], "How can the agreement not be terminated?") is None
    assert not cache.enabled(replace(SCOPE, org_kind="medical"))  # R-37.5: medical off by default
    assert replace(cache, medical_opt_in=frozenset({"org"})).enabled(
        replace(SCOPE, org_kind="medical")
    )


def test_entry_bound_to_its_key_and_ttl(cache: AnswerCache) -> None:
    ticket = CacheTicket(SCOPE, 20990101, KEY)
    bucket = bucket_key(SCOPE, sources=[_source()], prompt_sha256="p", model="gemini:m")
    key = cache.entry_key(ticket, bucket, Q)
    cache.put(ticket, key, Q, {"data": {}})
    assert isinstance(cache.client, valkey.Valkey)
    moved = key.replace(":ws:", ":ws2:")
    cache.client.set(moved, cache.client.get(key) or b"")  # pyright: ignore[reportArgumentType]
    assert cache.get(replace(ticket, scope=replace(SCOPE, workspace_id="ws2")), moved, Q) is None
    assert cache.get(replace(ticket, key=os.urandom(32)), key, Q) is None  # another day's key
    late = replace(cache, clock=lambda: cache.clock() + 3601)
    assert late.get(ticket, key, Q) is None  # older than one hour
