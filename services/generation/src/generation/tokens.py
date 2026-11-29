"""Prompt token counts by the provider's own counter, and the hard prompt budget (R-45.1 to R-45.4, DEV-32).

`TokenCounter.count` asks the provider that will receive the prompt: Gemini `models/{model}:countTokens`, Anthropic
`messages/count_tokens`. Both are the provider's tokenizer, so the count matches the usage the provider reports for
the same request. Providers without a count endpoint (OpenAI-compatible servers), a failed or timed-out count, a
missing key and `LLM_PROMPT_COUNTER=estimate` all fall back to a conservative estimate (3 characters per token, about a
third more than English text needs), so a failure can only make the prompt smaller.

`fit_prompt` admits chunks whole, in rank order, until the budget is reached, then counts the assembled prompt and
shrinks the admission until the counted total is within the budget. A chunk that does not fit may be sent compressed
(`generation.compression`, guarded); the kept list returned is always the original chunks, for the ledger and the
validator (R-45.5).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

from generation.compression import compress
from generation.prompts import estimate_tokens
from generation.providers import AnthropicProvider, LLMError, json_schema
from lmqa_models.rag import Source
from lmqa_models.settings import PROVIDERS, Settings

log = logging.getLogger(__name__)

CHARS_PER_TOKEN_CONSERVATIVE = 3
COUNT_TIMEOUT_SECONDS = 5.0
DELIMITER_TOKENS = 40  # a chunk block's tags and attributes
MAX_ROUNDS = 4
AGREEMENT = 0.01  # R-45.1: the count agrees with the provider's reported usage within 1 percent


class BudgetError(LLMError):
    """The fixed part of the prompt (instructions, question, conversation) alone exceeds the budget."""


@dataclass(frozen=True)
class TokenCount:
    tokens: int
    exact: bool  # counted by the provider's tokenizer
    source: str  # "gemini:countTokens", "anthropic:count_tokens" or "estimate"


def conservative_estimate(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN_CONSERVATIVE) + 1 if text else 0


def agrees(counted: int, reported: int) -> bool:
    """Whether a pre-send count matches the provider's reported prompt tokens within 1 percent."""
    return reported <= 0 or abs(counted - reported) <= AGREEMENT * reported


class TokenCounter:
    def __init__(self, settings: Settings, http: httpx.Client | None = None) -> None:
        self._s = settings
        self._http = http or httpx.Client(timeout=httpx.Timeout(COUNT_TIMEOUT_SECONDS))

    def _estimate(self, system: str, user: str) -> TokenCount:
        return TokenCount(
            conservative_estimate(system) + conservative_estimate(user), False, "estimate"
        )

    def count(
        self,
        provider: str,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any] | None = None,
    ) -> TokenCount:
        """The prompt's token count for `provider`/`model`; a conservative estimate when it cannot be counted."""
        if not self._s.llm_token_count:
            return self._estimate(system, user)
        kind = PROVIDERS.get(provider, {}).get("kind")
        try:
            if kind == "gemini":
                n = self._gemini(model, system, user)
            elif kind == "anthropic":
                n = self._anthropic(provider, model, system, user, schema)
            else:
                n = None  # no count endpoint on OpenAI-compatible servers
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.info(
                "token count by %s unavailable (%s); using the conservative estimate",
                provider,
                type(exc).__name__,
            )
            n = None
        if n is None:
            return self._estimate(system, user)
        return TokenCount(
            n, True, f"{provider}:{'countTokens' if kind == 'gemini' else 'count_tokens'}"
        )

    def count_chain(
        self,
        chain: Sequence[tuple[str, str]],
        system: str,
        user: str,
        schema: dict[str, Any] | None = None,
    ) -> TokenCount:
        """The largest count over the providers the request may go to (the first model of each), so the prompt
        fits whichever of them answers. Exact only if every provider counted it."""
        firsts = dict(reversed(list(chain)))  # provider -> its first model in the chain
        counts = [
            self.count(p, firsts[p], system, user, schema)
            for p in dict.fromkeys(p for p, _ in chain)
        ]
        if not counts:
            return self._estimate(system, user)
        top = max(counts, key=lambda c: c.tokens)
        return TokenCount(top.tokens, all(c.exact for c in counts), top.source)

    def _gemini(self, model: str, system: str, user: str) -> int | None:
        keys = self._s.gemini_keys()
        base = self._s.llm_base_url("gemini")
        if not keys or not base:
            return None
        body = {
            "generateContentRequest": {
                "model": f"models/{model}",
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
            }
        }
        resp = self._http.post(
            f"{base}/models/{model}:countTokens",
            headers={"x-goog-api-key": keys[0][1], "content-type": "application/json"},
            json=body,
        )
        if resp.status_code != 200:
            return None
        return int(resp.json()["totalTokens"])

    def _anthropic(
        self, provider: str, model: str, system: str, user: str, schema: dict[str, Any] | None
    ) -> int | None:
        key, base = self._s.llm_key(provider), self._s.llm_base_url(provider)
        if not key or not base:
            return None
        body: dict[str, Any] = {
            "model": model,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        if (
            schema is not None
        ):  # the buffered draft sends the schema as a forced tool; it counts as input
            body["tools"] = [
                {
                    "name": AnthropicProvider.TOOL,
                    "description": "Return the response. Always call this tool exactly once.",
                    "input_schema": json_schema(schema),
                }
            ]
            body["tool_choice"] = {"type": "tool", "name": AnthropicProvider.TOOL}
        resp = self._http.post(
            f"{base}/messages/count_tokens",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=body,
        )
        if resp.status_code != 200:
            return None
        return int(resp.json()["input_tokens"])


@dataclass
class Fitted:
    user: str
    kept: list[
        Source
    ]  # the original chunks sent, in rank order (the ledger and validator use these)
    dropped: list[tuple[str, str]]  # (chunk_id, reason)
    count: TokenCount
    compressed: list[str] = field(default_factory=list)  # chunk IDs sent in compressed form


def _admit(
    sources: Sequence[Source], allowance: float, compression: bool
) -> tuple[list[Source], list[Source], list[tuple[str, str]], list[str]]:
    shown: list[Source] = []
    kept: list[Source] = []
    dropped: list[tuple[str, str]] = []
    squeezed: list[str] = []
    used = 0.0
    for s in sources:
        cost = s.token_count + DELIMITER_TOKENS
        if used + cost <= allowance:
            shown.append(s)
            kept.append(s)
            used += cost
            continue
        short = compress(s.text) if compression else None
        if short is not None:
            scale = s.token_count / max(estimate_tokens(s.text), 1)
            tokens = math.ceil(estimate_tokens(short) * scale)
            if used + tokens + DELIMITER_TOKENS <= allowance:
                shown.append(replace(s, text=short, token_count=tokens))
                kept.append(s)
                squeezed.append(s.chunk_id)
                used += tokens + DELIMITER_TOKENS
                continue
        dropped.append((s.chunk_id, "token_budget"))
    return shown, kept, dropped, squeezed


def fit_prompt(  # noqa: PLR0913 - keyword-only parts of one prompt
    *,
    counter: TokenCounter,
    chain: Sequence[tuple[str, str]],
    budget: int,
    system: str,
    sources: Sequence[Source],
    build_user: Callable[[list[Source]], str],
    fixed_tokens: int,
    schema: dict[str, Any] | None = None,
    compression: bool = True,
) -> Fitted:
    """The user prompt whose counted total (system + user) is at most `budget` (R-45.2). Chunks are kept or dropped
    whole (R-45.3); when the count exceeds the budget, the admission allowance shrinks by the measured ratio of
    counted to estimated tokens and the prompt is rebuilt."""
    allowance = float(budget - fixed_tokens)
    for _ in range(MAX_ROUNDS):
        shown, kept, dropped, squeezed = _admit(sources, allowance, compression)
        user = build_user(shown)
        n = counter.count_chain(chain, system, user, schema)
        if n.tokens <= budget:
            return Fitted(user, kept, dropped, n, squeezed)
        estimated = estimate_tokens(system) + estimate_tokens(user)
        ratio = max(n.tokens / max(estimated, 1), 1.0)
        allowance = min(allowance, budget / ratio - fixed_tokens) * 0.97
        if allowance <= 0:
            break
    user = build_user([])
    n = counter.count_chain(chain, system, user, schema)
    if n.tokens > budget:
        raise BudgetError("the instructions and question alone exceed the token budget")
    return Fitted(user, [], [(s.chunk_id, "token_budget") for s in sources], n)
