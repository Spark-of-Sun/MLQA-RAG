"""Typed settings (blueprint Appendix C names where one already existed)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote

from lmqa_models.contracts import feature_enabled
from lmqa_models.envfile import ROOT, merged_env
from lmqa_models.quota import (
    DEFAULT_LIMITS,
    Limits,
    QuotaTracker,
    fingerprint,
    parse_limits,
    tracker_for,
)

_PEPPER_KEY = re.compile(r"CODE_PEPPER_V[0-9]+")  # join-code pepper versions (R-16.2)
EMBEDDING_DIM = 768  # fixed by the schema: chunks.embedding vector(768)
# Answer chain on the Gemini free tier: the strongest models first (about 20 requests a day each),
# then the Flash-Lite models (about 500 a day each) so answers keep working when the daily quotas run out. Each model
# is tried on every key (GEMINI_API_KEYS) before the next model.
DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_FALLBACK_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
)
# Query planning (rewriting follow-ups, alternative phrasings) is a short task: high-quota Flash-Lite models, so it
# never spends the strong models' small daily quota.
DEFAULT_QUERY_MODEL = "gemini-3.5-flash-lite"
DEFAULT_QUERY_FALLBACK_MODELS = ("gemini-3.1-flash-lite", "gemini-2.5-flash-lite")
# Embeddings: each model has its own daily quota. Passages are embedded with the first model that has quota left,
# and a document always uses one model throughout; search embeds the question with every model in use.
DEFAULT_EMBEDDING_FALLBACK_MODELS = ("gemini-embedding-2",)
# Self-hosted default (KD-5, pending Q-06): 768 dimensions, so it fits chunks.embedding vector(768) without a migration.
DEFAULT_LOCAL_EMBEDDING_MODEL = "BAAI/bge-base-en-v1.5"
EMBEDDING_PROVIDERS = ("local", "gemini")
# RERANK_MODEL=llm: the answer models score passages instead of a local cross-encoder. By default they are tried in
# reverse order (Flash-Lite first, the strongest last), so re-ranking spends the high-quota models and leaves the
# strong models' small daily quota for answers. A shorter timeout: a slow model is skipped instead of stalling search.
LLM_RERANK = "llm"
RERANK_TIMEOUT_SECONDS = 20.0
# Hard output cap per model call (§10.4, §11.3, DEV-31): LLM_MAX_OUTPUT_TOKENS may lower it, never raise it.
MAX_OUTPUT_TOKENS_CAP = 1500
log = logging.getLogger(__name__)
_warned: set[str] = set()


@dataclass(frozen=True)
class OrgLLM:
    """One organization's answer provider (R-50.1, DEV-31): its provider, the models of that provider tried in order
    (same-provider fallback, for quota), the cross-provider fallbacks it opted into, its own keys and its prompt
    token budget. `keys` empty: the provider's global key setting; `budget_tokens` None: LLM_CONTEXT_BUDGET."""

    provider: str
    models: tuple[str, ...]
    fallbacks: tuple[tuple[str, str], ...] = ()
    keys: tuple[str, ...] = field(default=(), repr=False)
    budget_tokens: int | None = None


# Answer providers (blueprint 11.8 provider boundary). Embeddings: see embedding_provider_for (self-hosted default).
# kind: the wire protocol. base: default endpoint, overridable with <PROVIDER>_BASE_URL. key: the API key setting.
PROVIDERS: dict[str, dict[str, str | None]] = {
    "gemini": {
        "kind": "gemini",
        "base": "https://generativelanguage.googleapis.com/v1beta",
        "key": "GEMINI_API_KEY",
    },
    "anthropic": {
        "kind": "anthropic",
        "base": "https://api.anthropic.com/v1",
        "key": "ANTHROPIC_API_KEY",
    },
    "openai": {"kind": "openai", "base": "https://api.openai.com/v1", "key": "OPENAI_API_KEY"},
    "groq": {"kind": "openai", "base": "https://api.groq.com/openai/v1", "key": "GROQ_API_KEY"},
    "openrouter": {
        "kind": "openai",
        "base": "https://openrouter.ai/api/v1",
        "key": "OPENROUTER_API_KEY",
    },
    "deepseek": {
        "kind": "openai",
        "base": "https://api.deepseek.com/v1",
        "key": "DEEPSEEK_API_KEY",
    },
    "mistral": {"kind": "openai", "base": "https://api.mistral.ai/v1", "key": "MISTRAL_API_KEY"},
    "together": {
        "kind": "openai",
        "base": "https://api.together.xyz/v1",
        "key": "TOGETHER_API_KEY",
    },
    "ollama": {"kind": "openai", "base": "http://127.0.0.1:11434/v1", "key": None},
    # Any other OpenAI-compatible server (LM Studio, vLLM, a gateway): LLM_BASE_URL and LLM_API_KEY.
    "openai_compatible": {"kind": "openai", "base": None, "key": "LLM_API_KEY"},
}


DB_SERVICE_ROLES = (
    "svc_gateway",
    "svc_identity",
    "svc_ingestion",
    "svc_retrieval",
    "svc_generation",
    "svc_validator",
    "svc_audit_reader",
    "svc_reconciler",
    "svc_ops",
    "ops_metadata_ro",
)


class ConfigError(RuntimeError):
    """A required setting is missing. The message names the setting, never its value."""


@dataclass(frozen=True)
class Settings:
    app_env: str = "local"
    app_base_url: str = "http://localhost:3000"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    log_level: str = "INFO"

    # Auth0 authenticates; PostgreSQL authorizes (blueprint 1.2)
    auth0_domain: str | None = None
    auth0_audience: str | None = None  # API `main`: organization required once Organizations are on
    auth0_audience_onboarding: str | None = None  # API `onboarding`: organization denied
    auth0_organizations: bool = False  # AUTH0_ORGANIZATIONS=on: `main` tokens must carry an org_id
    auth0_claims_namespace: str = "https://claims.onekami.site"
    # Clients whose tokens the Gateway accepts (`azp`, R-22.2): the BFF, the auth harness and AUTH0_ALLOWED_CLIENTS.
    # Empty means no client is configured and `azp` is not checked (local tests with a fake verifier).
    auth0_allowed_clients: frozenset[str] = frozenset()

    # PostgreSQL: one container; roles lmqa_owner, lmqa_app and one svc_* role per service (no BYPASSRLS role)
    db_host: str = "localhost"
    db_port: int = 5434
    db_name: str = "lmqa"
    db_superuser_password: str | None = None
    db_owner_password: str | None = None
    db_app_password: str | None = None
    # Per-service roles (LMQA_DB_SVC_<NAME>_PASSWORD); pairs so the dataclass stays hashable and the repr stays clean.
    db_role_passwords: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    # Join codes (blueprint 7.6)
    code_pepper_id: str = "v1"
    code_pepper: str | None = None
    # Every configured version (CODE_PEPPER_V<n>), so codes hashed under an older version still verify.
    code_peppers: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    # Answer models (blueprint 11.8 provider boundary); embeddings stay on Gemini
    gemini_api_key: str | None = None  # the first of gemini_api_keys
    # One key per Google Cloud project, each with its own quota; requests rotate across them (GEMINI_API_KEYS).
    gemini_api_keys: tuple[str, ...] = ()
    model_limits: tuple[tuple[str, Limits], ...] = tuple(DEFAULT_LIMITS.items())
    quota_tracking: bool = (
        True  # count requests locally and skip a key/model before the provider refuses it
    )
    quota_file: Path = ROOT / "data" / "usage" / "quota.json"
    llm_provider: str = "gemini"
    llm_model: str = DEFAULT_MODEL
    # The resolved chain after the primary: models of llm_provider, or "provider:model". Loaded from the "*" entry of
    # LLM_ORG_MODELS / LLM_ORG_FALLBACKS (not a global setting any more); requests use `for_org(org_id)`.
    llm_fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS
    # Per-organization provider, models, cross-provider fallbacks, keys and budget (pairs org_id -> OrgLLM; "*"
    # matches every org). Empty: every organization uses the fields above, same provider only.
    llm_orgs: tuple[tuple[str, OrgLLM], ...] = ()
    llm_keys: tuple[
        tuple[str, str], ...
    ] = ()  # provider -> API key (pairs, so the dataclass stays hashable)
    llm_base_urls: tuple[tuple[str, str], ...] = ()  # provider -> endpoint
    llm_temperature: float | None = (
        None  # unset: the provider's default (some reasoning models accept no other)
    )
    llm_thinking_level: str | None = "low"  # Gemini only
    llm_max_output_tokens: int = MAX_OUTPUT_TOKENS_CAP
    llm_timeout_seconds: float = 40.0
    # Prompt tokens are counted by the provider's own counter (Gemini countTokens, Anthropic count_tokens) before
    # sending; off, or when the counter is unavailable, a conservative estimate is used (R-45.1).
    llm_token_count: bool = True
    # Guarded compression of verbose prose chunks that would otherwise be dropped for the budget (R-45.4).
    llm_compression: bool = True
    embedding_model: str = "gemini-embedding-001"
    embedding_fallback_models: tuple[str, ...] = DEFAULT_EMBEDDING_FALLBACK_MODELS
    # Embedding provider boundary (R-50 criterion 4, KD-5): self-hosted ("local") unless an organization is configured
    # for the third-party provider in EMBEDDING_ORG_PROVIDERS (pairs org_id -> provider; "*" matches every org).
    embedding_provider: str = "local"
    local_embedding_model: str = DEFAULT_LOCAL_EMBEDDING_MODEL
    embedding_org_providers: tuple[tuple[str, str], ...] = ()
    query_model: str | None = DEFAULT_QUERY_MODEL  # None: query planning uses the answer chain
    query_fallback_models: tuple[str, ...] = DEFAULT_QUERY_FALLBACK_MODELS

    # RAG (blueprint 11.3, 11.4)
    retrieval_top_k: int = 12  # passages kept for the answer, at most
    retrieval_prefetch: int = (
        100  # candidates per search channel and query (dense, full text, exact terms)
    )
    retrieval_neighbors: int = (
        1  # adjacent passages of the same section added around the best hits (0: off)
    )
    query_expansion: bool = (
        True  # also search with model-written alternative phrasings of the question
    )
    rerank_model: str | None = (
        "BAAI/bge-reranker-v2-m3"  # local cross-encoder, LLM_RERANK, or None: fused ranking
    )
    rerank_llm_models: tuple[
        str, ...
    ] = ()  # chain for LLM_RERANK; empty: the answer chain in reverse
    rerank_candidates: int = 40  # fused candidates the cross-encoder scores
    rerank_min_score: float = (
        0.05  # relevance probability a passage needs to be used (calibrate with make eval)
    )
    model_cache_dir: Path = ROOT / "data" / "models"
    context_budget_tokens: int = 12000

    # Limits
    upload_max_mb: int = 25
    queries_per_minute: int = 20
    data_dir: Path = ROOT / "data"

    # FRONTEND_VERBOSE_ERRORS: error bodies also carry status, code, endpoint and request_id (lmqa_models.errors).
    # load_settings() defaults it on for APP_ENV=local, off otherwise, and forces it off for APP_ENV=production.
    frontend_verbose_errors: bool = False

    def __repr__(self) -> str:  # never print secrets
        return (
            f"Settings(app_env={self.app_env!r}, db={self.db_host}:{self.db_port}/{self.db_name})"
        )

    def dsn(
        self,
        role: str,
        *,
        database: str | None = None,
        host: str | None = None,
        port: int | None = None,
    ) -> str:
        passwords = {
            "postgres": self.db_superuser_password,
            "lmqa_owner": self.db_owner_password,
            "lmqa_app": self.db_app_password,
            **dict(self.db_role_passwords),
        }
        password = passwords.get(role)
        if not password:
            raise ConfigError(f"Database password for role {role} is not set. Run: make setup")
        db = database or (self.db_name if role != "postgres" else "postgres")
        return f"postgresql://{role}:{quote(password, safe='')}@{host or self.db_host}:{port or self.db_port}/{db}"

    @property
    def auth0_issuer(self) -> str:
        if not self.auth0_domain:
            raise ConfigError("AUTH0_DOMAIN is not set")
        return f"https://{self.auth0_domain}/"

    @property
    def auth0_jwks_url(self) -> str:
        return f"{self.auth0_issuer}.well-known/jwks.json"

    @property
    def llm_chain(self) -> list[tuple[str, str]]:
        """(provider, model) pairs: the primary first, then fallbacks, without duplicates or empty models."""
        pairs = [(self.llm_provider, self.llm_model)] if self.llm_model else []
        for entry in self.llm_fallback_models:
            head, sep, rest = entry.partition(":")
            # "ollama:llama3.1:8b" names a provider; "llama3.1:8b" is a model of the primary provider.
            pairs.append(
                (head, rest) if sep and head in PROVIDERS and rest else (self.llm_provider, entry)
            )
        return list(dict.fromkeys(pairs))

    @property
    def llm_models(self) -> list[str]:
        """Human-readable chain, e.g. ['gemini-3.1-flash-lite', 'groq:llama-3.3-70b-versatile']."""
        return [model_label(p, m) for p, m in self.llm_chain]

    def llm_key(self, provider: str) -> str | None:
        if provider == "gemini":
            return self.gemini_api_key
        return dict(self.llm_keys).get(provider)

    def llm_base_url(self, provider: str) -> str | None:
        return dict(self.llm_base_urls).get(provider) or PROVIDERS.get(provider, {}).get("base")

    @property
    def output_cap(self) -> int:
        """Maximum output tokens for any model call: LLM_MAX_OUTPUT_TOKENS, never above 1,500 (DEV-31)."""
        return max(1, min(self.llm_max_output_tokens, MAX_OUTPUT_TOKENS_CAP))

    def org_llm(self, org_id: str | None) -> tuple[str, OrgLLM]:
        """(entry, config) for an organization: its own entry, else "*", else the fields of this Settings with
        cross-provider entries removed (they need an explicit LLM_ORG_FALLBACKS entry)."""
        orgs = dict(self.llm_orgs)
        key = str(org_id).lower() if org_id is not None else None
        if key is not None and key in orgs:
            return key, orgs[key]
        if "*" in orgs:
            return "*", orgs["*"]
        same = tuple(m for p, m in self.llm_chain if p == self.llm_provider)
        return "*", OrgLLM(self.llm_provider, same)

    def for_org(self, org_id: str | None) -> Settings:
        """These settings with the organization's provider, model chain, keys and budget (R-50.1). The chain is the
        organization's same-provider models, then only the cross-provider fallbacks it configured (DEV-31)."""
        _, org = self.org_llm(org_id)
        rest = [f"{org.provider}:{m}" for m in org.models[1:]]
        rest += [f"{p}:{m}" for p, m in org.fallbacks]
        kw: dict[str, object] = {
            "llm_provider": org.provider,
            "llm_model": org.models[0] if org.models else "",
            "llm_fallback_models": tuple(rest),
            "llm_max_output_tokens": self.output_cap,
        }
        if org.budget_tokens:
            kw["context_budget_tokens"] = org.budget_tokens
        if org.keys and org.provider == "gemini":
            kw["gemini_api_key"], kw["gemini_api_keys"] = org.keys[0], org.keys
        elif org.keys:
            kw["llm_keys"] = tuple({**dict(self.llm_keys), org.provider: org.keys[0]}.items())
        return replace(self, **kw)  # type: ignore[arg-type]

    @property
    def embedding_models(self) -> list[str]:
        return list(dict.fromkeys([self.embedding_model, *self.embedding_fallback_models]))

    def embedding_provider_for(self, org_id: str | None) -> str:
        """The organization's embedding provider: its EMBEDDING_ORG_PROVIDERS entry, else the "*" entry, else
        EMBEDDING_PROVIDER (default "local", self-hosted; no document text leaves the machine)."""
        configured = dict(self.embedding_org_providers)
        if org_id is not None and str(org_id).lower() in configured:
            return configured[str(org_id).lower()]
        return configured.get("*", self.embedding_provider)

    def planner_settings(self) -> Settings | None:
        """Settings for the query-planning client: the query model and its fallbacks, then the answer chain."""
        if not self.query_model:
            return None
        head, sep, rest = self.query_model.partition(":")
        provider, model = (
            (head, rest)
            if sep and head in PROVIDERS and rest
            else (self.llm_provider, self.query_model)
        )
        others = [*self.query_fallback_models, *(f"{p}:{m}" for p, m in self.llm_chain)]
        return replace(
            self, llm_provider=provider, llm_model=model, llm_fallback_models=tuple(others)
        )

    def reranker_settings(self) -> Settings:
        """Settings for the LLM re-ranking client: RERANK_LLM_MODELS, or the answer chain from the weakest model."""
        entries = list(self.rerank_llm_models) or [f"{p}:{m}" for p, m in reversed(self.llm_chain)]
        if not entries:
            return self
        head, sep, rest = entries[0].partition(":")
        provider, model = (
            (head, rest) if sep and head in PROVIDERS and rest else (self.llm_provider, entries[0])
        )
        return replace(
            self,
            llm_provider=provider,
            llm_model=model,
            llm_fallback_models=tuple(entries[1:]),
            llm_timeout_seconds=min(self.llm_timeout_seconds, RERANK_TIMEOUT_SECONDS),
        )

    def quota(self) -> QuotaTracker | None:
        """The process-wide local rate-limit tracker, or None when QUOTA_TRACKING is off or the frozen
        `quota_rotation` feature is off (DEV-21): then no counter file is read, written or flushed at exit."""
        if not self.quota_tracking or not feature_enabled("quota_rotation"):
            return None
        return tracker_for(dict(self.model_limits), self.quota_file)

    def gemini_keys(self) -> list[tuple[str, str]]:
        """(fingerprint, key) for every configured Gemini key, primary first. Fingerprints are safe to log. With the
        frozen `quota_rotation` feature off, only the primary key (GEMINI_API_KEY) is used."""
        keys = (
            self.gemini_api_keys if feature_enabled("quota_rotation") else self.gemini_api_keys[:1]
        )
        return [(fingerprint(k), k) for k in keys]

    def with_overrides(self, **kwargs: object) -> Settings:
        return replace(self, **kwargs)  # type: ignore[arg-type]


def model_label(provider: str, model: str) -> str:
    """Gemini models keep their plain names (as in earlier audit records); others are prefixed."""
    return model if provider == "gemini" else f"{provider}:{model}"


def _secret(env: dict[str, str], key: str | None) -> str | None:
    """A setting's value; empty and template placeholders such as <OPENAI_API_KEY> count as unset."""
    value = (env.get(key) or "").strip() if key else ""
    return None if not value or (value.startswith("<") and value.endswith(">")) else value


def _int(env: dict[str, str], key: str, default: int) -> int:
    try:
        return int(env.get(key, default))
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc


def allowed_clients(env: dict[str, str]) -> frozenset[str]:
    """Auth0 client IDs whose access tokens the Gateway accepts (`azp`, R-22.2). Placeholders count as unset."""
    ids = [_secret(env, k) for k in ("AUTH0_CLIENT_ID_BFF", "AUTH0_CLIENT_ID_HARNESS")]
    ids += [c.strip() for c in (_secret(env, "AUTH0_ALLOWED_CLIENTS") or "").split(",")]
    return frozenset(c for c in ids if c)


def _models(env: dict[str, str], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """A comma-separated model list; unset or empty means the default, `none` means no fallbacks."""
    value = (env.get(key) or "").strip()
    if not value:
        return default
    if value.lower() in {"none", "off"}:
        return ()
    return tuple(m.strip().removeprefix("models/") for m in value.split(",") if m.strip())


def _float(env: dict[str, str], key: str, default: float) -> float:
    try:
        return float(env.get(key, default))
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number") from exc


def _embedding_provider(value: str) -> str:
    provider = value.strip().lower()
    if provider not in EMBEDDING_PROVIDERS:
        raise ConfigError(f"embedding provider must be one of {', '.join(EMBEDDING_PROVIDERS)}")
    return provider


def parse_embedding_org_providers(raw: str) -> tuple[tuple[str, str], ...]:
    """EMBEDDING_ORG_PROVIDERS: comma-separated `org_id=provider` entries; `*=provider` applies to every org."""
    pairs: dict[str, str] = {}
    for item in raw.split(","):
        if not item.strip():
            continue
        org, sep, provider = item.partition("=")
        if not sep or not org.strip():
            raise ConfigError("EMBEDDING_ORG_PROVIDERS entries must be org_id=provider")
        pairs[org.strip().lower()] = _embedding_provider(provider)
    return tuple(sorted(pairs.items()))


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        log.warning(message)


def _org_pairs(env: dict[str, str], name: str) -> dict[str, str]:
    """`org_id=value` entries, comma-separated; `*` matches every organization (as EMBEDDING_ORG_PROVIDERS)."""
    pairs: dict[str, str] = {}
    for item in (env.get(name) or "").split(","):
        if not item.strip():
            continue
        org, sep, value = item.partition("=")
        if not sep or not org.strip() or not value.strip():
            raise ConfigError(f"{name} entries must be org_id=value")
        pairs[org.strip().lower()] = value.strip()
    return pairs


def _provider_name(value: str, setting: str) -> str:
    provider = value.strip().lower()
    if provider not in PROVIDERS:
        raise ConfigError(f"{setting}: provider must be one of: {', '.join(PROVIDERS)}")
    return provider


def _model_list(value: str) -> tuple[str, ...]:
    return tuple(m.strip().removeprefix("models/") for m in value.split("|") if m.strip())


def _fallback_list(value: str) -> tuple[tuple[str, str], ...]:
    out: list[tuple[str, str]] = []
    for entry in value.split("|"):
        head, sep, model = entry.strip().partition(":")
        if not entry.strip():
            continue
        if not sep or not model:
            raise ConfigError("LLM_ORG_FALLBACKS entries must be provider:model, separated by |")
        out.append((_provider_name(head, "LLM_ORG_FALLBACKS"), model.removeprefix("models/")))
    return tuple(out)


def _key_list(env: dict[str, str], value: str) -> tuple[str, ...]:
    """LLM_ORG_KEYS values name the variables that hold the keys (`|`-separated), so no key sits in a mapping."""
    keys: list[str] = []
    for name in (n.strip() for n in value.split("|")):
        if not name:
            continue
        key = _secret(env, name)
        if not key:
            raise ConfigError(f"LLM_ORG_KEYS names {name}, which is not set")
        keys.append(key)
    return tuple(dict.fromkeys(keys))


def _budget(value: str) -> int:
    try:
        budget = int(value)
    except ValueError as exc:
        raise ConfigError("LLM_ORG_BUDGETS values must be integers") from exc
    if budget < 1000:
        raise ConfigError("LLM_ORG_BUDGETS values must be at least 1000 tokens")
    return budget


def _legacy_models(env: dict[str, str], provider: str, model: str) -> tuple[str, ...]:
    """The "*" chain from the deprecated LLM_MODEL + LLM_FALLBACK_MODELS: same-provider entries only."""
    raw = (env.get("LLM_FALLBACK_MODELS") or "").strip()
    if not raw:
        fallbacks = DEFAULT_FALLBACK_MODELS if provider == "gemini" else ()
    elif raw.lower() in {"none", "off"}:
        fallbacks = ()
    else:
        fallbacks = tuple(m.strip().removeprefix("models/") for m in raw.split(",") if m.strip())
    same: list[str] = [model] if model else []
    other: list[str] = []
    for entry in fallbacks:
        head, sep, rest = entry.partition(":")
        if sep and head in PROVIDERS and rest:
            if head == provider:
                same.append(rest)
            else:
                other.append(entry)
        else:
            same.append(entry)
    if raw:
        chain = "|".join(dict.fromkeys(same))
        _warn_once(
            "LLM_FALLBACK_MODELS is deprecated and will be removed: it is read as "
            f"LLM_ORG_MODELS=*={chain}. Set that and delete LLM_FALLBACK_MODELS."
        )
    if other:
        _warn_once(
            f"LLM_FALLBACK_MODELS entries for another provider are not used ({', '.join(other)}): cross-provider "
            "fallback must be configured per organization in LLM_ORG_FALLBACKS (DEV-31)."
        )
    return tuple(dict.fromkeys(same))


def parse_llm_orgs(
    env: dict[str, str], provider: str, model: str
) -> tuple[tuple[str, OrgLLM], ...]:
    """Per-organization answer provider (R-50.1, DEV-31), from comma-separated `org_id=value` entries:

    LLM_ORG_PROVIDERS  org=provider                       default: LLM_PROVIDER
    LLM_ORG_MODELS     org=model|model|...                same-provider chain, primary first
    LLM_ORG_FALLBACKS  org=provider:model|...             cross-provider fallback, only where listed
    LLM_ORG_KEYS       org=ENV_VAR|ENV_VAR                variables holding the org's own keys
    LLM_ORG_BUDGETS    org=tokens                         prompt token budget; default LLM_CONTEXT_BUDGET

    An organization without an entry uses "*". A listed organization inherits "*" for models and keys only when
    it uses the same provider, inherits the "*" budget, and never inherits "*" fallbacks."""
    providers = {
        o: _provider_name(v, "LLM_ORG_PROVIDERS")
        for o, v in _org_pairs(env, "LLM_ORG_PROVIDERS").items()
    }
    models = {o: _model_list(v) for o, v in _org_pairs(env, "LLM_ORG_MODELS").items()}
    fallbacks = {o: _fallback_list(v) for o, v in _org_pairs(env, "LLM_ORG_FALLBACKS").items()}
    keys = {o: _key_list(env, v) for o, v in _org_pairs(env, "LLM_ORG_KEYS").items()}
    budgets = {o: _budget(v) for o, v in _org_pairs(env, "LLM_ORG_BUDGETS").items()}
    star_provider = providers.get("*", provider)
    if "*" in models:
        if (env.get("LLM_FALLBACK_MODELS") or "").strip():
            _warn_once(
                "LLM_FALLBACK_MODELS is ignored because LLM_ORG_MODELS has a * entry; delete it."
            )
        star_models = models["*"]
    elif star_provider == provider:
        star_models = _legacy_models(env, provider, model)
    else:
        raise ConfigError(
            "LLM_ORG_PROVIDERS sets * to another provider: set LLM_ORG_MODELS=*=model|..."
        )
    star = OrgLLM(
        star_provider, star_models, fallbacks.get("*", ()), keys.get("*", ()), budgets.get("*")
    )
    orgs = {"*": star}
    for org in sorted({*providers, *models, *fallbacks, *keys, *budgets} - {"*"}):
        p = providers.get(org, star.provider)
        same = p == star.provider
        if org not in models and not same:
            raise ConfigError(f"LLM_ORG_MODELS needs an entry for an organization on {p}")
        orgs[org] = OrgLLM(
            p,
            models.get(org) or star.models,
            fallbacks.get(org, ()),
            keys.get(org) or (star.keys if same else ()),
            budgets.get(org, star.budget_tokens),
        )
    for org, cfg in orgs.items():
        if org != "*" and not cfg.models:
            raise ConfigError(f"no answer model for organization entry {org!r}: set LLM_ORG_MODELS")
    return tuple(sorted(orgs.items()))


def _output_tokens(env: dict[str, str]) -> int:
    value = _int(env, "LLM_MAX_OUTPUT_TOKENS", MAX_OUTPUT_TOKENS_CAP)
    if value > MAX_OUTPUT_TOKENS_CAP:
        _warn_once(f"LLM_MAX_OUTPUT_TOKENS={value} is capped at {MAX_OUTPUT_TOKENS_CAP} (DEV-31)")
    return max(1, min(value, MAX_OUTPUT_TOKENS_CAP))


def _on(env: dict[str, str], key: str, default: bool = True) -> bool:
    value = (env.get(key) or "").strip().lower()
    return default if not value else value not in {"off", "false", "0", "no"}


def verbose_errors(env: dict[str, str]) -> bool:
    """FRONTEND_VERBOSE_ERRORS: default on for APP_ENV=local, off otherwise; always off for APP_ENV=production."""
    app_env = (env.get("APP_ENV") or "local").strip().lower()
    if app_env == "production":
        return False
    return _on(env, "FRONTEND_VERBOSE_ERRORS", default=app_env == "local")


def load_settings() -> Settings:
    env = merged_env()
    thinking = env.get("LLM_THINKING_LEVEL", "low").strip().lower()
    provider = (_secret(env, "LLM_PROVIDER") or "gemini").lower()
    if provider not in PROVIDERS:
        raise ConfigError(f"LLM_PROVIDER must be one of: {', '.join(PROVIDERS)}")
    model = (
        _secret(env, "LLM_MODEL") or (DEFAULT_MODEL if provider == "gemini" else "")
    ).removeprefix("models/")
    llm_orgs = parse_llm_orgs(env, provider, model)
    # The base fields are the "*" entry, so code without an organization (doctor, offline tools) never gets a
    # cross-provider chain that no organization configured.
    star = dict(llm_orgs)["*"]
    provider, model = star.provider, (star.models[0] if star.models else "")
    fallback_models = tuple(f"{provider}:{m}" for m in star.models[1:]) + tuple(
        f"{p}:{m}" for p, m in star.fallbacks
    )
    keys = tuple(
        (name, value)
        for name, spec in PROVIDERS.items()
        if name != "gemini" and (value := _secret(env, spec["key"]))
    )
    bases = {
        name: value for name in PROVIDERS if (value := _secret(env, f"{name.upper()}_BASE_URL"))
    }
    if value := _secret(env, "LLM_BASE_URL"):
        bases.setdefault("openai_compatible", value)
    rerank = (_secret(env, "RERANK_MODEL") or "BAAI/bge-reranker-v2-m3").strip()
    gemini_keys = list(
        dict.fromkeys(
            k
            for k in [
                _secret(env, "GEMINI_API_KEY") or _secret(env, "GOOGLE_API_KEY"),
                *((env.get("GEMINI_API_KEYS") or "").split(",")),
            ]
            if k and _secret({"k": k}, "k")
        )
    )
    gemini_keys = [k.strip() for k in gemini_keys if k.strip()]
    limits = dict(DEFAULT_LIMITS)
    if extra := _secret(env, "MODEL_LIMITS"):
        try:
            limits.update(parse_limits(extra))
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    query_model = _secret(env, "QUERY_MODEL") or (
        DEFAULT_QUERY_MODEL if provider == "gemini" else None
    )
    if query_model and query_model.lower() in {"off", "none", "same"}:
        query_model = None
    temperature = _secret(env, "LLM_TEMPERATURE")
    try:
        temp = float(temperature) if temperature else None
    except ValueError as exc:
        raise ConfigError("LLM_TEMPERATURE must be a number") from exc
    return Settings(
        app_env=env.get("APP_ENV", "local"),
        app_base_url=env.get("APP_BASE_URL", "http://localhost:3000").rstrip("/"),
        api_port=_int(env, "API_PORT", 8000),
        log_level=env.get("LOG_LEVEL", "INFO"),
        auth0_domain=(env.get("AUTH0_DOMAIN") or "").removeprefix("https://").rstrip("/") or None,
        auth0_audience=env.get("AUTH0_AUDIENCE_MAIN"),
        auth0_audience_onboarding=env.get("AUTH0_AUDIENCE_ONBOARDING") or None,
        auth0_organizations=(env.get("AUTH0_ORGANIZATIONS") or "off").strip().lower() == "on",
        auth0_claims_namespace=env.get(
            "AUTH0_CLAIMS_NAMESPACE", "https://claims.onekami.site"
        ).rstrip("/"),
        auth0_allowed_clients=allowed_clients(env),
        db_host=env.get("LMQA_DB_HOST", "localhost"),
        db_port=_int(env, "LMQA_DB_PORT", 5434),
        db_name=env.get("LMQA_DB_NAME", "lmqa"),
        db_superuser_password=env.get("LMQA_DB_SUPERUSER_PASSWORD"),
        db_owner_password=env.get("LMQA_DB_OWNER_PASSWORD"),
        db_app_password=env.get("LMQA_DB_APP_PASSWORD"),
        db_role_passwords=tuple(
            (role, value)
            for role in DB_SERVICE_ROLES
            if (value := _secret(env, f"LMQA_DB_{role.upper()}_PASSWORD"))
        ),
        code_pepper_id=env.get("CODE_PEPPER_ID", "v1"),
        code_pepper=env.get(f"CODE_PEPPER_{env.get('CODE_PEPPER_ID', 'v1').upper()}"),
        code_peppers=tuple(
            sorted(
                (key.removeprefix("CODE_PEPPER_").lower(), value)
                for key in env
                if _PEPPER_KEY.fullmatch(key) and (value := _secret(env, key))
            )
        ),
        gemini_api_key=gemini_keys[0] if gemini_keys else None,
        gemini_api_keys=tuple(gemini_keys),
        model_limits=tuple(limits.items()),
        quota_tracking=_on(env, "QUOTA_TRACKING"),
        quota_file=Path(env.get("QUOTA_FILE", str(ROOT / "data" / "usage" / "quota.json"))),
        llm_provider=provider,
        llm_model=model,
        llm_fallback_models=fallback_models,
        llm_orgs=llm_orgs,
        llm_keys=keys,
        llm_base_urls=tuple((k, v.rstrip("/")) for k, v in bases.items()),
        llm_temperature=temp,
        llm_thinking_level=None if thinking in {"", "off", "none"} else thinking,
        llm_max_output_tokens=_output_tokens(env),
        llm_timeout_seconds=float(env.get("LLM_TIMEOUT_SECONDS", "40")),
        llm_token_count=(env.get("LLM_PROMPT_COUNTER") or "provider").strip().lower() != "estimate",
        llm_compression=_on(env, "LLM_COMPRESSION"),
        embedding_model=env.get("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001").removeprefix(
            "models/"
        ),
        embedding_fallback_models=_models(
            env, "GEMINI_EMBEDDING_FALLBACK_MODELS", DEFAULT_EMBEDDING_FALLBACK_MODELS
        ),
        embedding_provider=_embedding_provider(env.get("EMBEDDING_PROVIDER") or "local"),
        local_embedding_model=env.get("LOCAL_EMBEDDING_MODEL") or DEFAULT_LOCAL_EMBEDDING_MODEL,
        embedding_org_providers=parse_embedding_org_providers(
            env.get("EMBEDDING_ORG_PROVIDERS", "")
        ),
        query_model=query_model,
        query_fallback_models=_models(
            env,
            "QUERY_FALLBACK_MODELS",
            DEFAULT_QUERY_FALLBACK_MODELS if provider == "gemini" else (),
        ),
        retrieval_top_k=_int(env, "RETRIEVAL_TOP_K", 12),
        retrieval_prefetch=_int(env, "RETRIEVAL_PREFETCH", 100),
        retrieval_neighbors=_int(env, "RETRIEVAL_NEIGHBORS", 1),
        query_expansion=_on(env, "QUERY_EXPANSION"),
        rerank_model=None
        if rerank.lower() in {"off", "none", "false", "0"}
        else (LLM_RERANK if rerank.lower() == LLM_RERANK else rerank),
        rerank_llm_models=_models(env, "RERANK_LLM_MODELS", ()),
        rerank_candidates=_int(env, "RERANK_CANDIDATES", 40),
        rerank_min_score=_float(env, "RERANK_MIN_SCORE", 0.05),
        model_cache_dir=Path(env.get("MODEL_CACHE_DIR", str(ROOT / "data" / "models"))),
        context_budget_tokens=_int(env, "LLM_CONTEXT_BUDGET", 12000),
        upload_max_mb=_int(env, "UPLOAD_MAX_MB", 25),
        queries_per_minute=_int(env, "QUERIES_PER_MINUTE", 20),
        data_dir=Path(env.get("LMQA_DATA_DIR", str(ROOT / "data"))),
        frontend_verbose_errors=verbose_errors(env),
    )
