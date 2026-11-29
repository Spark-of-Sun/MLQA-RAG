"""Vectors: embedding (self-hosted by default, Gemini per organization) and hybrid search (pgvector + full text).

MVP deviation (blueprint 10.5, ADR 0004 fallback): vectors live in PostgreSQL with pgvector, so the same
row-level security that guards chunk text also guards vector search. Search functions take a `Scope`
(an RLS-bound transaction) and have no unfiltered variant.
"""

from lmqa_vectorstore.embedding_router import (
    EmbeddingRouter,
    ModelEmbedder,
    OrgEmbedder,
    create_embedder,
)
from lmqa_vectorstore.embeddings import Embedder, EmbeddingError, QuotaExhausted
from lmqa_vectorstore.local_embeddings import LocalEmbedder
from lmqa_vectorstore.search import SearchQuery, exact_terms, hybrid_candidates, vector_literal

__all__ = [
    "Embedder",
    "EmbeddingError",
    "EmbeddingRouter",
    "LocalEmbedder",
    "ModelEmbedder",
    "OrgEmbedder",
    "QuotaExhausted",
    "SearchQuery",
    "create_embedder",
    "exact_terms",
    "hybrid_candidates",
    "vector_literal",
]
