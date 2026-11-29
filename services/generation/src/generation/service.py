"""Draft answers (blueprint 11.3 to 11.6).

`draft()` enforces the hard token budget before any provider call (11.4): earlier turns are included only to
interpret the question, and sources are admitted whole, in rank order, until the budget is reached. The model sees
request-local aliases only: sources are read from the ledger under the requester's RLS (`generation.ledger`) and
`assert_alias_only` rejects a prompt carrying any global ID. Requests go only to the models the prompt version pins
(`prompts.pinned_settings`), and a reply that does not match `ANSWER_SCHEMA` becomes a refusal (`conform_answer`).

Provider, model chain, keys and prompt budget are the organization's (`Settings.for_org`, R-50.1, DEV-31): one client
per organization entry, no cross-provider fallback unless that organization configured one. The prompt is counted by
the provider's tokenizer before it is sent and fitted to the organization's budget (`generation.tokens`, R-45.1,
DEV-32); output is capped at 1,500 tokens (`Settings.output_cap`).

No LLM call checks entailment: V6 is the pinned NLI model in the citation validator (KD-6, task 13.9). `plan_query()`
is not on the query path either (KD-13): the gateway searches the question as asked. It remains, frozen with
`chats`, only for offline evaluation (`eval/harness/run.py`, `tests/run_pipeline.py`).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from generation.cache import AnswerCache, CacheTicket, bucket_key
from generation.llm_client import LLMClient, LLMError
from generation.prompts import (
    ANSWER_SCHEMA,
    QUERY_SCHEMA,
    Turn,
    answer_user_prompt,
    assert_alias_only,
    conform_answer,
    estimate_tokens,
    load_prompts,
    pinned_settings,
    query_user_prompt,
)
from generation.rerank import LLMReranker
from generation.tokens import TokenCounter, agrees, fit_prompt
from lmqa_keys import FieldCipher
from lmqa_models.contracts import feature_enabled
from lmqa_models.principal import Principal
from lmqa_models.rag import Source
from lmqa_models.settings import LLM_RERANK, Settings

log = logging.getLogger(__name__)
MAX_HISTORY_TURNS = 4


@dataclass(frozen=True)
class Draft:
    data: dict[str, Any]
    sources: list[Source]  # the sources actually sent, after the budget
    dropped_for_budget: list[str]
    tokens_in: int
    tokens_out: int
    model: str
    prompt_sha256: str
    key_id: str = ""
    tokens_counted: int = (
        0  # the prompt's size counted before sending (provider tokenizer or conservative estimate)
    )
    compressed: tuple[
        str, ...
    ] = ()  # chunk IDs sent in guarded-compressed form (the ledger keeps the original)
    cached: bool = False  # served from the answer cache (R-37); validated again like any draft
    cache_key: str = ""  # where `remember` stores this draft once it passed the validator


def _from_cache(entry: dict[str, Any], sources: list[Source], prompt_sha256: str) -> Draft | None:
    """A cached entry as a draft over this request's ledger rows; None when it does not fit them."""
    by_alias = {s.alias: s for s in sources}
    kept, data = entry.get("kept"), entry.get("data")
    if not isinstance(kept, list) or not isinstance(data, dict):
        return None
    if not kept or not all(isinstance(a, str) and a in by_alias for a in kept):  # pyright: ignore[reportUnknownVariableType]
        return None
    return Draft(
        conform_answer(data),  # pyright: ignore[reportUnknownArgumentType]
        [by_alias[str(a)] for a in kept],  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        [str(c) for c in entry.get("dropped", [])],
        0,
        0,
        str(entry.get("model", "")),
        prompt_sha256,
        "cache",
        0,
        tuple(str(c) for c in entry.get("compressed", [])),
        cached=True,
    )


MAX_ALTERNATIVES = (
    4  # the planner writes four queries: plain, legal terms, section numbers, related provisions
)


@dataclass(frozen=True)
class QueryPlan:
    question: (
        str  # the standalone question: what is searched first and what the answer must address
    )
    alternatives: list[str]  # other phrasings, searched with a lower weight
    tokens_in: int
    tokens_out: int
    model: str = ""
    key_id: str = ""
    detail_note: str = (
        ""  # a detail removed from the question that the answer should say is not covered
    )


class GenerationService:
    def __init__(self, settings: Settings, answer_cache: AnswerCache | None = None) -> None:
        self._s = settings
        # Scoped answer cache (R-37), off unless the `answer_cache` flag is on.
        self.answer_cache = answer_cache if answer_cache is not None else AnswerCache.from_env()
        self._orgs: dict[str, tuple[Settings, LLMClient, TokenCounter]] = {}
        self._lock = threading.Lock()
        self.client = self.client_for(
            None
        )  # the "*" entry: organizations without their own configuration
        # Query planning has its own chain (QUERY_MODEL, QUERY_FALLBACK_MODELS, then the answer chain), so this short
        # task runs on high-quota models and leaves the strong models' daily quota for answers.
        planner = settings.planner_settings()
        self.planner = LLMClient(pinned_settings(planner or settings, "query"))
        # RERANK_MODEL=llm: passages are scored by the answer models, weakest first; the gateway hands this to
        # retrieval (which imports no LLM client). Frozen MVP-only feature (DEV-21): with `llm_reranker` off no
        # question or passage goes to an LLM for ranking, and retrieval uses the fused order.
        self.reranker = (
            LLMReranker(settings)
            if settings.rerank_model == LLM_RERANK and feature_enabled("llm_reranker")
            else None
        )
        if settings.rerank_model == LLM_RERANK and self.reranker is None:
            log.warning(
                "RERANK_MODEL=llm is frozen (feature llm_reranker is off); using the fused ranking"
            )

    @property
    def configured(self) -> bool:
        return self.client.configured

    def _org(self, org_id: str | None) -> tuple[Settings, LLMClient, TokenCounter]:
        entry, _ = self._s.org_llm(org_id)
        with self._lock:
            if entry not in self._orgs:
                org = self._s.for_org(org_id)
                self._orgs[entry] = (
                    org,
                    LLMClient(pinned_settings(org, "answer")),
                    TokenCounter(org),
                )
            return self._orgs[entry]

    def client_for(self, org_id: str | None) -> LLMClient:
        """The answer client with the organization's provider, models and keys (R-50.1)."""
        return self._org(org_id)[1]

    def settings_for(self, org_id: str | None) -> Settings:
        """The organization's settings: provider, chain, keys, prompt budget and the 1,500-token output cap."""
        return self._org(org_id)[0]

    def plan_query(self, history: list[Turn], question: str, *, expand: bool) -> QueryPlan:
        """Standalone question and alternatives, for offline evaluation only: the query path never calls this (KD-13,
        task 13.9). Falls back to the question as asked if the model is unavailable or its output is unusable.
        Frozen MVP-only feature (DEV-21, part of `chats`): while the flag is off nothing is sent to an LLM."""
        if not feature_enabled("chats") or (not history and not expand):
            return QueryPlan(question, [], 0, 0)
        prompts = load_prompts()
        try:
            out = self.planner.generate_json(
                system=prompts.query_system,
                user=query_user_prompt(history[-MAX_HISTORY_TURNS:], question),
                schema=QUERY_SCHEMA,
            )
        except LLMError as exc:
            log.warning(
                "query planning unavailable (%s); searching with the question as asked", exc
            )
            return QueryPlan(question, [], 0, 0)
        # The corrected question (references resolved, spelling fixed, incidental details removed) is searched first;
        # the original question still goes to the answer model, with the note naming any detail that was removed.
        rewritten = " ".join(str(out.data.get("corrected_question", "")).split())
        standalone = rewritten if 3 <= len(rewritten) <= 1000 else question
        note = " ".join(str(out.data.get("keep_detail_note", "")).split())[:300]
        alternatives: list[str] = []
        if expand:
            seen = {standalone.casefold()}
            for item in out.data.get("queries") or []:
                alt = " ".join(str(item).split())
                if 3 <= len(alt) <= 500 and alt.casefold() not in seen:
                    seen.add(alt.casefold())
                    alternatives.append(alt)
        return QueryPlan(
            standalone,
            alternatives[:MAX_ALTERNATIVES],
            out.tokens_in,
            out.tokens_out,
            out.model,
            out.key_id,
            note,
        )

    def draft(  # noqa: PLR0913 - keyword-only options of one prompt
        self,
        question: str,
        sources: list[Source],
        *,
        history: list[Turn] | None = None,
        standalone: str | None = None,
        detail_note: str = "",
        identifiers: Iterable[str] = (),
        org_id: str | None = None,
        cache: CacheTicket | None = None,
    ) -> Draft:
        """`sources` come from `generation.ledger` (read under the requester's RLS); `identifiers` are the global
        IDs those rows carried, none of which may reach the model (R-31.4). `org_id` selects the organization's
        provider, keys and budget. With a `cache` ticket (taken after retrieval, R-37.1) a draft cached for the
        same scope, chunk set, prompt version, model chain and canonical question is returned without a model
        call; the caller validates it like any other draft (R-37.3)."""
        prompts = load_prompts()
        org, client, counter = self._org(org_id)
        budget = org.context_budget_tokens
        recent = (history or [])[-MAX_HISTORY_TURNS:]
        entry_key = ""
        if cache is not None:
            bucket = bucket_key(
                cache.scope,
                sources=sources,
                prompt_sha256=prompts.sha256,
                model="|".join(f"{p}:{m}" for p, m in client.chain),
                context=[
                    str(budget),
                    str(org.output_cap),
                    json.dumps([[t.question, t.answer] for t in recent]),
                    standalone or "",
                    detail_note,
                ],
            )
            entry_key = self.answer_cache.entry_key(cache, bucket, question)
            hit = self.answer_cache.get(cache, entry_key, question)
            if hit is not None and (cached := _from_cache(hit, sources, prompts.sha256)):
                return cached
        history_cost = sum(
            estimate_tokens(t.question) + min(estimate_tokens(t.answer), 250) for t in recent
        )
        fixed = (
            (
                estimate_tokens(prompts.answer_system)
                + estimate_tokens(question)
                + estimate_tokens(detail_note)
            )
            + history_cost
            + 250
        )
        fitted = fit_prompt(
            counter=counter,
            chain=client.chain,
            budget=budget,
            system=prompts.answer_system,
            sources=sources,
            build_user=lambda shown: answer_user_prompt(
                question, shown, recent, standalone, detail_note
            ),
            fixed_tokens=fixed,
            schema=ANSWER_SCHEMA,
            compression=org.llm_compression,
        )
        assert_alias_only(fitted.user, sources, identifiers)
        out = client.generate_json(
            system=prompts.answer_system,
            user=fitted.user,
            schema=ANSWER_SCHEMA,
            tokens=fitted.count.tokens,
        )
        if fitted.count.exact and not agrees(fitted.count.tokens, out.tokens_in):
            log.warning(
                "%s counted %d prompt tokens, provider reported %d (more than 1%% apart)",
                fitted.count.source,
                fitted.count.tokens,
                out.tokens_in,
            )
        return Draft(
            conform_answer(out.data),
            fitted.kept,
            [cid for cid, _ in fitted.dropped],
            out.tokens_in,
            out.tokens_out,
            out.model,
            prompts.sha256,
            out.key_id,
            fitted.count.tokens,
            tuple(fitted.compressed),
            cache_key=entry_key,
        )

    def cache_ticket(self, conn: Any, keys: FieldCipher, p: Principal) -> CacheTicket | None:
        """Today's cache rights for `p`; call in the scoped transaction that read the ledger. None: no cache."""
        return self.answer_cache.ticket(conn, keys, p)

    def remember(
        self, ticket: CacheTicket | None, question: str, draft: Draft, *, verified: bool
    ) -> None:
        """Cache a fresh draft whose every sentence passed the validator; a cached draft is never re-stored."""
        if ticket is None or draft.cached or not draft.cache_key or not verified:
            return
        self.answer_cache.put(
            ticket,
            draft.cache_key,
            question,
            {
                "data": draft.data,
                "kept": [s.alias for s in draft.sources],
                "dropped": draft.dropped_for_budget,
                "model": draft.model,
                "compressed": list(draft.compressed),
            },
        )
