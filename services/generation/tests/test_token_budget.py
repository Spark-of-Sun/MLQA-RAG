# ruff: noqa: INP001 - pytest runs with --import-mode=importlib; tests/ needs no package marker
"""Task 13.5: provider token counts and guarded compression (R-45, DEV-32); per-organization provider, key and
budget, 1,500-token output cap, no cross-provider fallback unless configured (R-50, DEV-31)."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import httpx
import pytest

from generation import GenerationService
from generation.compression import compress, critical_tokens, guard, is_table
from generation.providers import GeminiProvider
from generation.streaming import budget_prompt
from generation.tokens import TokenCounter, agrees, conservative_estimate, fit_prompt
from lmqa_models import citations
from lmqa_models import settings as settings_module
from lmqa_models.rag import Source
from lmqa_models.settings import (
    MAX_OUTPUT_TOKENS_CAP,
    ConfigError,
    OrgLLM,
    Settings,
    _output_tokens,
    parse_llm_orgs,
)

pytestmark = [pytest.mark.unit, pytest.mark.stage6]


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deprecation and cap warnings are logged once per process; an earlier load_settings() may have logged them."""
    monkeypatch.setattr(settings_module, "_warned", set())


ORG = "0f3c2a4e-0000-4000-8000-000000000001"
GEMINI_CHAIN = "gemini-4-hydrogen,gemini-3.8-flash,gemini-2.5-flash-lite"


def _source(n: int, text: str, tokens: int | None = None) -> Source:
    return Source(
        chunk_id=str(uuid.uuid4()),
        document_id=str(uuid.uuid4()),
        document_title="Services Agreement",
        section="9.2",
        page_start=1,
        page_end=1,
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        token_count=tokens if tokens is not None else max(1, len(text) // 4),
        score=0.9,
        alias=citations.alias(n),
    )


# --- per-organization provider, key and budget ----------------------------------------------------------------------


def test_legacy_chain_becomes_the_star_entry_same_provider_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {
        "LLM_FALLBACK_MODELS": "gemini-3.8-flash,groq:llama-3.3-70b,gemini:gemini-2.5-flash-lite"
    }
    orgs = dict(parse_llm_orgs(env, "gemini", "gemini-4-hydrogen"))
    assert orgs["*"] == OrgLLM(
        "gemini", ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-2.5-flash-lite")
    )
    text = caplog.text
    assert "LLM_FALLBACK_MODELS is deprecated" in text
    assert "LLM_ORG_MODELS=*=gemini-4-hydrogen|gemini-3.8-flash|gemini-2.5-flash-lite" in text
    assert "groq:llama-3.3-70b" in text  # the dropped cross-provider entry is named


def test_star_models_replace_the_deprecated_setting() -> None:
    env = {"LLM_ORG_MODELS": "*=gemini-a|gemini-b", "LLM_FALLBACK_MODELS": "gemini-x"}
    assert dict(parse_llm_orgs(env, "gemini", "gemini-4-hydrogen"))["*"].models == (
        "gemini-a",
        "gemini-b",
    )


def test_listed_org_gets_its_provider_key_and_budget_and_no_inherited_fallback() -> None:
    env = {
        "LLM_ORG_MODELS": f"*=gemini-a|gemini-b,{ORG}=claude-x",
        "LLM_ORG_PROVIDERS": f"{ORG.upper()}=anthropic",
        "LLM_ORG_FALLBACKS": "*=groq:llama",
        "LLM_ORG_KEYS": f"{ORG}=ACME_KEY",
        "LLM_ORG_BUDGETS": f"{ORG}=8000",
        "ACME_KEY": "sk-acme",
    }
    orgs = dict(parse_llm_orgs(env, "gemini", "gemini-4-hydrogen"))
    assert orgs[ORG] == OrgLLM("anthropic", ("claude-x",), (), ("sk-acme",), 8000)
    assert orgs["*"].fallbacks == (("groq", "llama"),)
    assert "sk-acme" not in repr(orgs[ORG])


@pytest.mark.parametrize(
    "env",
    [
        {"LLM_ORG_KEYS": f"{ORG}=UNSET_VAR"},  # a named key variable must exist
        {"LLM_ORG_PROVIDERS": f"{ORG}=nope"},
        {"LLM_ORG_PROVIDERS": f"{ORG}=anthropic"},  # another provider needs its own models
        {"LLM_ORG_FALLBACKS": f"{ORG}=llama"},  # fallbacks name their provider
        {"LLM_ORG_BUDGETS": f"{ORG}=ten"},
        {"LLM_ORG_MODELS": "no-equals-sign"},
    ],
)
def test_bad_org_configuration_is_refused(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError) as info:
        parse_llm_orgs(env, "gemini", "gemini-4-hydrogen")
    assert "sk-" not in str(info.value)


def test_for_org_resolves_chain_keys_budget_and_cap() -> None:
    s = Settings(
        llm_orgs=(
            ("*", OrgLLM("gemini", ("gemini-a", "gemini-b"))),
            (
                ORG,
                OrgLLM("anthropic", ("claude-x",), (("gemini", "gemini-b"),), ("sk-acme",), 8000),
            ),
        ),
        llm_max_output_tokens=8192,
    )
    other = s.for_org("someone-else")
    assert other.llm_chain == [("gemini", "gemini-a"), ("gemini", "gemini-b")]
    assert other.context_budget_tokens == s.context_budget_tokens
    acme = s.for_org(ORG)
    assert acme.llm_chain == [("anthropic", "claude-x"), ("gemini", "gemini-b")]
    assert acme.llm_key("anthropic") == "sk-acme"
    assert acme.context_budget_tokens == 8000
    assert acme.output_cap == other.output_cap == MAX_OUTPUT_TOKENS_CAP


def test_settings_without_org_entries_never_fall_back_across_providers() -> None:
    s = Settings(llm_model="gemini-a", llm_fallback_models=("groq:llama", "gemini-b"))
    assert s.for_org(ORG).llm_chain == [("gemini", "gemini-a"), ("gemini", "gemini-b")]


def test_generation_keeps_one_client_per_org_entry() -> None:
    s = Settings(
        llm_orgs=(
            ("*", OrgLLM("gemini", ("gemini-2.5-flash",))),
            (ORG, OrgLLM("gemini", ("gemini-2.5-flash-lite",), keys=("k-acme",))),
        ),
        gemini_api_key="k-global",
        gemini_api_keys=("k-global",),
    )
    gen = GenerationService(s)
    assert gen.client_for("a") is gen.client_for("b") is gen.client
    assert gen.client_for(ORG) is not gen.client
    assert gen.client_for(ORG).model == "gemini-2.5-flash-lite"
    assert gen.settings_for(ORG).gemini_keys()[0][1] == "k-acme"


# --- 1,500-token output cap -----------------------------------------------------------------------------------------


def test_output_tokens_are_capped(caplog: pytest.LogCaptureFixture) -> None:
    assert _output_tokens({"LLM_MAX_OUTPUT_TOKENS": "8192"}) == MAX_OUTPUT_TOKENS_CAP == 1500
    assert "capped at 1500" in caplog.text
    assert _output_tokens({"LLM_MAX_OUTPUT_TOKENS": "900"}) == 900
    assert _output_tokens({}) == 1500


def test_provider_request_carries_the_cap() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        reply = {"candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}]}
        return httpx.Response(200, json=reply)

    s = Settings(llm_max_output_tokens=8192, gemini_api_key="k", gemini_api_keys=("k",))
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        GeminiProvider("gemini", s, http).generate("gemini-a", "sys", "user", {"type": "OBJECT"})
    assert sent[0]["generationConfig"]["maxOutputTokens"] == 1500


# --- provider token counts ------------------------------------------------------------------------------------------


def _counting(tokens_per_char: float, status: int = 200) -> httpx.MockTransport:
    """A countTokens endpoint that counts `tokens_per_char` tokens per character of every text part."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(":countTokens")
        body = json.loads(request.content)["generateContentRequest"]
        texts = [
            p["text"] for c in [body["systemInstruction"], *body["contents"]] for p in c["parts"]
        ]
        return httpx.Response(
            status, json={"totalTokens": int(sum(len(t) for t in texts) * tokens_per_char)}
        )

    return httpx.MockTransport(handler)


GEMINI = Settings(gemini_api_key="k", gemini_api_keys=("k",))


def test_gemini_count_is_exact_and_failure_falls_back_to_the_estimate() -> None:
    with httpx.Client(transport=_counting(0.5)) as http:
        n = TokenCounter(GEMINI, http).count("gemini", "gemini-a", "s" * 100, "u" * 100)
    assert (n.tokens, n.exact, n.source) == (100, True, "gemini:countTokens")
    with httpx.Client(transport=_counting(0.5, status=503)) as http:
        n = TokenCounter(GEMINI, http).count("gemini", "gemini-a", "s" * 100, "u" * 100)
    assert not n.exact
    assert n.tokens == conservative_estimate("s" * 100) + conservative_estimate("u" * 100)
    assert n.tokens > (200 // 4)  # conservative: above the 4-characters-per-token planning estimate
    assert not TokenCounter(Settings(gemini_api_keys=())).count("gemini", "m", "s", "u").exact
    assert not TokenCounter(GEMINI).count("groq", "llama", "s", "u").exact  # no count endpoint
    off = Settings(gemini_api_key="k", gemini_api_keys=("k",), llm_token_count=False)
    assert not TokenCounter(off).count("gemini", "m", "s", "u").exact


def test_agreement_within_one_percent() -> None:
    assert agrees(1000, 1009)
    assert not agrees(1000, 1020)


def test_fit_prompt_holds_the_counted_budget_and_keeps_chunks_whole() -> None:
    # The provider counts twice as many tokens as the planning estimate: the first assembly is over budget.
    sources = [_source(i, f"Clause {i} applies to the services. " * 30) for i in range(1, 15)]
    with httpx.Client(transport=_counting(0.5)) as http:
        fitted = fit_prompt(
            counter=TokenCounter(GEMINI, http),
            chain=[("gemini", "gemini-a")],
            budget=3000,
            system="rules " * 50,
            sources=sources,
            build_user=lambda shown: "\n".join(s.text for s in shown),
            fixed_tokens=100,
            compression=False,
        )
    assert fitted.count.exact
    assert fitted.count.tokens <= 3000
    assert fitted.kept and len(fitted.kept) < len(sources)
    assert all(s.text in fitted.user for s in fitted.kept)  # whole, never cut
    assert {cid for cid, _ in fitted.dropped} == {s.chunk_id for s in sources} - {
        s.chunk_id for s in fitted.kept
    }
    assert {reason for _, reason in fitted.dropped} == {"token_budget"}


def test_budget_prompt_uses_the_org_budget() -> None:
    sources = [_source(i, f"Clause {i} says the fee is due in 30 days. " * 40) for i in range(1, 8)]
    small = Settings(context_budget_tokens=2500, gemini_api_keys=(), llm_model="gemini-2.5-flash")
    prompt = budget_prompt(small, "When is the fee due?", sources)
    assert prompt.tokens <= 2500
    assert prompt.dropped


# --- guarded compression --------------------------------------------------------------------------------------------


def test_guard_rejects_a_compression_that_drops_a_critical_token() -> None:
    original = 'Take 5 mg twice daily under section 4.2 of the "Treatment Plan" by 1 March 2024 for $1,200.'
    found = critical_tokens(original)
    assert {"5 mg", "section 4.2", "1 march 2024", "$1,200"} <= found
    assert any("treatment plan" in t for t in found)
    assert guard(original, original)
    assert not guard(original, original.replace("5 mg", "a small dose"))
    assert not guard(original, original.replace("section 4.2", "the section"))


def test_compress_squeezes_prose_and_never_tables() -> None:
    prose = "The supplier   shall deliver the goods.\n\n\n\nThe supplier   shall deliver the goods.\n\nFees are $500."
    short = compress(prose)
    assert short is not None
    assert len(short) < len(prose)
    assert short.count("shall deliver") == 1
    assert "$500" in short
    table = "Drug | Dose | Route\nA | 5 mg | oral\nB | 10 mg | iv\n"
    assert is_table(table)
    assert compress(table) is None


def test_fit_sends_the_compressed_chunk_but_keeps_the_original() -> None:
    verbose = (
        "The tenant must pay rent monthly.   "
        + "Notice is given in writing.     \n\n\n" * 1
        + " " * 2000
    )
    first = _source(1, "Rent is 1,000 per month. " * 20)
    second = _source(2, verbose, tokens=len(verbose) // 4)
    fitted = fit_prompt(
        counter=TokenCounter(Settings(llm_token_count=False)),
        chain=[("gemini", "gemini-a")],
        budget=500,
        system="rules",
        sources=[first, second],
        build_user=lambda shown: "\n".join(s.text for s in shown),
        fixed_tokens=10,
    )
    assert fitted.compressed == [second.chunk_id]
    assert fitted.kept == [first, second]  # the ledger and validator see the original text (R-45.5)
    assert verbose not in fitted.user
    assert "Notice is given in writing." in fitted.user
