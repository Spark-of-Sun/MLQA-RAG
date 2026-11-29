"""Prompt registry (blueprint 11.5, 11.7, R-49) and prompt-injection controls (R-39).

Lifecycle: every template under `prompts/` is listed in `prompts/registry.toml` with a version, the SHA-256 of each
file it reads, and the models that version is pinned to. `load_prompts()` fails closed (`PromptRegistryError`) when
a file's digest differs from the pinned one, when a template is not registered, or when a live prompt pins no
model: editing a template means bumping its version and its digest in the same change. Requests for a prompt go
only to the configured models that its version pins (`pinned_settings`); with none, generation is unconfigured.
A `retired = true` entry is still hashed but never loaded (the template of a removed call, kept until deleted).

Injection controls: document text, section labels, titles, earlier turns and the question are data. They sit in
delimited blocks (`<chunks>`, `<chunk>`, `<conversation>`, `<passages>`) and can neither open nor close one
(`defuse`, any case); attributes are HTML-escaped; the system prompts state the instruction hierarchy; the model
has no tools; and a draft that does not match `ANSWER_SCHEMA` is reduced to a refusal (`conform_answer`).
"""

from __future__ import annotations

import hashlib
import logging
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import cache
from html import escape
from pathlib import Path
from typing import Any

from lmqa_models.citations import is_alias
from lmqa_models.envfile import ROOT
from lmqa_models.rag import CANONICAL_REFUSAL, Source
from lmqa_models.settings import Settings, model_label

log = logging.getLogger(__name__)

PROMPTS = ROOT / "prompts"
TEMPLATE_DIRS = ("templates", "few_shot_examples")
LIVE_PROMPTS = ("answer", "answer_stream", "query", "rerank", "verify")
_STRUCTURAL = re.compile(r"<(\s*/?\s*)(chunks?|conversation|passages?)\b", re.IGNORECASE)

ANSWER_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "answerable": {"type": "BOOLEAN"},
        "sentences": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING"},
                    "citations": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "source": {"type": "STRING"},
                                "quote": {"type": "STRING"},
                            },
                            "required": ["source", "quote"],
                        },
                    },
                },
                "required": ["text", "citations"],
            },
        },
    },
    "required": ["answerable", "sentences"],
    "propertyOrdering": ["answerable", "sentences"],
}

QUERY_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "corrected_question": {"type": "STRING"},
        "queries": {"type": "ARRAY", "items": {"type": "STRING"}},
        "keep_detail_note": {"type": "STRING"},
    },
    "required": ["corrected_question", "queries", "keep_detail_note"],
    "propertyOrdering": ["corrected_question", "queries", "keep_detail_note"],
}


RERANK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "scores": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"id": {"type": "STRING"}, "score": {"type": "INTEGER"}},
                "required": ["id", "score"],
                "propertyOrdering": ["id", "score"],
            },
        }
    },
    "required": ["scores"],
}

# V6 entailment while `pinned_nli_validator` is off (generation.entailment); the schema of the removed
# VERIFY_ENTAILMENT pass.
VERIFY_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "verdicts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "claim": {"type": "INTEGER"},
                    "supported": {"type": "BOOLEAN"},
                    "reason": {"type": "STRING"},
                },
                "required": ["claim", "supported", "reason"],
                "propertyOrdering": ["claim", "supported", "reason"],
            },
        }
    },
    "required": ["verdicts"],
}


@dataclass(frozen=True)
class Turn:
    """One earlier exchange: the user's question and the released (verified) answer text."""

    question: str
    answer: str


class PromptRegistryError(RuntimeError):
    """`prompts/registry.toml` and the files under `prompts/` disagree (an unpinned edit, a missing or unregistered
    template, a live prompt without a model pin). Fails closed at load: no prompt is sent."""


@dataclass(frozen=True)
class PromptSet:
    answer_system: str
    answer_stream_system: str
    query_system: str
    sha256: str  # of the answer, streamed-answer and query prompts (recorded with every query)
    versions: dict[str, int]
    rerank_system: str = (
        ""  # chooses passages only; not part of `sha256`, so earlier answers keep their hash
    )
    models: dict[str, frozenset[str]] | None = None  # prompt -> pinned model labels (`model_label`)
    # V6 entailment (flag-off mode); not part of `sha256`, like `rerank_system`.
    verify_system: str = ""

    def pinned(self, name: str) -> frozenset[str]:
        return (self.models or {}).get(name, frozenset())


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_pinned(entry: dict[str, Any], key: str, name: str, root: Path) -> str:
    rel = entry.get(key)
    if not rel:
        return ""
    path = root / rel
    if not path.is_file():
        raise PromptRegistryError(f"[{name}] {key} = {rel!r} does not exist")
    pinned, actual = entry.get(f"{key}_sha256"), file_sha256(path)
    if pinned != actual:
        raise PromptRegistryError(
            f"[{name}] {rel} has sha256 {actual} but version {entry.get('version')} pins {pinned}; "
            "bump the version and pin the new digest in prompts/registry.toml"
        )
    return path.read_text(encoding="utf-8").strip()


def check_registry(registry: dict[str, Any], root: Path = PROMPTS) -> dict[str, str]:
    """Validate the registry against the files and return {prompt: system text}. Raises PromptRegistryError."""
    texts: dict[str, str] = {}
    registered: set[str] = set()
    for name, entry in registry.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("version"), int):
            raise PromptRegistryError(f"[{name}] needs an integer version")
        registered |= {entry[k] for k in ("system", "few_shot") if entry.get(k)}
        system = _read_pinned(entry, "system", name, root)
        if not system:
            raise PromptRegistryError(f"[{name}] has no system template")
        if entry.get("retired"):
            continue
        models = entry.get("models")
        if not models or not all(isinstance(m, str) and m for m in models):
            raise PromptRegistryError(f"[{name}] version {entry['version']} pins no model")
        if few_shot := _read_pinned(entry, "few_shot", name, root):
            system += "\n\n" + few_shot
        texts[name] = system
    on_disk = {
        p.relative_to(root).as_posix()
        for d in TEMPLATE_DIRS
        if (root / d).is_dir()
        for p in (root / d).rglob("*")
        if p.is_file()
    }
    if unregistered := sorted(on_disk - registered):
        raise PromptRegistryError(
            f"templates not in prompts/registry.toml: {', '.join(unregistered)}"
        )
    if missing := [n for n in LIVE_PROMPTS if n not in texts]:
        raise PromptRegistryError(
            f"prompts/registry.toml has no live entry for: {', '.join(missing)}"
        )
    return texts


@cache
def load_prompts() -> PromptSet:
    registry = tomllib.loads((PROMPTS / "registry.toml").read_text(encoding="utf-8"))
    texts = check_registry(registry)
    answer = texts["answer"].replace("{refusal}", CANONICAL_REFUSAL)
    stream = texts["answer_stream"].replace("{refusal}", CANONICAL_REFUSAL)
    query = texts["query"]
    digest = hashlib.sha256(f"{answer}\x00{stream}\x00{query}".encode()).hexdigest()
    live = {k: v for k, v in registry.items() if not v.get("retired")}
    return PromptSet(
        answer,
        stream,
        query,
        digest,
        {k: int(v["version"]) for k, v in live.items()},
        texts["rerank"],
        {k: frozenset(v["models"]) for k, v in live.items()},
        texts["verify"],
    )


def pinned_settings(settings: Settings, name: str) -> Settings:
    """`settings` with its model chain cut to the models prompt `name`'s version is pinned to, order kept. With no
    pinned model configured the chain is empty, so the client reports itself unconfigured and sends nothing."""
    allowed = load_prompts().pinned(name)
    chain = [(p, m) for p, m in settings.llm_chain if model_label(p, m) in allowed]
    if not chain:
        if settings.llm_chain:
            log.warning(
                "no configured model is pinned for prompt %r (configured: %s)",
                name,
                ", ".join(settings.llm_models),
            )
        return replace(settings, llm_model="", llm_fallback_models=())
    (provider, model), rest = chain[0], chain[1:]
    return replace(
        settings,
        llm_provider=provider,
        llm_model=model,
        llm_fallback_models=tuple(f"{p}:{m}" for p, m in rest),
    )


def conform_answer(data: Any) -> dict[str, Any]:
    """Output schema enforcement for buffered drafts: keep only the `ANSWER_SCHEMA` fields with the right types. A
    reply that is not the schema's shape becomes "not answerable" (the canonical refusal), so text outside the
    schema can never reach the validator or the user."""
    refusal: dict[str, Any] = {"answerable": False, "sentences": []}
    if not isinstance(data, dict) or not isinstance(data.get("answerable"), bool):
        return refusal
    items = data.get("sentences")
    if not isinstance(items, list):
        return refusal
    sentences: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return refusal
        cites = item.get("citations")
        if not isinstance(cites, list) or not all(
            isinstance(c, dict)
            and isinstance(c.get("source"), str)
            and isinstance(c.get("quote", ""), str)
            for c in cites
        ):
            return refusal
        sentences.append(
            {
                "text": item["text"],
                "citations": [{"source": c["source"], "quote": c.get("quote", "")} for c in cites],
            }
        )
    return {"answerable": data["answerable"], "sentences": sentences}


class PromptLeak(RuntimeError):
    """An assembled prompt contains a global identifier (chunk, document, organization, workspace or request ID)."""


def _chunk_block(s: Source) -> str:
    """`<chunk alias="chunk_3" doc="…" page="12-13" section="4.2">…</chunk>` (R-46.2). Only the request-local alias,
    the document title, pages and section are shown; the chunk and document IDs stay in the ledger (R-31.4)."""
    if not is_alias(s.alias):
        raise PromptLeak(f"chunk without a request-local alias: {s.alias!r}")
    attrs = f'alias="{s.alias}" doc="{escape(s.document_title)}"'
    if s.pages():
        attrs += f' page="{s.pages()}"'
    if s.section:
        attrs += f' section="{escape(s.section)}"'
    body = defuse(s.text)  # a document cannot open or close a delimiter
    return f"<chunk {attrs}>\n{body}\n</chunk>"


def defuse(text: str) -> str:
    """Data cannot open or close a prompt delimiter: `<chunk`, `</chunks`, `<conversation`, `</passage` and the
    like, in any case or spacing, lose their `<`."""
    return _STRUCTURAL.sub(lambda m: f"&lt;{m.group(1)}{m.group(2)}", text)


def assert_alias_only(
    prompt: str, sources: Iterable[Source], identifiers: Iterable[str] = ()
) -> None:
    """Fail closed if any global ID of the shown chunks (or any extra scope identifier, such as the organization,
    workspace and request IDs the ledger rows carried) appears anywhere in the prompt (R-31.4)."""
    forbidden = {i for s in sources for i in (s.chunk_id, s.document_id)} | set(identifiers)
    folded = prompt.casefold()
    if any(i and len(i) >= 8 and i.casefold() in folded for i in forbidden):
        raise PromptLeak("the assembled prompt contains a global identifier")


def _conversation_block(history: list[Turn]) -> str:
    def clean(text: str, limit: int) -> str:
        text = defuse(" ".join(text.split()))
        return text if len(text) <= limit else text[: limit - 1] + "…"

    lines = []
    for turn in history:
        lines.append(f"User: {clean(turn.question, 500)}")
        lines.append(f"Assistant: {clean(turn.answer, 900) or '(no verified answer)'}")
    return "<conversation>\n" + "\n".join(lines) + "\n</conversation>"


def reorder(items: list[Source]) -> list[Source]:
    """Most relevant at the start and the end, least relevant in the middle (blueprint 11.4 step 5)."""
    return items[0::2] + items[1::2][::-1]


def query_user_prompt(history: list[Turn], question: str) -> str:
    message = defuse(question.strip())
    if not history:
        return f"Latest message: {message}"
    return f"{_conversation_block(history)}\n\nLatest message: {message}"


def answer_user_prompt(
    question: str,
    sources: list[Source],
    history: list[Turn] | None = None,
    standalone: str | None = None,
    detail_note: str = "",
) -> str:
    blocks = "\n".join(_chunk_block(s) for s in reorder(sources))
    parts = []
    if history:
        parts.append(_conversation_block(history))
    parts.append(f"<chunks>\n{blocks}\n</chunks>")
    asked = f"Question: {defuse(question.strip())}"
    if standalone and standalone.strip().lower() != question.strip().lower():
        asked += f"\n(Standalone form of the question: {defuse(standalone.strip())})"
    if note := defuse(" ".join(detail_note.split()))[:300]:
        asked += f"\nNote from the search step: {note}"
    parts.append(asked)
    return "\n\n".join(parts)


def rerank_user_prompt(question: str, passages: list[str]) -> str:
    """Passages get request-local ids P1, P2, ...; a passage cannot close its own delimiter."""
    blocks = "\n".join(
        f'<passage id="P{i}">\n{defuse(p)}\n</passage>' for i, p in enumerate(passages, 1)
    )
    q = defuse(" ".join(question.split()))
    return f"Question: {q}\n\n<passages>\n{blocks}\n</passages>"


def entail_user_prompt(sentence: str, premises: Iterable[tuple[str, str]]) -> str:
    """One claim and the chunks it cites, by request-local alias; a chunk cannot close its own delimiter."""
    cited = dict(premises)  # citation order, each chunk once
    blocks = "\n".join(
        f'<chunk alias="{escape(a)}">\n{defuse(t)}\n</chunk>' for a, t in cited.items()
    )
    claim = defuse(" ".join(sentence.split()))
    aliases = ", ".join(escape(a) for a in cited)
    return f"<chunks>\n{blocks}\n</chunks>\n\nClaims:\nClaim 1 (cites {aliases}): {claim}"


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)
