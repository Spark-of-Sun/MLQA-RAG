"""Qdrant behind a filtering wrapper (blueprint 10.5, D16, G5.1, G5.4, G5.8).

The only module that holds a Qdrant client (import-linter contract). Two classes, two keys:

  VectorReader  read-only key (retrieval). Every query takes a `VectorScope` built from the resolved principal and
                turns it into a filter that always contains `org_id` and `workspace_id`; there is no unfiltered
                query method.
  VectorWriter  read-write key (ingestion, indexer, reconciler). Upserts, payload updates and deletes also require
                `org_id` and `workspace_id` in their selector.

PostgreSQL stays the final authority: the filter is a superset of row-level security (it narrows for recall and
speed), and retrieval cross-checks every hit under RLS before use, so a stale payload can only hide a chunk, never
reveal one (G5.8).

The filter mirrors the access decision (5.4, rules 1 to 8 only): must org and workspace; must_not walled matters;
should of (owner = me), (visibility = matter and admin), (matter in my grants with tier <= ceiling), (matter in my
active emergency exceptions with tier <= cap), (visibility = private and admin with break-glass). The MVP clauses
for visibility `workspace` and named shares were removed with rules 7a and 7b (DEV-14). Large grant sets (more than
`INLINE_MATTERS`) use the over-fetch path: the grant clause is dropped from the filter (so the filter stays a
superset) and RLS removes the rest (G5.9).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from qdrant_client import QdrantClient, models

COLLECTION = "lmqa_chunks"
DENSE = "dense"
SPARSE = "sparse"
# Payload fields that decide who may see a point; PostgreSQL is their authority (R-36).
SCOPE_FIELDS = frozenset({"visibility", "matter_id", "tier", "owner_id"})
INLINE_MATTERS = 256  # above this many grants the grant clause is dropped (R-35.6)
OVERFETCH_CANDIDATES = 500  # first fetch on the over-fetch path (R-35.6)
OVERFETCH_CAP = 2000  # widening stops here; assumed, the design names no number (pending Q-07)
EMERGENCY_TIER_CEILING = 3  # an emergency exception never reaches tier 4 (R-5.4)
CONTENT_ROLES = frozenset({"admin", "tenant"})
_NAMESPACE = uuid.UUID("6f0e3b9a-6e2d-4c34-9a5e-6c1b6a2d7f10")


class NoFilter(ValueError):
    """No filter can be built for this principal; retrieval answers 403 and runs no search (R-35.3)."""


def point_id(chunk_id: str, version: int) -> str:
    """Deterministic per chunk and version, so a re-run upserts instead of duplicating (G4.7)."""
    return str(uuid.uuid5(_NAMESPACE, f"{chunk_id}:{version}"))


@dataclass(frozen=True)
class VectorScope:
    """What the caller may see, from PostgreSQL (never from token claims)."""

    org_id: str
    workspace_id: str
    user_id: str
    role: str  # admin | tenant
    walled_matters: frozenset[str] = frozenset()
    grants: tuple[tuple[str, int], ...] = ()  # (matter, max tier)
    emergency: tuple[tuple[str, int], ...] = ()  # (matter, tier cap <= 3)
    break_glass: bool = False  # live session and `admin_can_read_private` (app_break_glass_active)
    active: bool = True  # membership, workspace and organization all `active` (rule 1)

    @property
    def overfetch(self) -> bool:
        """True when the grant set is too large to inline (R-35.6)."""
        return self.role == "tenant" and len(self.grants) > INLINE_MATTERS


def candidate_limits(scope: VectorScope, limit: int) -> tuple[int, ...]:
    """Fetch sizes to try in order. Inline filters fetch `limit` once; the over-fetch path starts at
    `OVERFETCH_CANDIDATES` and doubles up to `OVERFETCH_CAP` while too few candidates survive RLS (R-35.6)."""
    if limit < 1:
        raise ValueError("limit must be positive")
    if not scope.overfetch:
        return (limit,)
    sizes: list[int] = []
    size = max(limit, OVERFETCH_CANDIDATES)
    while size < OVERFETCH_CAP:
        sizes.append(size)
        size *= 2
    sizes.append(max(size, OVERFETCH_CAP) if not sizes else OVERFETCH_CAP)
    return tuple(sizes)


@dataclass
class ChunkPoint:
    chunk_id: str
    document_id: str
    version: int
    org_id: str
    workspace_id: str
    owner_id: str
    visibility: str
    matter_id: str | None
    tier: int
    dense: list[float]
    sparse_indices: list[int] = field(default_factory=list[int])
    sparse_values: list[float] = field(default_factory=list[float])
    embedding_version: str = ""

    def payload(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "version": self.version,
            "org_id": self.org_id,
            "workspace_id": self.workspace_id,
            "owner_id": self.owner_id,
            "visibility": self.visibility,
            "matter_id": self.matter_id,
            "tier": self.tier,
            "embedding_version": self.embedding_version,
        }


def _match(key: str, value: Any) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def _any(key: str, values: Iterable[Any]) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchAny(any=list(values)))


def _matter_tier(matter: str, ceiling: int) -> models.Filter:
    return models.Filter(
        must=[
            _match("visibility", "matter"),
            _match("matter_id", matter),
            models.FieldCondition(key="tier", range=models.Range(lte=ceiling)),
        ]
    )


def build_filter(scope: VectorScope) -> models.Filter:
    """The vector filter for one resolved principal, mirroring §5.4 rules 1 to 8 (R-4.4, R-6.3, R-35.2).

    Rule 1 has no filter: an inactive or non-content principal raises `NoFilter`. Every filter must-matches
    `org_id` and `workspace_id`. Rule 2 is a `must_not` on every walled matter, so it beats ownership. The `should`
    clauses are rules 3 to 7; rule 8 is "nothing else matches". The result equals the rule set on inline grants and
    is a superset on the over-fetch path, where the grant clause becomes `visibility = matter` and RLS decides.
    """
    if (
        not scope.active
        or scope.role not in CONTENT_ROLES
        or not scope.org_id
        or not scope.workspace_id
        or not scope.user_id
    ):
        raise NoFilter("a vector query needs an active admin or tenant principal in a workspace")
    should: list[models.Condition] = [_match("owner_id", scope.user_id)]  # rule 3
    if scope.role == "admin":
        should.append(_match("visibility", "matter"))  # rule 4
        if scope.break_glass:
            should.append(_match("visibility", "private"))  # rule 7
    else:
        if scope.overfetch:
            should.append(_match("visibility", "matter"))  # rule 5, over-fetch path (R-35.6)
        else:
            should.extend(_matter_tier(m, ceiling) for m, ceiling in scope.grants)  # rule 5
        should.extend(
            _matter_tier(m, min(cap, EMERGENCY_TIER_CEILING)) for m, cap in scope.emergency
        )  # rule 6
    must_not: list[models.Condition] = []
    if scope.walled_matters:
        must_not.append(_any("matter_id", sorted(scope.walled_matters)))  # rule 2
    return models.Filter(
        must=[_match("org_id", scope.org_id), _match("workspace_id", scope.workspace_id)],
        should=should,
        must_not=must_not or None,
    )


def _selector(
    org_id: str, workspace_id: str, extra: Sequence[models.Condition] = ()
) -> models.FilterSelector:
    if not org_id or not workspace_id:
        raise ValueError("org_id and workspace_id are required")
    return models.FilterSelector(
        filter=models.Filter(
            must=[_match("org_id", org_id), _match("workspace_id", workspace_id), *extra]
        )
    )


class VectorReader:
    def __init__(self, url: str, read_only_key: str, *, collection: str = COLLECTION) -> None:
        self._client = QdrantClient(url=url, api_key=read_only_key, timeout=10, prefer_grpc=False)
        self.collection = collection

    def hybrid(
        self,
        scope: VectorScope,
        *,
        dense: list[float] | None,
        sparse: tuple[list[int], list[float]] | None,
        limit: int = 100,
    ) -> list[tuple[str, float]]:
        """Fused dense + sparse search (Qdrant Query API, reciprocal rank fusion) inside the scope filter."""
        flt = build_filter(scope)
        prefetch: list[models.Prefetch] = []
        if dense is not None:
            prefetch.append(models.Prefetch(query=dense, using=DENSE, limit=limit, filter=flt))
        if sparse is not None and sparse[0]:
            prefetch.append(
                models.Prefetch(
                    query=models.SparseVector(indices=sparse[0], values=sparse[1]),
                    using=SPARSE,
                    limit=limit,
                    filter=flt,
                )
            )
        if not prefetch:
            return []
        result = self._client.query_points(
            self.collection,
            prefetch=prefetch,
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=limit,
            query_filter=flt,
            with_payload=["chunk_id"],
        )
        return [(str(p.payload["chunk_id"]), float(p.score)) for p in result.points if p.payload]


class VectorWriter:
    def __init__(
        self, url: str, read_write_key: str, *, collection: str = COLLECTION, dense_size: int = 768
    ) -> None:
        self._client = QdrantClient(url=url, api_key=read_write_key, timeout=30, prefer_grpc=False)
        self.collection = collection
        self._size = dense_size

    def ensure_collection(self) -> None:
        if self._client.collection_exists(self.collection):
            return
        self._client.create_collection(
            self.collection,
            vectors_config={
                DENSE: models.VectorParams(size=self._size, distance=models.Distance.COSINE)
            },
            sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
            hnsw_config=models.HnswConfigDiff(
                payload_m=16, m=0
            ),  # per-tenant HNSW graphs (tiered multitenancy)
        )
        indexes: list[tuple[str, models.PayloadSchemaType | models.KeywordIndexParams]] = [
            (
                "org_id",
                models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD, is_tenant=True),
            ),
            (
                "workspace_id",
                models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD, is_tenant=True),
            ),
            ("document_id", models.PayloadSchemaType.KEYWORD),
            ("owner_id", models.PayloadSchemaType.KEYWORD),
            ("visibility", models.PayloadSchemaType.KEYWORD),
            ("matter_id", models.PayloadSchemaType.KEYWORD),
            ("chunk_id", models.PayloadSchemaType.KEYWORD),
            ("tier", models.PayloadSchemaType.INTEGER),
        ]
        for key, schema in indexes:
            self._client.create_payload_index(self.collection, key, field_schema=schema)

    def upsert(self, points: list[ChunkPoint]) -> None:
        """Write points. Each payload also gets `indexed_at` (Unix seconds), which the reconciler's orphan grace
        period is measured from (R-36.4)."""
        if not points:
            return
        for p in points:
            if not p.org_id or not p.workspace_id:
                raise ValueError("every point needs org_id and workspace_id")
        now = int(time.time())
        structs: list[models.PointStruct] = []
        for p in points:
            vectors: dict[str, Any] = {DENSE: p.dense}
            if p.sparse_indices:
                vectors[SPARSE] = models.SparseVector(
                    indices=p.sparse_indices, values=p.sparse_values
                )
            structs.append(
                models.PointStruct(
                    id=point_id(p.chunk_id, p.version),
                    vector=vectors,
                    payload={**p.payload(), "indexed_at": now},
                )
            )
        self._client.upsert(self.collection, points=structs, wait=True)

    def update_payload(
        self, org_id: str, workspace_id: str, document_id: str, payload: dict[str, Any]
    ) -> None:
        """Set the scope fields of every point of one document to PostgreSQL's values (outbox, 10.6, R-36.2).
        Only `SCOPE_FIELDS` may change in place; anything else needs a re-upsert."""
        if not payload or not set(payload) <= SCOPE_FIELDS:
            raise ValueError(f"only {sorted(SCOPE_FIELDS)} may change in place")
        if not document_id:
            raise ValueError("document_id is required")
        self._client.set_payload(
            self.collection,
            payload=payload,
            points=_selector(org_id, workspace_id, [_match("document_id", document_id)]),
            wait=True,
        )

    def delete_by_filter(
        self,
        org_id: str,
        workspace_id: str,
        *,
        document_id: str | None = None,
        point_ids: Sequence[str] = (),
    ) -> None:
        """Delete the points of one document, or the listed points, inside one organization and workspace.
        At least one of `document_id` and `point_ids` is required, so a workspace is never emptied by mistake."""
        extra: list[models.Condition] = []
        if document_id:
            extra.append(_match("document_id", document_id))
        if point_ids:
            extra.append(models.HasIdCondition(has_id=list[models.ExtendedPointId](point_ids)))
        if not extra:
            raise ValueError("delete_by_filter needs a document_id or point ids")
        self._client.delete(
            self.collection,
            points_selector=_selector(org_id, workspace_id, extra),
            wait=True,
        )

    def scroll_workspace(
        self, org_id: str, workspace_id: str
    ) -> Iterable[tuple[str, dict[str, Any]]]:
        """(point id, payload) for every point of one workspace; the reconciler compares these with PostgreSQL."""
        offset = None
        flt = _selector(org_id, workspace_id).filter
        while True:
            points, offset = self._client.scroll(
                self.collection,
                scroll_filter=flt,
                limit=512,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for p in points:
                yield str(p.id), dict(p.payload or {})
            if offset is None:
                return
