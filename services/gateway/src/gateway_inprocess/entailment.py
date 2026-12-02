"""V6 judge selection (blueprint 11.6, KD-6, R-47.10; contracts/features.toml `pinned_nli_validator`).

- Feature on: the pinned NLI model (`citation_validator.nli.pinned_judge`), loaded here once at startup; a missing
  model or NLI_MODEL_HASH fails V6 closed.
- Feature off (the MVP default, "LLM entailment that can only remove"): `LLMEntailmentJudge`, which asks the answer
  chain, weakest model first, whether the cited passages support the sentence (`generation.entailment`). No local
  model is loaded. V6 passes only on an explicit "supported"; any error fails it closed.

The judge is injected into the citation validator, which itself imports no LLM client (R-47.10). The deterministic
checks (V1 to V5, V7, V8) are unchanged in both modes. For V8 the LLM judge highlights, in each cited chunk, the
window (`citation_validator.nli.windows`) sharing the most words with the sentence.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from citation_validator.nli import (
    EntailmentJudge,
    Judgement,
    NliUnavailableError,
    load_config,
    pinned_judge,
    windows,
)
from generation.entailment import LLMEntailment
from lmqa_models.contracts import feature_enabled
from lmqa_models.envfile import merged_env
from lmqa_models.settings import Settings

log = logging.getLogger("gateway.entailment")

DEFAULT_WINDOW_CHARS = 600  # eval/floors.toml [nli] window_chars
_WORD = re.compile(r"\w+")


def _words(text: str) -> set[str]:
    return {w.casefold() for w in _WORD.findall(text) if len(w) > 2}


def highlight_spans(
    sentence: str, premises: Sequence[tuple[str, str]], window_chars: int
) -> dict[str, tuple[int, int]]:
    """Per cited chunk, the window sharing the most words with the sentence; on a tie the shorter, then earlier."""
    terms = _words(sentence)
    out: dict[str, tuple[int, int]] = {}
    for alias, text in premises:
        best: tuple[tuple[int, int, int], tuple[int, int]] | None = None
        for start, end in windows(text, window_chars):
            rank = (len(terms & _words(text[start:end])), start - end, -start)
            if best is None or rank > best[0]:
                best = (rank, (start, end))
        if best is not None:
            out.setdefault(alias, best[1])
    return out


class LLMEntailmentJudge:
    """Same interface as `NliJudge`: `judge(sentence, premises) -> Judgement`."""

    def __init__(self, check: LLMEntailment, window_chars: int = DEFAULT_WINDOW_CHARS) -> None:
        self._check = check
        self._window_chars = window_chars

    def judge(self, hypothesis: str, premises: Sequence[tuple[str, str]]) -> Judgement:
        spans = highlight_spans(hypothesis, premises, self._window_chars)
        verdict = self._check.check(hypothesis, premises)
        if not verdict.supported:
            return Judgement(False, 0.0, verdict.reason, spans)
        return Judgement(True, 1.0, verdict.reason, spans)


def _window_chars() -> int:
    try:
        return load_config().window_chars
    except NliUnavailableError:
        return DEFAULT_WINDOW_CHARS


def v6_judge(settings: Settings) -> EntailmentJudge:
    """The V6 judge for this process; see the module docstring."""
    if feature_enabled("pinned_nli_validator"):
        return pinned_judge(settings.model_cache_dir, merged_env().get("NLI_MODEL_HASH"))
    check = LLMEntailment(settings)
    log.info(
        "V6 by LLM entailment (feature pinned_nli_validator is off): %s",
        ", ".join(check.models) or "no pinned model configured, so V6 fails closed",
    )
    return LLMEntailmentJudge(check, _window_chars())
