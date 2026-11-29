"""Task 9.8: self-hosted embeddings by default; the third-party provider only for configured organizations (R-50)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import replace

import pytest

from lmqa_models.settings import ConfigError, Settings, parse_embedding_org_providers
from lmqa_vectorstore import EmbeddingError, EmbeddingRouter, LocalEmbedder
from lmqa_vectorstore.local_embeddings import prefixes

pytestmark = [pytest.mark.unit, pytest.mark.stage4]

ORG_A = "11111111-1111-1111-1111-111111111111"
ORG_B = "22222222-2222-2222-2222-222222222222"


class FakeEncoder:
    """Deterministic stand-in for fastembed's TextEmbedding: records its inputs."""

    def __init__(self, dim: int = 768) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def embed(self, documents: list[str], batch_size: int = 16) -> Iterable[list[float]]:
        self.calls.append(list(documents))
        return [[float(len(d) % 7 + 1)] * self.dim for d in documents]


class FakeThirdParty:
    """Records every text that would leave the machine."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.down: list[str] = []

    @property
    def models(self) -> list[str]:
        return ["gemini-embedding-001", "gemini-embedding-2"]

    def available(self) -> list[str]:
        return [m for m in self.models if m not in self.down]

    def mark_down(self, model: str, seconds: float = 3600) -> None:
        self.down.append(model)

    def embed_documents(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        self.sent.extend(texts)
        return [[1.0] * 768 for _ in texts]

    def embed_queries(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        return self.embed_documents(texts, model)


def _router(**overrides: object) -> tuple[EmbeddingRouter, FakeEncoder, FakeThirdParty]:
    settings = replace(Settings(), **overrides)  # type: ignore[arg-type]
    encoder = FakeEncoder()
    third = FakeThirdParty()
    router = EmbeddingRouter(
        settings, local=LocalEmbedder(settings, encoder=encoder), third_party=third
    )
    return router, encoder, third


def test_default_is_self_hosted_and_sends_nothing_out() -> None:
    router, encoder, third = _router()
    e = router.for_org(ORG_A)
    assert e.provider == "local"
    assert e.models == ["BAAI/bge-base-en-v1.5"]
    e.embed_documents(["passage"])
    e.embed_queries(["question"], "BAAI/bge-base-en-v1.5")
    assert third.sent == []
    assert len(encoder.calls) == 2


def test_third_party_model_refused_for_a_self_hosted_org() -> None:
    router, _, third = _router()
    with pytest.raises(EmbeddingError):
        router.for_org(ORG_A).embed_queries(["question"], "gemini-embedding-001")
    assert third.sent == []


def test_configured_org_uses_gemini_first_then_local() -> None:
    router, encoder, third = _router(embedding_org_providers=((ORG_A, "gemini"),))
    a = router.for_org(ORG_A)
    assert a.provider == "gemini"
    assert a.models == ["gemini-embedding-001", "gemini-embedding-2", "BAAI/bge-base-en-v1.5"]
    a.embed_documents(["passage"], "gemini-embedding-001")
    assert third.sent == ["passage"]
    a.mark_down("gemini-embedding-001")
    assert a.available() == ["gemini-embedding-2", "BAAI/bge-base-en-v1.5"]
    # Another organization stays self-hosted.
    assert router.for_org(ORG_B).models == ["BAAI/bge-base-en-v1.5"]
    assert encoder.calls == []


def test_wildcard_and_default_provider() -> None:
    router, _, _ = _router(embedding_org_providers=(("*", "gemini"),))
    assert router.for_org(ORG_B).provider == "gemini"
    router, _, _ = _router(embedding_provider="gemini", embedding_org_providers=((ORG_A, "local"),))
    assert router.for_org(ORG_A).provider == "local"
    assert router.for_org(ORG_B).provider == "gemini"


def test_local_vectors_are_unit_length_with_model_prefixes() -> None:
    settings = Settings()
    encoder = FakeEncoder()
    local = LocalEmbedder(settings, encoder=encoder)
    [v] = local.embed_queries(["what is the notice period"])
    assert math.isclose(math.sqrt(sum(x * x for x in v)), 1.0)
    assert encoder.calls[0] == [
        prefixes(settings.local_embedding_model)[0] + "what is the notice period"
    ]
    local.embed_queries(["what is the notice period"])  # cached: no second inference
    assert len(encoder.calls) == 1


def test_wrong_dimension_is_refused() -> None:
    local = LocalEmbedder(Settings(), encoder=FakeEncoder(dim=384))
    with pytest.raises(EmbeddingError, match="384 dimensions, expected 768"):
        local.embed_documents(["passage"])


def test_parse_org_providers() -> None:
    raw = f" {ORG_A.upper()}=gemini , *=local,"
    assert parse_embedding_org_providers(raw) == (("*", "local"), (ORG_A, "gemini"))
    with pytest.raises(ConfigError):
        parse_embedding_org_providers(f"{ORG_A}=openai")
    with pytest.raises(ConfigError):
        parse_embedding_org_providers("gemini")
