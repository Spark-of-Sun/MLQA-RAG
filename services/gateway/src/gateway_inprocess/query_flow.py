"""Conversational, gated query release (blueprint 11.3 to 11.6).

  load the conversation (RLS: only the author can see it) -> write-ahead query row (state `streaming`; with `chats`
  on, the chat is created or touched here) -> multi-stage retrieval of the question as asked (no
  LLM query planning, KD-13) (hybrid search, re-ranking, relevance threshold, neighbours; RLS,
  aliases; the previous turn's cited passages stay available); retrieval writes the ledger for the query row, it is
  the only writer of `retrieval_records` (R-31.1, DEV-46) -> generation reads the ledger back under RLS and drafts
  (earlier turns are context only, never a source) -> citation validator (deterministic V1-V8; V6 by the pinned NLI
  model, or by LLM entailment that can only remove while `pinned_nli_validator` is off) -> V3 re-read of chunk
  hashes under RLS
  -> ONE transaction: query row completed (outcome, sealed result) + audit event
  -> commit -> only then release.

A sentence that fails any check never reaches the client; the client sees a visible "could not be verified"
marker. If any step fails, nothing is released and the write-ahead row is marked `failed` (fail closed); chat
history reads only `completed` rows.

Chats are a frozen MVP-only feature (DEV-21, flag `chats`, pending Q-04 and Q-39); LLM query planning is not on
the query path even with the flag on (task 13.9). While the flag is off every question stands alone (no history,
no chat row, `conversation_id` null) and a request naming a chat gets 404.

Questions, standalone questions, results and chat titles are stored sealed with the workspace content key
(question_ct, standalone_question_ct, result_ct, title_ct; lmqa_keys, R-51.3). Row IDs are chosen here, before the
insert, because each value's associated data names its row.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from typing import Any

import psycopg

import lmqa_audit
from citation_validator import (
    build_result,
    recheck_integrity,
    validate,
)
from gateway_inprocess.entailment import v6_judge
from generation import GenerationService, LLMError, Turn, load_ledger
from lmqa_db import Database, Scope
from lmqa_keys import Field, FieldCipher
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import BadRequest, NotFound, Unavailable
from lmqa_models.principal import Principal
from lmqa_models.quota import question as quota_question
from lmqa_models.quota import rotate
from lmqa_models.rag import Dropped, Source
from lmqa_models.settings import Settings
from retrieval import EmbeddingError, RetrievalService

RETRIEVAL_HEADROOM_TOKENS = 1500
HISTORY_TURNS = 4

log = logging.getLogger("gateway.query_flow")


def released_text(result: dict[str, Any]) -> str:
    """What the user actually saw: verified sentences and the refusal, never removed claims."""
    return " ".join(
        s["text"] for s in result.get("segments", []) if s.get("type") in {"sentence", "refusal"}
    )


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


QUERY_COLUMNS = "id, org_id, workspace_id, conversation_id, question_ct, standalone_question_ct, result_ct, created_at"


def open_query(keys: FieldCipher, scope: Any, row: dict[str, Any]) -> dict[str, Any]:
    """A queries row with question, standalone_question and result decrypted (ciphertext columns removed)."""
    item = dict(row)

    def field(purpose: str) -> Field:
        return Field.workspace(purpose, item["org_id"], item["workspace_id"], item["id"])

    item["question"] = keys.open(scope, field("query.question"), item.pop("question_ct"))
    item["standalone_question"] = keys.open(
        scope, field("query.standalone_question"), item.pop("standalone_question_ct", None)
    )
    item["result"] = keys.open_json(scope, field("query.result"), item.pop("result_ct")) or {}
    return item


def open_conversation(keys: FieldCipher, scope: Any, row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["title"] = keys.open(
        scope,
        Field.workspace("conversation.title", item["org_id"], item["workspace_id"], item["id"]),
        item.pop("title_ct"),
    )
    return item


def chat_title(question: str) -> str:
    q = " ".join(question.split())
    if len(q) <= 60:
        return q
    cut = q.rfind(" ", 0, 60)
    return q[: cut if cut > 30 else 60].rstrip(" ,;:") + "…"


class QueryFlow:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        retrieval: RetrievalService,
        generation: GenerationService,
        keys: FieldCipher,
    ) -> None:
        self._s = settings
        self._db = db
        self._retrieval = retrieval
        self._generation = generation
        self.keys = keys
        # V6 (entailment.py): the pinned NLI model with `pinned_nli_validator` on, else the LLM entailment judge
        # that can only remove. Both fail closed. No local model is loaded while the feature is off.
        self.nli = v6_judge(settings)

    # ------------------------------------------------------------------ ask
    def ask(
        self, p: Principal, question: str, conversation_id: str | None = None
    ) -> dict[str, Any]:
        # Each question gets the next number of the persistent counter; all its model and embedding calls start on
        # that number's key (question 1 the first key, question 2 the second, ...), then the others in order.
        with quota_question(self._s.quota()) as n:
            pending: list[str] = []  # the write-ahead query row, once it exists
            try:
                return self._ask(p, question, conversation_id, n, pending)
            except BaseException:
                if pending:
                    self._fail(p, pending[0])
                raise

    def _ask(  # noqa: C901, PLR0915 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        p: Principal,
        question: str,
        conversation_id: str | None,
        number: int,
        pending: list[str],
    ) -> dict[str, Any]:
        started = time.monotonic()
        q = " ".join(question.split())
        if not 3 <= len(q) <= 2000:
            raise BadRequest("Ask a question between 3 and 2,000 characters.")

        history: list[Turn] = []
        carry: list[str] = []
        if conversation_id and not feature_enabled("chats"):
            # Frozen MVP-only feature (DEV-21): with `chats` off a chat is as absent as an unlisted route.
            raise NotFound("Chat not found.")
        if conversation_id:
            with self._db.scoped(p.user_id) as scope:
                if (
                    scope.execute(
                        "select 1 from conversations where id = %s", [conversation_id]
                    ).fetchone()
                    is None
                ):
                    raise NotFound("Chat not found.")
                rows = [
                    open_query(self.keys, scope, r)
                    for r in scope.execute(
                        f"select {QUERY_COLUMNS} from queries where conversation_id = %s"  # noqa: S608 - constant
                        " and state = 'completed' order by created_at desc limit %s",
                        [conversation_id, HISTORY_TURNS],
                    ).fetchall()
                ]
            rows.reverse()
            history = [Turn(r["question"], released_text(r["result"])) for r in rows]
            if rows:
                carry = [c["chunk_id"] for c in rows[-1]["result"].get("citations", [])]

        timings: dict[str, int] = {}
        # No LLM call before retrieval (KD-13, task 13.9): the question is searched as asked; earlier turns only
        # reach the answer prompt, as context.
        standalone, tokens_in, tokens_out = q, 0, 0
        # Which model and key (by fingerprint) served each step, so usage can be traced to a project.
        calls: dict[str, str] = {}
        if keys := self._s.gemini_keys():
            calls["question"] = f"#{number} · starts on key {rotate(keys, number)[0][0]}"
        # The organization's provider, keys and prompt budget (R-50.1, DEV-31).
        org_id = p.membership.org_id if p.membership else None
        org = self._generation.settings_for(org_id)
        # Write-ahead query row: retrieval writes the ledger against it (R-31.1, DEV-46).
        qid, conv = self._begin(p, q, standalone, conversation_id)
        pending.append(qid)
        try:
            found = self._retrieval.retrieve(
                p,
                standalone,
                alternatives=[],
                budget_tokens=org.context_budget_tokens - RETRIEVAL_HEADROOM_TOKENS,
                carry_chunk_ids=carry,
                query_id=qid,
            )
        except EmbeddingError as exc:
            raise Unavailable(f"No answer was released: {exc}") from exc
        sources, dropped = found.sources, found.dropped
        retrieval_stats = dict(found.stats)

        ledger: dict[str, Source] = {}
        answerable, verdicts = False, []
        model, prompt_sha = self._generation.client_for(org_id).model, None
        # Generation reads the committed ledger and its chunk text back under the asker's RLS (R-31.2, R-31.4,
        # R-31.5); nothing but the query ID is handed over from retrieval.
        forbidden: frozenset[str] = frozenset()
        ticket = (
            None  # answer cache (R-37): only after retrieval, keyed by scope and ledger chunk set
        )
        if sources:
            with self._db.scoped(p.user_id) as scope:
                loaded = load_ledger(scope, self.keys, qid)
                ticket = self._generation.cache_ticket(scope, self.keys, p)
            sources, dropped = loaded.sources, dropped + loaded.dropped
            m = p.membership
            scope_ids = {p.user_id, *((m.org_id, m.workspace_id or "") if m else ())}
            forbidden = loaded.identifiers | scope_ids
        if sources:
            try:
                t = time.monotonic()
                draft = self._generation.draft(
                    q,
                    sources,
                    history=history,
                    standalone=standalone,
                    identifiers=forbidden,
                    org_id=org_id,
                    cache=ticket,
                )
                timings["draft_ms"] = _ms(t)
                calls["draft"] = f"{draft.model} · key {draft.key_id}"
                t = time.monotonic()
                ledger = {s.alias: s for s in draft.sources}
                dropped += [Dropped(cid, "token_budget", 0.0) for cid in draft.dropped_for_budget]
                tokens_in, tokens_out = tokens_in + draft.tokens_in, tokens_out + draft.tokens_out
                model, prompt_sha = draft.model, draft.prompt_sha256
                answerable, verdicts = validate(draft.data, ledger, self.nli)
                timings["verify_ms"] = _ms(t)
                verified = answerable and bool(verdicts) and all(v.ok for v in verdicts)
                self._generation.remember(ticket, q, draft, verified=verified)
            except LLMError as exc:
                raise Unavailable(f"No answer was released: {exc}") from exc
        try:
            return self._release(
                p,
                q,
                standalone,
                (qid, conv),
                ledger,
                dropped,
                answerable,
                verdicts,
                model,
                prompt_sha,
                tokens_in,
                tokens_out,
                started,
                {**retrieval_stats, **timings, "calls": calls},
            )
        except psycopg.errors.ForeignKeyViolation as exc:
            raise NotFound("This chat was deleted while the answer was being prepared.") from exc

    def _release(  # noqa: PLR0913, PLR0917 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        p: Principal,
        question: str,
        standalone: str,
        query: tuple[str, dict[str, Any] | None],
        ledger: dict[str, Source],
        dropped: list[Dropped],
        answerable: bool,
        verdicts: list[Any],
        model: str,
        prompt_sha: str | None,
        tokens_in: int,
        tokens_out: int,
        started: float,
        pipeline: dict[str, Any],
    ) -> dict[str, Any]:
        """Complete the write-ahead row `query` (query ID, chat or None) and append the audit event, in one
        transaction. The ledger is already there: retrieval wrote it."""
        m = p.membership
        assert m is not None
        qid, conv = query
        conv_id = str(conv["id"]) if conv is not None else None
        with self._db.scoped(p.user_id) as scope:
            current = self._retrieval.current_chunks(scope, [s.chunk_id for s in ledger.values()])
            recheck_integrity(verdicts, ledger, {cid: sha for cid, (_, sha) in current.items()})
            result = build_result(answerable, verdicts, ledger)
            latency = int((time.monotonic() - started) * 1000)
            result["stats"].update(
                {
                    "sources_considered": len(ledger),
                    "latency_ms": latency,
                    "model": model,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    # queries.prompt_sha256 is set only at insert; the write-ahead row keeps it in the sealed result
                    "prompt_sha256": prompt_sha,
                    "pipeline": pipeline,
                }
            )
            result["standalone_question"] = standalone
            row = scope.execute(
                "update queries set state = 'completed', outcome = %s, result_ct = %s, model = %s,"
                " tokens_in = %s, tokens_out = %s, latency_ms = %s where id = %s and state = 'streaming'"
                " returning id, created_at",
                [
                    result["outcome"],
                    self.keys.seal_json(
                        scope,
                        Field.workspace("query.result", m.org_id, m.workspace_id, qid),
                        result,
                    ),
                    model,
                    tokens_in,
                    tokens_out,
                    latency,
                    qid,
                ],
            ).fetchone()
            if row is None:  # the chat (and with it this row) was deleted meanwhile
                raise NotFound("This chat was deleted while the answer was being prepared.")
            query_id = str(row["id"])
            lmqa_audit.append(
                scope,
                org_id=m.org_id,
                workspace_id=m.workspace_id,
                actor_id=p.user_id,
                action="query.answered",
                target_type="query",
                target_id=query_id,
                payload={
                    "conversation_id": conv_id,
                    "question_sha256": hashlib.sha256(question.encode()).hexdigest(),
                    "released_sha256": hashlib.sha256(released_text(result).encode()).hexdigest(),
                    "outcome": result["outcome"],
                    "verified": result["stats"]["verified"],
                    "removed": result["stats"]["removed"],
                    "chunks": [s.chunk_id for s in ledger.values()],
                    "dropped": [{"chunk_id": d.chunk_id, "reason": d.reason} for d in dropped[:20]],
                    "prompt_sha256": prompt_sha,
                    "model": model,
                    # `calls` (which model and key served each step, as display text keyed by step, e.g.
                    # "question") stays in the sealed result only: audit metadata takes no free text (R-60.5).
                    "retrieval": {
                        k: v
                        for k, v in pipeline.items()
                        if k not in {"alternatives", "detail_note", "calls"}
                    },
                },
            )
        # Committed: the completed query row and its audit event (the ledger was written by retrieval). Only now is
        # anything released.
        texts = {s.chunk_id: s.text for s in ledger.values()}
        for c in result["citations"]:
            c["text"] = texts[c["chunk_id"]]
        result.update(
            {
                "id": query_id,
                "question": question,
                "created_at": row["created_at"].isoformat(),
                "conversation_id": conv_id,
                "conversation_title": conv["title"] if conv is not None else None,
            }
        )
        return result

    def _begin(
        self, p: Principal, question: str, standalone: str, conversation_id: str | None
    ) -> tuple[str, dict[str, Any] | None]:
        """The write-ahead query row (state `streaming`, outcome `refused`, empty sealed result) that retrieval's
        ledger rows reference. With `chats` on, the chat is created or touched in the same transaction."""
        m = p.membership
        assert m is not None and m.workspace_id is not None
        with self._db.scoped(p.user_id) as scope:
            # Frozen MVP-only feature (DEV-21): with `chats` off queries.conversation_id stays null.
            conv = (
                self._chat_row(scope, p, question, conversation_id)
                if feature_enabled("chats")
                else None
            )
            qid = str(uuid.uuid7())

            def field(purpose: str) -> Field:
                return Field.workspace(purpose, m.org_id, m.workspace_id, qid)

            scope.execute(
                "insert into queries (id, org_id, workspace_id, user_id, conversation_id, question_ct,"
                " standalone_question_ct, outcome, result_ct, delivery, state)"
                " values (%s, %s, %s, %s, %s, %s, %s, 'refused', %s, 'buffered', 'streaming')",
                [
                    qid,
                    m.org_id,
                    m.workspace_id,
                    p.user_id,
                    str(conv["id"]) if conv is not None else None,
                    self.keys.seal(scope, field("query.question"), question),
                    self.keys.seal(scope, field("query.standalone_question"), standalone),
                    self.keys.seal_json(scope, field("query.result"), {}),
                ],
            )
        return qid, conv

    def _fail(self, p: Principal, query_id: str) -> None:
        """Mark a write-ahead row that never completed; nothing was released for it."""
        try:
            with self._db.scoped(p.user_id) as scope:
                scope.execute(
                    "update queries set state = 'failed' where id = %s and state = 'streaming'",
                    [query_id],
                )
        except psycopg.Error:
            log.warning("could not mark query %s failed", query_id, exc_info=True)

    def _chat_row(
        self, scope: Scope, p: Principal, question: str, conversation_id: str | None
    ) -> dict[str, Any]:
        """The chat this question belongs to: created by its first question, otherwise touched (`chats` only)."""
        m = p.membership
        assert m is not None
        if conversation_id is not None:
            conv = scope.execute(
                "update conversations set updated_at = now() where id = %s"
                " returning id, org_id, workspace_id, title_ct",
                [conversation_id],
            ).fetchone()
            if conv is None:
                raise NotFound("Chat not found.")
            return open_conversation(self.keys, scope, conv)
        conv_id = str(uuid.uuid4())
        title = chat_title(question)
        conv = scope.execute(
            "insert into conversations (id, org_id, workspace_id, user_id, title_ct) values (%s, %s, %s, %s, %s)"
            " returning id",
            [
                conv_id,
                m.org_id,
                m.workspace_id,
                p.user_id,
                self.keys.seal(
                    scope,
                    Field.workspace("conversation.title", m.org_id, m.workspace_id, conv_id),
                    title,
                ),
            ],
        ).fetchone()
        if conv is None:
            raise NotFound("Chat not found.")
        conv = {"id": conv["id"], "title": title}
        lmqa_audit.append(
            scope,
            org_id=m.org_id,
            workspace_id=m.workspace_id,
            actor_id=p.user_id,
            action="conversation.created",
            target_type="conversation",
            target_id=conv["id"],
        )
        return conv

    # ------------------------------------------------------------------ re-open
    def with_current_citations(
        self, scope: Scope, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Stored answers with citation text re-read under RLS now: a revoked or changed source shows unavailable.
        `rows` are queries rows selected with QUERY_COLUMNS (sealed)."""
        rows = [open_query(self.keys, scope, r) for r in rows]
        results = [dict(r["result"]) for r in rows]
        ids = [c["chunk_id"] for res in results for c in res.get("citations", [])]
        current = self._retrieval.current_chunks(scope, ids)
        out = []
        for r, res in zip(rows, results, strict=True):
            for c in res.get("citations", []):
                chunk = current.get(c["chunk_id"])
                if chunk is None or chunk[1] != c.get("chunk_sha256"):
                    c["text"], c["unavailable"] = None, True
                else:
                    c["text"] = chunk[0]
            res.update(
                {
                    "id": str(r["id"]),
                    "question": r["question"],
                    "created_at": r["created_at"].isoformat(),
                    "conversation_id": str(r["conversation_id"]) if r["conversation_id"] else None,
                }
            )
            res.setdefault("standalone_question", r.get("standalone_question") or r["question"])
            out.append(res)
        return out

    def get(self, p: Principal, query_id: str) -> dict[str, Any] | None:
        with self._db.scoped(p.user_id) as scope:
            row = scope.execute(
                f"select {QUERY_COLUMNS} from queries where id = %s",  # noqa: S608 - constant
                [query_id],
            ).fetchone()
            return None if row is None else self.with_current_citations(scope, [row])[0]
