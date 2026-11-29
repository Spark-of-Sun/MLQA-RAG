"""Per-organization embedding provider boundary (R-50 criterion 4, KD-5, DEV-03; pending Q-06).

Every organization embeds with the self-hosted model (`LocalEmbedder`) unless it is configured for the third-party
provider (Gemini) in EMBEDDING_ORG_PROVIDERS (or the deployment default EMBEDDING_PROVIDER). Callers ask for the
organization's view with `for_org(org_id)`; the view lists only the models that organization may send text to, so a
local-only organization never sends a passage or a question to Gemini, even when its workspace still holds passages
embedded by Gemini earlier (those are then found by the text channels until the document is re-indexed).

A third-party organization tries its Gemini models first and the local model last, so indexing continues locally
when every Gemini quota is used up. Vectors are stored with the model's name (chunks.embedding_model), and search
compares a question only with passages of the same model.
"""

from __future__ import annotations

import threading
from typing import Protocol

from lmqa_models.settings import Settings
from lmqa_vectorstore.embeddings import Embedder, EmbeddingError
from lmqa_vectorstore.local_embeddings import LocalEmbedder

LOCAL = "local"
GEMINI = "gemini"


class ModelEmbedder(Protocol):
    """What ingestion and retrieval use: the Gemini `Embedder`, the `LocalEmbedder` or an `OrgEmbedder`."""

    @property
    def models(self) -> list[str]: ...

    def available(self) -> list[str]: ...

    def mark_down(self, model: str, seconds: float = ...) -> None: ...

    def embed_documents(self, texts: list[str], model: str | None = None) -> list[list[float]]: ...

    def embed_queries(self, texts: list[str], model: str | None = None) -> list[list[float]]: ...


class OrgEmbedder:
    """One organization's view: its allowed models in preference order, each routed to its provider."""

    def __init__(self, provider: str, routes: list[tuple[str, ModelEmbedder]]) -> None:
        self.provider = provider
        self._routes = dict(routes)
        self._order = [m for m, _ in routes]

    @property
    def models(self) -> list[str]:
        return list(self._order)

    @property
    def model(self) -> str:
        return self._order[0]

    def available(self) -> list[str]:
        return [m for m in self._order if m in self._routes[m].available()]

    def mark_down(self, model: str, seconds: float = 3600) -> None:
        if model in self._routes:
            self._routes[model].mark_down(model, seconds)

    def embed_documents(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        m = model or self.model
        return self._route(m).embed_documents(texts, m)

    def embed_queries(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        m = model or self.model
        return self._route(m).embed_queries(texts, m)

    def embed_query(self, text: str, model: str | None = None) -> list[float]:
        return self.embed_queries([text], model)[0]

    def _route(self, model: str) -> ModelEmbedder:
        if model not in self._routes:
            raise EmbeddingError(f"{model} is not an embedding model this organization may use")
        return self._routes[model]


class EmbeddingRouter:
    """Holds one local embedder and, only when some organization needs it, one Gemini embedder."""

    def __init__(
        self,
        settings: Settings,
        *,
        local: LocalEmbedder | None = None,
        third_party: ModelEmbedder | None = None,
    ) -> None:
        self._s = settings
        self.local = local or LocalEmbedder(settings)
        self._third_party = third_party
        self._lock = threading.Lock()

    def provider_for(self, org_id: str | None) -> str:
        return self._s.embedding_provider_for(org_id)

    def for_org(self, org_id: str | None) -> OrgEmbedder:
        provider = self.provider_for(org_id)
        local_model = self.local.model
        if provider == GEMINI:
            gemini = self._gemini()
            routes: list[tuple[str, ModelEmbedder]] = [
                (m, gemini) for m in gemini.models if m != local_model
            ]
            return OrgEmbedder(provider, [*routes, (local_model, self.local)])
        return OrgEmbedder(LOCAL, [(local_model, self.local)])

    def local_selected(self) -> bool:
        """True when some organization embeds locally by configuration: an EMBEDDING_ORG_PROVIDERS entry, or
        EMBEDDING_PROVIDER for organizations without one (when there is no "*" entry)."""
        configured = dict(self._s.embedding_org_providers)
        providers = set(configured.values())
        if "*" not in configured:
            providers.add(self._s.embedding_provider)
        return LOCAL in providers

    def warm(self) -> None:
        """Preload the local model only when the configuration selects it. A Gemini organization still falls back to
        it when every Gemini quota is used up (or searches passages it embedded earlier); it then loads on first use."""
        if self.local_selected():
            self.local.warm()

    def _gemini(self) -> ModelEmbedder:
        with self._lock:
            if self._third_party is None:
                self._third_party = Embedder(self._s)
            return self._third_party


def create_embedder(settings: Settings, *, warm: bool = True) -> EmbeddingRouter:
    """The process's embedding router; the local model starts loading in the background unless `warm` is False."""
    router = EmbeddingRouter(settings)
    if warm:
        router.warm()
    return router
