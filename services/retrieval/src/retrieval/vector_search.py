"""Qdrant candidate search for retrieval (blueprint 10.5, 11.3, G5.1, G5.4, G5.8, G5.9, G5.12; R-35, R-44).

The scope comes from PostgreSQL (`app_vector_scope()`), never from token claims; if no filter can be built the
request is refused before anything is embedded or searched (`NoFilter`, mapped to 403 by the service, R-35.3). Each
phrasing is searched with dense and sparse vectors inside the scope filter; results are fused by weighted
reciprocal rank. Every candidate is then re-read under RLS (`cross_checked`), so the vector store narrows search
but never decides access: an ID PostgreSQL refuses is dropped and counted in `refused` (the mismatch metric, stale
index, G5.8, R-35.4). A tenant with more than 256 grants gets the workspace-and-visibility filter and the fetch
widens (`candidate_limits`) until enough candidates survive RLS or the cap is reached (R-35.6). Qdrant down is a
503 with no fallback scan (G5.12).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lmqa_db import Scope
from lmqa_models.errors import Unavailable
from lmqa_vectorstore.qdrant import (
    NoFilter,
    VectorReader,
    VectorScope,
    build_filter,
    candidate_limits,
)
from lmqa_vectorstore.search import SearchQuery
from lmqa_vectorstore.sparse import encode_query

RRF_K = 60

SparseEncoder = Callable[[str], tuple[list[int], list[float]]]


def scope_of(scope: Scope) -> VectorScope:
    """The caller's vector scope as PostgreSQL resolves it; `NoFilter` when there is none (no active workspace) or
    when `build_filter` cannot express it (inactive principal, a role without content access)."""
    row = scope.execute("select app_vector_scope() as s").fetchone()
    data: dict[str, Any] | None = row["s"] if row else None
    if not data:
        raise NoFilter("no vector scope for this principal")
    vscope = VectorScope(
        org_id=str(data["org_id"] or ""),
        workspace_id=str(data["workspace_id"] or ""),
        user_id=str(data["user_id"] or ""),
        role=str(data["role"] or ""),
        walled_matters=frozenset(str(m) for m in data["walled"]),
        grants=tuple((str(m), int(t)) for m, t in data["grants"]),
        emergency=tuple((str(m), int(t)) for m, t in data["emergency"]),
        break_glass=bool(data["break_glass"]),
    )
    build_filter(vscope)  # raises NoFilter before any search runs
    return vscope


def qdrant_candidates(  # noqa: PLR0913 - the search inputs
    reader: VectorReader,
    vscope: VectorScope,
    queries: list[SearchQuery],
    *,
    prefetch: int,
    cache_dir: Path | None = None,
    sparse: SparseEncoder | None = None,
) -> list[tuple[str, float]]:
    """Weighted RRF over every phrasing's fused dense + sparse search, `prefetch` candidates per phrasing."""
    build_filter(vscope)  # NoFilter here means nothing is encoded or searched
    encode: SparseEncoder = sparse or (lambda text: encode_query(text, cache_dir))
    scores: dict[str, float] = {}
    try:
        for q in queries:
            dense = next(iter(q.vectors.values()), None) if q.vectors else None
            for rank, (chunk_id, _) in enumerate(
                reader.hybrid(vscope, dense=dense, sparse=encode(q.text), limit=prefetch)
            ):
                scores[chunk_id] = scores.get(chunk_id, 0.0) + q.weight / (RRF_K + rank + 1)
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise Unavailable("Search is unavailable; no answer was released.") from exc
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


@dataclass
class CrossChecked:
    """Qdrant candidates after the RLS re-read."""

    fused: list[tuple[str, float]]  # everything Qdrant returned at the last fetch size, fused order
    visible: list[tuple[str, float]]  # the IDs PostgreSQL returned to the caller, fused order
    refused: list[tuple[str, float]] = field(
        default_factory=list[tuple[str, float]]
    )  # IDs RLS refused
    fetch_sizes: list[int] = field(default_factory=list[int])  # one entry per widening step


def cross_checked(  # noqa: PLR0913 - the search inputs plus the RLS re-read
    reader: VectorReader,
    vscope: VectorScope,
    queries: list[SearchQuery],
    *,
    prefetch: int,
    want: int,
    visible_ids: Callable[[list[str]], set[str]],
    cache_dir: Path | None = None,
    sparse: SparseEncoder | None = None,
) -> CrossChecked:
    """Search, then keep only the IDs `visible_ids` (a read under the caller's RLS) returns. Inline filters fetch
    once; the over-fetch path widens until `want` candidates survive or Qdrant has no more (R-35.6)."""
    result = CrossChecked([], [])
    for size in candidate_limits(vscope, prefetch):
        fused = qdrant_candidates(
            reader, vscope, queries, prefetch=size, cache_dir=cache_dir, sparse=sparse
        )
        seen = visible_ids([cid for cid, _ in fused]) if fused else set()
        result = CrossChecked(
            fused,
            [(cid, sc) for cid, sc in fused if cid in seen],
            [(cid, sc) for cid, sc in fused if cid not in seen],
            [*result.fetch_sizes, size],
        )
        # Fewer results than asked for per phrasing means Qdrant has nothing more inside the filter.
        if len(result.visible) >= want or len(fused) < size:
            break
    return result
