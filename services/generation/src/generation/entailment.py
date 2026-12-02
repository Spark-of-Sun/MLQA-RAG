"""LLM entailment for V6 while the pinned NLI validator is off (FEATURE_PINNED_NLI_VALIDATOR=off).

contracts/features.toml describes the flag-off mode as "MVP: LLM entailment that can only remove". The gateway wraps
`LLMEntailment` as the V6 judge (gateway_inprocess.entailment); the citation validator itself still calls no LLM
(R-47.10).
One request per sentence, because sentences are validated one at a time as they are released. The prompt is the
`verify` entry of prompts/registry.toml, the schema `VERIFY_SCHEMA` (both from the removed VERIFY_ENTAILMENT pass).

Quota cost, as for the LLM re-ranker: the "*" answer chain is tried weakest first, with the re-ranker's short timeout
(RERANK_TIMEOUT_SECONDS) and an output cap of `MAX_OUTPUT_TOKENS`. The request goes through the same client as
answers (key rotation, local quota counter, skip-when-busy).

Fail closed: a sentence is supported only when the reply has a verdict for claim 1 whose `supported` is exactly
true. Any error (no model configured, timeout, quota used up, an unusable or partial reply) is "not supported".
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from generation.llm_client import LLMClient
from generation.prompts import VERIFY_SCHEMA, entail_user_prompt, load_prompts, pinned_settings
from lmqa_models.settings import Settings, model_label

log = logging.getLogger(__name__)

# One short verdict plus Gemini's low-level thinking; well under MAX_OUTPUT_TOKENS_CAP.
MAX_OUTPUT_TOKENS = 512
MAX_REASON_CHARS = 240


@dataclass(frozen=True)
class EntailmentVerdict:
    supported: bool
    reason: str
    model: str = ""


def entailment_settings(settings: Settings) -> Settings:
    """The answer chain in reverse (weakest first), the re-ranking timeout and a small output cap, cut to the
    models the `verify` prompt is pinned to. RERANK_LLM_MODELS does not apply here."""
    base = replace(
        settings,
        rerank_llm_models=(),
        llm_max_output_tokens=min(settings.output_cap, MAX_OUTPUT_TOKENS),
    )
    return pinned_settings(base.reranker_settings(), "verify")


class LLMEntailment:
    def __init__(self, settings: Settings, client: Any = None) -> None:
        """`client`: anything with LLMClient's `generate_json` (tests inject a fake)."""
        self.client = client if client is not None else LLMClient(entailment_settings(settings))

    @property
    def models(self) -> list[str]:
        """The usable chain, in the order it is tried."""
        return [model_label(p, m) for p, m in getattr(self.client, "chain", [])]

    def check(self, sentence: str, premises: Sequence[tuple[str, str]]) -> EntailmentVerdict:
        """`premises`: (alias, chunk text) of the cited chunks, in citation order."""
        if not premises:
            return EntailmentVerdict(False, "No cited passage to check the sentence against")
        try:
            out = self.client.generate_json(
                system=load_prompts().verify_system,
                user=entail_user_prompt(sentence, premises),
                schema=VERIFY_SCHEMA,
            )
        except Exception as exc:  # any failure fails V6 closed
            log.warning("LLM entailment unavailable: %s", exc)
            return EntailmentVerdict(
                False,
                f"Entailment check unavailable, so the sentence was removed ({_clip(str(exc))})",
            )
        data = out.data if isinstance(out.data, dict) else {}
        items = data.get("verdicts")
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and str(item.get("claim")).strip() == "1":
                reason = _clip(" ".join(str(item.get("reason", "")).split()))
                if item.get("supported") is True:
                    return EntailmentVerdict(
                        True, f"Supported by the cited passages ({out.model})", out.model
                    )
                return EntailmentVerdict(
                    False,
                    f"Not supported by the cited passages: {reason or 'no reason given'}",
                    out.model,
                )
        return EntailmentVerdict(
            False, f"The entailment check returned no verdict ({out.model})", out.model
        )


def _clip(text: str) -> str:
    return text if len(text) <= MAX_REASON_CHARS else text[: MAX_REASON_CHARS - 1] + "…"
