"""Gated SSE delivery, the default for every answer once `sentence_streaming` is on (blueprint 4.4, 11.6, 17.3, D15;
KD-7, R-48, DEV-08).

    POST /v1/queries/stream    ->  text/event-stream

Delivery follows the workspace policy `on_fail` (R-48.1, R-48.2):
    strip (default)  sentence_gated: each sentence leaves as soon as its signed verdict verifies and its
                     `segment.released` commits; a failed sentence becomes the removal marker.
    regenerate       buffered: nothing leaves until one whole attempt validates; at most 2 regenerations, then the
                     query fails with a clear message. The released sentences still go through the same gate.

Events (each with `id: <seq>` so `Last-Event-ID` resumes):
    meta      {query_id, request_id}                    first, before any model call
    sentence  {seq, text, citations[], refusal}         a verified sentence, after its audit event committed
    stripped  {seq, marker, reason}                     a sentence that failed validation (marker and check code)
    done      {outcome, citations[], model, latency_ms, refusal?}   final; `refusal` when nothing was verified
    error     {detail}                                  the stream stopped; nothing after this was released

Write-ahead rule (R-48.7, R-48.8): `query.started` commits before retrieval; each `segment.released` commits (with
the query_segments row) before its sentence is sent; `query.completed` carries the sealed payload. If any audit
write fails, or `principal_version` moved since admission (R-28.6), the stream emits `error` and stops. The gateway
releases a sentence only with a verdict signed by the validator for this request and this exact text, and decides
only on the signed outcome (check_verdict, R-48.6). Heading verdicts verify but are withheld: they carry no claim,
and buffered answers drop them the same way (citation_validator.validator.build_result).

Admission (`admit`) runs before the response starts: question length (400), vector scope (403 when no filter can be
built, R-35.3) and the delivery policy, so refusals are HTTP statuses rather than SSE errors.

Revocation: the stream registers a cancel callback with the principal cache; a revocation message cuts the stream
within the SLO and the provider connection is closed (G3.4, G6.10).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import queue
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import psycopg

import lmqa_audit
from citation_validator.nli import EntailmentJudge
from citation_validator.streaming import (
    CHECK_CODES,
    SignedVerdict,
    StreamValidator,
    VerifiedVerdict,
    check_verdict,
)
from generation.ledger import load_ledger
from generation.streaming import (
    BudgetedPrompt,
    StreamError,
    StreamState,
    budget_prompt,
    stream_answer,
)
from lmqa_auth.context import ContextTokenError, Signer
from lmqa_db import Database, Scope
from lmqa_keys import Field, FieldCipher
from lmqa_models.contracts import feature_enabled
from lmqa_models.errors import BadRequest, Forbidden
from lmqa_models.principal import Principal
from lmqa_models.rag import CANONICAL_REFUSAL
from lmqa_models.settings import Settings
from retrieval.service import NO_FILTER_MESSAGE
from retrieval.vector_search import NoFilter, scope_of

log = logging.getLogger("gateway.stream")
HEARTBEAT_SECONDS = 15.0
STRIP_MARKER = "A claim in this answer could not be verified and was removed"  # R-48.4
REGENERATE_RETRIES = 2  # R-48.2
REGENERATE_EXHAUSTED = (
    "No verified answer could be produced for this question after 3 attempts. Nothing was released."
)
STOPPED = "No further text was released."
ON_FAIL = frozenset({"strip", "regenerate"})


def sse(event: str, data: dict[str, Any], event_id: int | None = None) -> bytes:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(data, separators=(",", ":"), default=str))
    return ("\n".join(lines) + "\n\n").encode()


class PrincipalChanged(ContextTokenError):
    """`principal_version` moved during the stream (role, status or workspace changed): abort (R-28.6)."""


class RegenerateExhaustedError(Exception):
    """`regenerate`: no attempt validated as a whole within the retry limit (R-48.2)."""


def failed_check(checks: dict[str, bool]) -> str:
    """The reason code of a stripped sentence: the first failing check in V1 to V8 order."""
    return next((c for c in CHECK_CODES if checks.get(c) is False), "unverified")


def _stored_checks(token: str) -> dict[str, bool]:
    """Check results from a stored verdict token, for the resumed marker only (it was verified before release)."""
    try:
        part = token.split(".")[1]
        claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        checks: dict[str, Any] = claims["checks"]
        return {str(k): bool(v) for k, v in checks.items()}
    except IndexError, KeyError, TypeError, ValueError, AttributeError:
        return {}


@dataclass(frozen=True)
class Admitted:
    """A new question, checked before the response starts."""

    question: str
    on_fail: str  # strip -> sentence_gated (default); regenerate -> buffered
    pv: int | None  # principal_version at admission; a change aborts the stream

    @property
    def delivery(self) -> str:
        return "buffered" if self.on_fail == "regenerate" else "sentence"


@dataclass
class _Run:
    """One request's release state."""

    qid: str
    request_id: str
    question: str
    pv: int | None
    ledger: dict[str, Any] = field(default_factory=dict[str, Any])
    released: list[str] = field(default_factory=list[str])  # text that left the system, in order
    answer: list[str] = field(
        default_factory=list[str]
    )  # every judged sentence of the delivered attempt
    tokens: list[str] = field(default_factory=list[str])  # verdict tokens of the delivered attempt
    citations: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    dropped: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    prompt_sha256: str | None = None
    content: int = 0
    stripped: int = 0
    refusals: int = 0
    attempts: int = 0

    @property
    def outcome(self) -> str:
        if self.content == 0:
            return "refused"
        return "partial" if self.stripped or self.refusals else "answered"


@dataclass
class StreamDeps:
    settings: Settings
    db: Database
    retrieval: Any  # retrieval.RetrievalService
    validator_signer: Signer
    trust_roots: dict[str, Any]  # root kid -> public key, for verdict verification
    register_stream: Callable[[str, Callable[[], None]], Callable[[], None]]
    keys: FieldCipher  # questions, results, segment text and chat titles are sealed (R-51.3)
    nli: EntailmentJudge | None = None  # V6 (gateway.entailment.v6_judge); None fails V6 closed
    # certificate kids revoked on `revocation:signer`; their verdicts no longer verify
    revoked_signers: set[str] = field(default_factory=set[str])
    on_fail: Callable[[str], str] | None = None  # workspace_id -> strip | regenerate; None: strip
    generate: Callable[[Settings, BudgetedPrompt, StreamState], Iterator[str]] = stream_answer


class SentenceStream:
    def __init__(self, deps: StreamDeps) -> None:
        self._d = deps

    def admit(self, p: Principal, question: str) -> Admitted:
        """Checks that must answer with an HTTP status: question length (400), vector scope (403, R-35.3, before
        anything is written or searched) and the workspace delivery policy (R-48.1, R-48.2)."""
        q = " ".join(question.split())
        if not 3 <= len(q) <= 2000:
            raise BadRequest("Ask a question between 3 and 2,000 characters.")
        m = p.membership
        assert m is not None and m.workspace_id
        on_fail = self._d.on_fail(m.workspace_id) if self._d.on_fail else "strip"
        if on_fail not in ON_FAIL:
            raise ValueError(f"unknown on_fail policy {on_fail!r}")
        with self._d.db.scoped(p.user_id) as scope:
            if getattr(self._d.retrieval, "vector_reader", None) is not None:
                try:
                    scope_of(scope)
                except NoFilter as exc:
                    log.warning("stream refused: %s", exc)
                    raise Forbidden(NO_FILTER_MESSAGE) from exc
            pv = self._pv(scope)
        return Admitted(q, on_fail, pv)

    def run(self, p: Principal, admitted: Admitted) -> Iterator[bytes]:
        m = p.membership
        assert m is not None and m.workspace_id
        q = admitted.question
        request_id = str(uuid.uuid4())
        state = StreamState()
        unregister = self._d.register_stream(p.user_id, state.cancel.set)
        started = time.monotonic()
        run: _Run | None = None
        try:
            # 1. write-ahead: the query row and query.started commit before anything else happens
            keys = self._d.keys
            with self._d.db.scoped(p.user_id) as scope:
                # A chat row only while the frozen `chats` feature is on (DEV-21); otherwise conversation_id is null.
                conv_id = str(uuid.uuid4()) if feature_enabled("chats") else None
                if conv_id:
                    scope.execute(
                        "insert into conversations (id, org_id, workspace_id, user_id, title_ct)"
                        " values (%s, %s, %s, %s, %s)",
                        [
                            conv_id,
                            m.org_id,
                            m.workspace_id,
                            p.user_id,
                            keys.seal(
                                scope,
                                Field.workspace(
                                    "conversation.title", m.org_id, m.workspace_id, conv_id
                                ),
                                q[:80],
                            ),
                        ],
                    )
                qid = str(uuid.uuid7())
                scope.execute(
                    "insert into queries (id, org_id, workspace_id, user_id, question_ct, outcome, result_ct,"
                    " conversation_id, request_id, delivery, state) values (%s, %s, %s, %s, %s, 'refused', %s,"
                    " %s, %s, %s, 'streaming')",
                    [
                        qid,
                        m.org_id,
                        m.workspace_id,
                        p.user_id,
                        keys.seal(scope, self._field("query.question", m, qid), q),
                        keys.seal_json(scope, self._field("query.result", m, qid), {}),
                        conv_id,
                        request_id,
                        admitted.delivery,
                    ],
                )
                lmqa_audit.append(
                    scope,
                    org_id=m.org_id,
                    workspace_id=m.workspace_id,
                    actor_id=p.user_id,
                    action="query.started",
                    target_type="query",
                    target_id=qid,
                    payload={
                        "request_id": request_id,
                        "delivery": admitted.delivery,
                        "on_fail": admitted.on_fail,
                    },
                )
            run = _Run(qid, request_id, q, admitted.pv)
            yield sse("meta", {"query_id": qid, "request_id": request_id})

            # 2. retrieval under RLS; retrieval itself writes the ledger for this query row (R-31.1, DEV-46). The
            # organization's provider, keys and prompt budget apply from here on (R-50.1, DEV-31).
            org = self._d.settings.for_org(m.org_id)
            self._d.retrieval.retrieve(
                p, q, alternatives=[], budget_tokens=org.context_budget_tokens, query_id=qid
            )
            # 3. generation reads the committed ledger and the chunk text back under the asker's RLS (R-31.2, R-31.5)
            with self._d.db.scoped(p.user_id) as scope:
                loaded = load_ledger(scope, self._d.keys, qid)
            run.dropped = [{"chunk_id": d.chunk_id, "reason": d.reason} for d in loaded.dropped]
            if loaded.sources:
                # 4. budgeted prompt (aliases only), then gated or buffered delivery
                prompt = budget_prompt(
                    org, q, loaded.sources, identifiers=loaded.identifiers | {request_id}
                )
                run.ledger = {s.alias: s for s in prompt.kept}
                run.prompt_sha256 = prompt.prompt_sha256
                run.dropped += [{"chunk_id": cid, "reason": why} for cid, why in prompt.dropped]
                yield from self._deliver(p, run, org, prompt, state, admitted.on_fail)
            yield from self._finish(p, run, state, started, admitted.delivery)
        except RegenerateExhaustedError:
            log.warning("regenerate: no attempt validated")
            self._fail(p, run)
            yield sse("error", {"detail": REGENERATE_EXHAUSTED})
        except (StreamError, ContextTokenError) as exc:
            log.warning("stream stopped: %s", type(exc).__name__)
            self._fail(p, run)
            yield sse("error", {"detail": STOPPED})
        except Exception:
            log.exception("stream failed")
            self._fail(p, run)
            yield sse("error", {"detail": STOPPED})
            raise
        finally:
            state.cancel.set()
            unregister()

    @staticmethod
    def _field(purpose: str, m: Any, object_id: str) -> Field:
        return Field.workspace(purpose, m.org_id, m.workspace_id, object_id)

    @staticmethod
    def _pv(scope: Scope) -> int | None:
        row = scope.execute("select app_principal_version() as pv").fetchone()
        return None if row is None or row["pv"] is None else int(row["pv"])

    def _check_pv(self, scope: Scope, pv: int | None) -> None:
        if self._pv(scope) != pv:
            raise PrincipalChanged("principal_version changed during the stream")

    def _deliver(  # noqa: PLR0913, PLR0917 - one linear flow; splitting it is a DEV-33 follow-up
        self,
        p: Principal,
        run: _Run,
        org: Settings,
        prompt: BudgetedPrompt,
        state: StreamState,
        on_fail: str,
    ) -> Iterator[bytes]:
        """strip: each sentence is released as soon as its verdict verifies (R-48.1). regenerate: verdicts are
        verified and held; only an attempt with no failing sentence is released, with at most REGENERATE_RETRIES
        further attempts (R-48.2). Sequence numbers run on across attempts, so a verdict from a discarded
        attempt can never verify at a released position."""

        def current_hashes(chunk_ids: list[str]) -> dict[str, str]:
            with self._d.db.scoped(p.user_id) as scope:
                rows = scope.execute(
                    "select id, text_sha256 from chunks where id = any(%s::uuid[])", [chunk_ids]
                ).fetchall()
            return {str(r["id"]): str(r["text_sha256"]) for r in rows}

        gated = on_fail != "regenerate"
        seq = 0
        for _ in range(1 if gated else 1 + REGENERATE_RETRIES):
            run.attempts += 1
            validator = StreamValidator(
                run.request_id,
                run.ledger,
                current_hashes,
                self._d.validator_signer,
                nli=self._d.nli,
                seq=seq,
            )
            held: list[tuple[int, SignedVerdict, bool]] = []
            deltas = self._pump(self._d.generate(org, prompt, state), state)
            for verdict in self._verdicts(validator, deltas):
                if verdict is None:
                    yield b": keep-alive\n\n"
                    continue
                seq += 1
                if gated:
                    yield from self._release(p, run, seq, verdict)
                else:
                    held.append((seq, verdict, self._verify(run, seq, verdict).releasable))
            if gated:
                return
            if all(ok for _, _, ok in held):
                for n, verdict, _ in held:
                    yield from self._release(p, run, n, verdict)
                return
            log.info("regenerate: attempt %d did not validate", run.attempts)
        raise RegenerateExhaustedError

    @staticmethod
    def _verdicts(
        validator: StreamValidator, deltas: Iterator[str | None]
    ) -> Iterator[SignedVerdict | None]:
        for item in deltas:
            if item is None:
                yield None
                continue
            yield from validator.feed(item)
        yield from validator.finish()

    @staticmethod
    def _pump(source: Iterator[str], state: StreamState) -> Iterator[str | None]:  # noqa: C901 - one linear flow; splitting it is a DEV-33 follow-up
        """Run the provider stream in a thread so heartbeats and cancellation do not wait for the model."""
        q: queue.Queue[tuple[str, Any]] = queue.Queue(
            maxsize=256
        )  # bounded: backpressure on the provider

        def work() -> None:
            try:
                for delta in source:
                    if state.cancel.is_set():
                        break
                    q.put(("delta", delta))
                q.put(("end", None))
            except Exception as exc:
                q.put(("error", exc))

        threading.Thread(target=work, name="generation-stream", daemon=True).start()
        while True:
            try:
                kind, value = q.get(timeout=HEARTBEAT_SECONDS)
            except queue.Empty:
                if state.cancel.is_set():
                    raise StreamError("cancelled") from None
                yield None
                continue
            if kind == "end":
                return
            if kind == "error":
                raise StreamError("generation failed") from value
            if state.cancel.is_set():
                raise StreamError("cancelled")
            yield value

    def _verify(self, run: _Run, seq: int, verdict: SignedVerdict) -> VerifiedVerdict:
        """Chain, signature, request, seq, hash, outcome, checks and citations; VerdictError otherwise (R-48.6)."""
        return check_verdict(
            verdict,
            request_id=run.request_id,
            roots=self._d.trust_roots,
            seq=seq,
            revoked=self._d.revoked_signers,
        )

    def _release(
        self, p: Principal, run: _Run, seq: int, verdict: SignedVerdict
    ) -> Iterator[bytes]:
        m = p.membership
        assert m is not None
        # Every verdict, passing or failing, must verify before any database scope opens (fail closed). The decision
        # below reads only the signed outcome.
        signed = self._verify(run, seq, verdict)
        run.tokens.append(verdict.token)
        run.answer.append(verdict.text)
        if signed.outcome == "heading":
            return  # verified, withheld: a heading carries no claim (see the module docstring)
        ok = signed.releasable
        kind = "refusal" if signed.outcome == "refusal" else ("sentence" if ok else "stripped")
        reason = None if ok else failed_check(signed.checks)
        with self._d.db.scoped(p.user_id) as scope:
            self._check_pv(scope, run.pv)
            event_id = lmqa_audit.append(
                scope,
                org_id=m.org_id,
                workspace_id=m.workspace_id,
                actor_id=p.user_id,
                action="segment.released",
                target_type="query",
                target_id=run.qid,
                payload={
                    "seq": seq,
                    "kind": kind,
                    "sha256": verdict.sha256,
                    "request_id": run.request_id,
                    "failed_check": reason,
                },
            )
            scope.execute(
                "insert into query_segments (query_id, seq, org_id, workspace_id, user_id, kind, text_ct,"
                " text_sha256, verdict, citations, audit_event_id)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)",
                [
                    run.qid,
                    seq,
                    m.org_id,
                    m.workspace_id,
                    p.user_id,
                    kind,
                    self._d.keys.seal(
                        scope, self._field("segment.text", m, f"{run.qid}:{seq}"), verdict.text
                    )
                    if ok
                    else None,
                    verdict.sha256,
                    verdict.token,
                    json.dumps(verdict.citations),
                    event_id,
                ],
            )
        # Committed: only now does anything about this sentence leave the system (R-48.7).
        if not ok:
            run.stripped += 1
            yield sse("stripped", {"seq": seq, "marker": STRIP_MARKER, "reason": reason}, seq)
            return
        if kind == "refusal":
            run.refusals += 1
        else:
            run.content += 1
        run.released.append(verdict.text)
        cites = []
        for c in verdict.citations:
            src = run.ledger[c["alias"]]
            entry = run.citations.setdefault(
                c["chunk_id"],
                {
                    "number": len(run.citations) + 1,
                    "chunk_id": c["chunk_id"],
                    "document_id": src.document_id,
                    "document_title": src.document_title,
                    "section": src.section,
                    "pages": src.pages(),
                },
            )
            cites.append(
                {"number": entry["number"], "chunk_id": c["chunk_id"], "spans": c["spans"]}
            )
        yield sse(
            "sentence",
            {"seq": seq, "text": verdict.text, "citations": cites, "refusal": kind == "refusal"},
            seq,
        )

    def _finish(
        self, p: Principal, run: _Run, state: StreamState, started: float, delivery: str
    ) -> Iterator[bytes]:
        m = p.membership
        assert m is not None
        outcome = run.outcome
        digest = hashlib.sha256("\n".join(run.released).encode()).hexdigest()
        latency = int((time.monotonic() - started) * 1000)
        citations = list(run.citations.values())
        result = {
            "outcome": outcome,
            "sentences": run.released,
            "citations": citations,
            "delivery": delivery,
        }
        with self._d.db.scoped(p.user_id) as scope:
            self._check_pv(scope, run.pv)
            scope.execute(
                "update queries set state = 'completed', outcome = %s, result_ct = %s, released_sha256 = %s,"
                " model = %s, tokens_in = %s, tokens_out = %s, latency_ms = %s where id = %s",
                [
                    outcome,
                    self._d.keys.seal_json(scope, self._field("query.result", m, run.qid), result),
                    digest,
                    state.model or None,
                    state.tokens_in,
                    state.tokens_out,
                    latency,
                    run.qid,
                ],
            )
            lmqa_audit.append(
                scope,
                org_id=m.org_id,
                workspace_id=m.workspace_id,
                actor_id=p.user_id,
                action="query.completed",
                target_type="query",
                target_id=run.qid,
                payload={
                    "request_id": run.request_id,
                    "outcome": outcome,
                    "delivery": delivery,
                    "attempts": run.attempts,
                    "released_sha256": digest,
                    "verdicts": [hashlib.sha256(t.encode()).hexdigest() for t in run.tokens],
                    "prompt_sha256": run.prompt_sha256,
                    "model": state.model or None,
                },
                # Sealed payload (R-48.7): question, chunk references, full answer, verdicts, prompt hash, tokens,
                # dropped chunks, the released text's hash and the verdict signatures.
                content={
                    "question": run.question,
                    "chunks": [
                        {"alias": s.alias, "chunk_id": s.chunk_id, "sha256": s.sha256}
                        for s in run.ledger.values()
                    ],
                    "answer": run.answer,
                    "released": run.released,
                    "released_sha256": digest,
                    "verdicts": run.tokens,
                    "prompt_sha256": run.prompt_sha256,
                    "tokens_in": state.tokens_in,
                    "tokens_out": state.tokens_out,
                    "dropped": run.dropped,
                    "attempts": run.attempts,
                },
            )
        done: dict[str, Any] = {
            "outcome": outcome,
            "citations": citations,
            "model": state.model,
            "latency_ms": latency,
        }
        if outcome == "refused":
            done["refusal"] = CANONICAL_REFUSAL  # R-48.4: no verified answer -> final refusal
        yield sse("done", done)

    def _fail(self, p: Principal, run: _Run | None) -> None:
        """Mark a write-ahead row that never completed; nothing more was released for it."""
        if run is None:
            return
        try:
            with self._d.db.scoped(p.user_id) as scope:
                scope.execute(
                    "update queries set state = 'failed' where id = %s and state = 'streaming'",
                    [run.qid],
                )
        except psycopg.Error:
            log.warning("could not mark query %s failed", run.qid, exc_info=True)

    def resume(self, p: Principal, query_id: str, after: int) -> Iterator[bytes]:
        """Replay only released and audited segments after `after` (G7.11)."""
        with self._d.db.scoped(p.user_id) as scope:
            keys = self._d.keys
            rows = [
                {
                    **r,
                    "text": keys.open(
                        scope,
                        Field.workspace(
                            "segment.text", r["org_id"], r["workspace_id"], f"{query_id}:{r['seq']}"
                        ),
                        r["text_ct"],
                    ),
                }
                for r in scope.execute(
                    "select seq, kind, text_ct, verdict, citations, org_id, workspace_id from query_segments"
                    " where query_id = %s and seq > %s order by seq",
                    [query_id, after],
                ).fetchall()
            ]
            q = scope.execute(
                "select id, org_id, workspace_id, state, outcome, result_ct from queries where id = %s",
                [query_id],
            ).fetchone()
            if q is not None:
                q = {
                    **q,
                    "result": keys.open_json(
                        scope,
                        Field.workspace("query.result", q["org_id"], q["workspace_id"], q["id"]),
                        q["result_ct"],
                    ),
                }
        for r in rows:
            if r["kind"] == "stripped":
                reason = failed_check(_stored_checks(str(r["verdict"])))
                yield sse(
                    "stripped",
                    {"seq": r["seq"], "marker": STRIP_MARKER, "reason": reason},
                    r["seq"],
                )
            else:
                yield sse(
                    "sentence",
                    {
                        "seq": r["seq"],
                        "text": r["text"],
                        "citations": r["citations"],
                        "refusal": r["kind"] == "refusal",
                    },
                    r["seq"],
                )
        if q and q["state"] == "completed":
            done: dict[str, Any] = {
                "outcome": q["outcome"],
                "citations": (q["result"] or {}).get("citations", []),
            }
            if q["outcome"] == "refused":
                done["refusal"] = CANONICAL_REFUSAL
            yield sse("done", done)
