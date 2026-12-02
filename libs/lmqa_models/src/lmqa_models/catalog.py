"""Configuration catalog and the production policy check (R-99, blueprint Appendix C, §19.1 R7, G2.10, G11.1).

`CATALOG` lists every setting the platform reads: its name (a family uses a `<PLACEHOLDER>`, e.g.
`PG_DSN_ORG_<ORGID>`), type, code default, allowed range, the production minimum and whether it is a secret. Defaults
are the code defaults (`lmqa_models.settings`, `lmqa_models.infra`, `lmqa_models.policy`, `gateway.clients.base`,
`lmqa_auth.service_app`), never values from `.env`; a secret's default is always empty.

`production_violations` evaluates the production minimums and returns setting NAMES with the rule they break, never
their values. `enforce_production` raises ConfigError when APP_ENV=production and any minimum is violated, so the
gateway refuses to start (fail closed); `make doctor` reports the same list.

    uv run --frozen python -m lmqa_models.catalog check   # exit 1 when APP_ENV=production violates a minimum
    uv run --frozen python -m lmqa_models.catalog list    # the catalog as a table (no values from .env)
"""

from __future__ import annotations

import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from lmqa_models.contracts import CONTRACTS
from lmqa_models.envfile import merged_env
from lmqa_models.policy import MINIMUMS, Policy, load_policy
from lmqa_models.settings import (
    DB_SERVICE_ROLES,
    DEFAULT_LOCAL_EMBEDDING_MODEL,
    DEFAULT_MODEL,
    DEFAULT_QUERY_MODEL,
    EMBEDDING_PROVIDERS,
    MAX_OUTPUT_TOKENS_CAP,
    PROVIDERS,
    ConfigError,
)

OFF = {"off", "false", "0", "no"}
# Deployables the gateway calls over SERVICE_TRANSPORT=http and their default ports (lmqa_auth.service_app).
SERVICE_URL_PORTS = {
    "identity": 8005,
    "ingestion": 8001,
    "retrieval": 8002,
    "generation": 8003,
    "citation_validator": 8004,
    "audit": 8007,
    "answers": 8008,
}
# Flags the design requires on in production. None today: every flag in contracts/features.toml is production scope
# that is enabled only once its gates attest (R-93), so production may not force one on with FEATURE_<NAME>.
PRODUCTION_REQUIRED_FLAGS: tuple[str, ...] = ()


@dataclass(frozen=True)
class Setting:
    name: str
    type: str  # str | int | float | bool (on/off) | enum | csv | url | path
    default: str = ""  # the code default; empty: unset
    allowed: str = ""
    production: str = ""  # the production policy minimum enforced by production_violations
    secret: bool = False
    group: str = ""


def _s(
    group: str, name: str, type_: str, default: object = "", allowed: str = "", **kw: object
) -> Setting:
    return Setting(name, type_, str(default), allowed, group=group, **kw)  # type: ignore[arg-type]


def _secret(group: str, name: str, allowed: str = "") -> Setting:
    return Setting(name, "str", "", allowed, secret=True, group=group)


def _feature_specs() -> dict[str, dict[str, object]]:
    return tomllib.loads((CONTRACTS / "features.toml").read_text(encoding="utf-8")).get(
        "feature", {}
    )


def _policy_settings() -> list[Setting]:
    bounds = {name: f"{op} {bound}" for name, op, bound in MINIMUMS}
    out = []
    for name, default in asdict(Policy()).items():
        if name == "step_up_strength":
            out.append(
                _s(
                    "policy",
                    "POLICY_STEP_UP_STRENGTH",
                    "enum",
                    "",
                    "passkey | webauthn_mfa | otp_mfa | password",
                    production="unset (testing-only override)",
                )
            )
            continue
        unit = (
            "days" if name.endswith("_days") else "count" if name.endswith("_limit") else "seconds"
        )
        out.append(
            _s(
                "policy",
                f"POLICY_{name.upper()}",
                f"int ({unit})",
                default,
                ">= 0",
                production=bounds.get(name, ""),
            )
        )
    return out


def _build() -> tuple[Setting, ...]:
    a, auth, db, cache, vec, obj, keys, net, llm, rag, mail, harness = (
        "app",
        "auth0",
        "database",
        "cache",
        "vector",
        "object store",
        "keys",
        "transport",
        "models",
        "rag",
        "mail",
        "test harness",
    )
    items: list[Setting] = [
        _s(
            a,
            "APP_ENV",
            "enum",
            "local",
            "local | production | another deployed name",
            production="production turns on this check",
        ),
        _s(a, "APP_BASE_URL", "url", "http://localhost:3000"),
        _s(a, "API_PORT", "int", 8000, "1..65535"),
        _s(a, "LMQA_API_INTERNAL_URL", "url", "http://127.0.0.1:8000"),
        _s(a, "LOG_LEVEL", "enum", "INFO", "DEBUG | INFO | WARNING | ERROR"),
        _s(
            a,
            "FRONTEND_VERBOSE_ERRORS",
            "bool",
            "on for APP_ENV=local, else off",
            "on | off",
            production="off",
        ),
        _s(a, "LMQA_DATA_DIR", "path", "<repo>/data"),
        _s(a, "ORG_CREATOR_EMAILS", "csv"),
        _secret(a, "ONCALL_WEBHOOK_URL"),
        # Detection thresholds (R-63, task 19.8): audit.alerts.THRESHOLDS and gateway.detection.
        _s("alerts", "ALERT_CODE_FAILURE_BURST", "int (count)", 20, ">= 1"),
        _s("alerts", "ALERT_CODE_FAILURE_WINDOW_MINUTES", "int (minutes)", 10, ">= 1"),
        _s("alerts", "ALERT_ADMIN_PENDING_DAYS", "int (days)", 7, ">= 1"),
        _s("alerts", "ALERT_BULK_TENANTS_AFTER_APPROVAL", "int (count)", 20, ">= 1"),
        _s("alerts", "ALERT_BULK_TENANTS_WINDOW_HOURS", "int (hours)", 24, ">= 1"),
        _s("alerts", "ALERT_TOKEN_SPEND_FACTOR", "float", 3.0, "> 0"),
        _s("alerts", "ALERT_TOKEN_SPEND_MIN_TOKENS", "int (tokens)", 100000, ">= 1"),
        _s("alerts", "ALERT_QUOTA_PERCENT", "int (percent)", 80, ">= 1"),
        _s("alerts", "ALERT_SCHEMA_AUDIT_INTERVAL_SECONDS", "int (seconds)", 86400, ">= 1"),
        _s("alerts", "ALERT_NOT_FOUND_BURST", "int (count)", 30, ">= 1"),
        _s("alerts", "ALERT_NOT_FOUND_WINDOW_SECONDS", "int (seconds)", 60, ">= 1"),
        _s(auth, "AUTH0_DOMAIN", "str"),
        _s(auth, "AUTH0_AUDIENCE_MAIN", "str"),
        _s(auth, "AUTH0_AUDIENCE_ONBOARDING", "str"),
        _s(auth, "AUTH0_ORGANIZATIONS", "bool", "off", "on | off"),
        _s(auth, "AUTH0_CLAIMS_NAMESPACE", "url", "https://claims.onekami.site"),
        _s(auth, "AUTH0_CLIENT_ID_BFF", "str"),
        _secret(auth, "AUTH0_CLIENT_SECRET_BFF"),
        _secret(auth, "AUTH0_SESSION_SECRET"),
        _s(auth, "AUTH0_CLIENT_ID_HARNESS", "str"),
        _secret(auth, "AUTH0_CLIENT_SECRET_HARNESS"),
        _s(auth, "AUTH0_ALLOWED_CLIENTS", "csv"),
        _s(
            auth, "AUTH0_M2M_CLIENT_ID", "str", allowed="Identity_Service environment only (R-99.2)"
        ),
        _secret(auth, "AUTH0_M2M_CLIENT_SECRET", "Identity_Service environment only (R-99.2)"),
        _s(auth, "AUTH0_CONNECTION_ID", "str"),
        _s(auth, "AUTH0_ROLE_ID_SUPER_ADMIN", "str"),
        _s(auth, "AUTH0_ROLE_ID_ADMIN", "str"),
        _s(auth, "AUTH0_ROLE_ID_TENANT", "str"),
        _s(auth, "OPS_AUTH0_DOMAIN", "str"),
        _s(auth, "OPS_AUDIENCE", "str"),
        _s(db, "LMQA_DB_HOST", "str", "localhost"),
        _s(db, "LMQA_DB_PORT", "int", 5434, "1..65535"),
        _s(db, "LMQA_DB_NAME", "str", "lmqa"),
        _secret(db, "LMQA_DB_SUPERUSER_PASSWORD"),
        _secret(db, "LMQA_DB_OWNER_PASSWORD"),
        _secret(db, "LMQA_DB_APP_PASSWORD"),
        *(_secret(db, f"LMQA_DB_{role.upper()}_PASSWORD") for role in DB_SERVICE_ROLES),
        _secret(db, "PG_DSN_ORG_<ORGID>", "postgresql:// URL of a silo organization's cluster"),
        _s(db, "PGBOUNCER_HOST", "str", "127.0.0.1"),
        _s(db, "PGBOUNCER_PORT", "int", 6432, "1..65535"),
        _s(cache, "VALKEY_URL", "url", "redis://127.0.0.1:6380/0"),
        _s(cache, "VALKEY_PORT", "int", 6380, "1..65535"),
        _secret(cache, "VALKEY_USER_<SERVICE>"),
        _s(vec, "QDRANT_URL", "url", "http://127.0.0.1:6333"),
        _s(vec, "QDRANT_PORT", "int", 6333, "1..65535"),
        _secret(vec, "QDRANT_KEY_RO"),
        _secret(vec, "QDRANT_KEY_RW"),
        _s(obj, "OBJECT_STORE_ENDPOINT", "url", "http://127.0.0.1:8333"),
        _s(obj, "OBJECT_STORE_PORT", "int", 8333, "1..65535"),
        _s(obj, "OBJECT_STORE_REGION", "str", "us-east-1"),
        _secret(obj, "OBJECT_STORE_CREDS_<ROLE>", "ADMIN | INGESTION"),
        _s(obj, "AUDIT_ANCHOR_BUCKET", "str"),
        _s(
            obj,
            "AUDIT_PARTITION_RETENTION_MONTHS",
            "int (months)",
            0,
            "0 (off) | >= the longest organization retention",
        ),
        _s(obj, "TOMBSTONE_BUCKET", "str"),
        _s(obj, "CLAMAV_HOST", "str", "127.0.0.1"),
        _s(obj, "CLAMAV_PORT", "int", 3310, "1..65535"),
        _s(keys, "KMS_PROVIDER", "enum", "openbao", "openbao | aws"),
        _s(keys, "KMS_ORG_KEY_ALIAS_PREFIX", "str"),
        _s(keys, "KMS_TRUST_ROOT_ID", "str"),
        _s(keys, "AWS_REGION", "str"),
        _s(keys, "OPENBAO_ADDR", "url", "http://127.0.0.1:8200"),
        _s(keys, "OPENBAO_PORT", "int", 8200, "1..65535"),
        _secret(keys, "OPENBAO_TOKEN"),
        _secret(keys, "OPENBAO_UNSEAL_KEY"),
        _s(keys, "CODE_PEPPER_ID", "str", "v1", "v<n>"),
        _secret(keys, "CODE_PEPPER_V<N>", "secret manager only (R-99.2)"),
        _s(keys, "LMQA_TRUST_ROOT_PEM_FILE", "path"),
        _s(keys, "LMQA_TRUST_BUNDLE_FILE", "path", "<LMQA_DATA_DIR>/trust/bundle.json"),
        _s(net, "SERVICE_TRANSPORT", "enum", "inprocess", "inprocess | http"),
        _s(net, "SERVICE_HTTP_TIMEOUT_S", "float", 60.0, "> 0"),
        *(
            _s(net, f"{name.upper()}_SERVICE_URL", "url", f"http://127.0.0.1:{port}")
            for name, port in SERVICE_URL_PORTS.items()
        ),
        _secret(net, "SERVICE_CREDENTIAL_<CALLER>", "GATEWAY | OPS"),
        _s(llm, "LLM_PROVIDER", "enum", "gemini", " | ".join(PROVIDERS)),
        _s(llm, "LLM_MODEL", "str", DEFAULT_MODEL),
        _s(llm, "LLM_FALLBACK_MODELS", "csv", allowed="deprecated: use LLM_ORG_MODELS"),
        _s(llm, "LLM_ORG_PROVIDERS", "csv", allowed="org_id=provider"),
        _s(llm, "LLM_ORG_MODELS", "csv", allowed="org_id=model|model"),
        _s(llm, "LLM_ORG_FALLBACKS", "csv", allowed="org_id=provider:model|..."),
        _s(llm, "LLM_ORG_KEYS", "csv", allowed="org_id=ENV_VAR|ENV_VAR (names, not keys)"),
        _s(llm, "LLM_ORG_BUDGETS", "csv", allowed="org_id=tokens, tokens >= 1000"),
        _s(llm, "LLM_TEMPERATURE", "float", allowed="unset: the provider's default"),
        _s(llm, "LLM_THINKING_LEVEL", "enum", "low", "off | none | low | medium | high"),
        _s(
            llm,
            "LLM_MAX_OUTPUT_TOKENS",
            "int",
            MAX_OUTPUT_TOKENS_CAP,
            f"1..{MAX_OUTPUT_TOKENS_CAP}",
        ),
        _s(llm, "LLM_TIMEOUT_SECONDS", "float", 40, "> 0"),
        _s(llm, "LLM_PROMPT_COUNTER", "enum", "provider", "provider | estimate"),
        _s(llm, "LLM_COMPRESSION", "bool", "on", "on | off"),
        _s(llm, "LLM_CONTEXT_BUDGET", "int", 12000, ">= 1000"),
        _s(llm, "LLM_TEST_BUDGET_USD", "float", allowed=">= 0"),
        _secret(llm, "LLM_API_KEY"),
        _s(llm, "LLM_BASE_URL", "url"),
        _secret(llm, "GEMINI_API_KEY"),
        _secret(llm, "GOOGLE_API_KEY", "alias of GEMINI_API_KEY"),
        _secret(llm, "GEMINI_API_KEYS", "comma-separated keys"),
        *(
            _secret(llm, str(spec["key"]))
            for name, spec in PROVIDERS.items()
            if spec["key"] and spec["key"] not in {"GEMINI_API_KEY", "LLM_API_KEY"}
        ),
        *(
            _s(llm, f"{name.upper()}_BASE_URL", "url", spec["base"] or "")
            for name, spec in PROVIDERS.items()
            if name != "openai_compatible"
        ),
        _s(llm, "MODEL_LIMITS", "str"),
        _s(llm, "QUOTA_TRACKING", "bool", "on", "on | off"),
        _s(llm, "QUOTA_FILE", "path", "<repo>/data/usage/quota.json"),
        _s(llm, "EMBEDDING_PROVIDER", "enum", "local", " | ".join(EMBEDDING_PROVIDERS)),
        _s(llm, "EMBEDDING_ORG_PROVIDERS", "csv", allowed="org_id=provider"),
        _s(llm, "LOCAL_EMBEDDING_MODEL", "str", DEFAULT_LOCAL_EMBEDDING_MODEL),
        _s(llm, "GEMINI_EMBEDDING_MODEL", "str", "gemini-embedding-001"),
        _s(llm, "GEMINI_EMBEDDING_FALLBACK_MODELS", "csv", "gemini-embedding-2"),
        _s(llm, "QUERY_MODEL", "str", DEFAULT_QUERY_MODEL, "model | off | none | same"),
        _s(llm, "QUERY_FALLBACK_MODELS", "csv"),
        _secret(llm, "HF_TOKEN"),
        _s(llm, "MODEL_CACHE_DIR", "path", "<repo>/data/models"),
        _s(llm, "NLI_MODEL_HASH", "str"),
        _s(llm, "NLI_THRESHOLD", "float", allowed="0..1"),
        _s(rag, "RETRIEVAL_TOP_K", "int", 12, ">= 1"),
        _s(rag, "RETRIEVAL_PREFETCH", "int", 100, ">= 1"),
        _s(rag, "RETRIEVAL_NEIGHBORS", "int", 1, ">= 0"),
        _s(rag, "QUERY_EXPANSION", "bool", "on", "on | off"),
        _s(rag, "RERANK_MODEL", "str", "BAAI/bge-reranker-v2-m3", "model | llm | off"),
        _s(rag, "RERANK_LLM_MODELS", "csv"),
        _s(rag, "RERANK_CANDIDATES", "int", 40, ">= 1"),
        _s(rag, "RERANK_MIN_SCORE", "float", 0.05, "0..1"),
        _s(rag, "UPLOAD_MAX_MB", "int", 25, ">= 1"),
        _s(rag, "QUERIES_PER_MINUTE", "int", 20, ">= 1"),
        _s(mail, "SMTP_HOST", "str"),
        _s(mail, "SMTP_USER", "str"),
        _secret(mail, "SMTP_PASSWORD"),
        _s(mail, "IMAP_HOST", "str"),
        _s(mail, "IMAP_USER", "str"),
        _secret(mail, "IMAP_PASSWORD"),
        _secret(harness, "TEST_USER_<ROLE>_EMAIL", "SUPERADMIN | ADMIN | MEMBER"),
        _secret(harness, "TEST_USER_<ROLE>_PASSWORD", "SUPERADMIN | ADMIN | MEMBER"),
        *_policy_settings(),
        *(
            _s(
                "features",
                f"FEATURE_{name.upper()}",
                "bool",
                "contracts/features.toml",
                "on | off",
                production="not on (flags are enabled by gate attestations, R-93)",
            )
            for name in _feature_specs()
        ),
    ]
    return tuple(items)


CATALOG: tuple[Setting, ...] = _build()


def find(name: str) -> Setting | None:
    """The catalog entry for a setting name; a family entry (`<PLACEHOLDER>`) matches any value in its place."""
    for s in CATALOG:
        pattern = re.sub(r"<[A-Z]+>", "[A-Z0-9_]+", re.escape(s.name))
        if re.fullmatch(pattern, name):
            return s
    return None


def _is_on(env: Mapping[str, str], key: str) -> bool:
    value = (env.get(key) or "").strip().lower()
    return bool(value) and value not in OFF


def production_violations(env: Mapping[str, str] | None = None) -> list[str]:
    """Every production policy minimum the settings break, as `NAME: rule`. Names and design bounds only, never
    values. Evaluated whatever APP_ENV is; `enforce_production` applies it only to APP_ENV=production."""
    env = merged_env() if env is None else env
    problems: list[str] = []
    if _is_on(env, "FRONTEND_VERBOSE_ERRORS"):
        problems.append("FRONTEND_VERBOSE_ERRORS: must be off in production")
    policy = load_policy(dict(env))
    if policy.step_up_strength:
        problems.append(
            "POLICY_STEP_UP_STRENGTH: testing-only override, must be unset in production"
        )
    for name, op, bound in MINIMUMS:
        value = getattr(policy, name)
        if not {">=": value >= bound, "<=": value <= bound, "==": value == bound}[op]:
            problems.append(f"POLICY_{name.upper()}: must be {op} {bound}")
    specs = _feature_specs()
    for name in specs:
        if _is_on(env, f"FEATURE_{name.upper()}"):
            problems.append(
                f"FEATURE_{name.upper()}: overrides are ignored in production; enable it in contracts/features.toml "
                "once its gates attest"
            )
    for name in PRODUCTION_REQUIRED_FLAGS:
        if not specs.get(name, {}).get("enabled"):
            problems.append(f"FEATURE_{name.upper()}: must be enabled in production")
    return problems


def enforce_production(env: Mapping[str, str] | None = None, *, app_env: str | None = None) -> None:
    """Refuse to start (ConfigError naming the settings) when APP_ENV=production breaks a policy minimum."""
    env = merged_env() if env is None else env
    if (app_env or env.get("APP_ENV") or "local").strip().lower() != "production":
        return
    if problems := production_violations(env):
        names = ", ".join(p.split(":", 1)[0] for p in problems)
        raise ConfigError(f"APP_ENV=production violates production policy minimums: {names}")


def _out(line: str) -> None:
    sys.stdout.write(line + "\n")


def main(argv: list[str]) -> int:
    command = argv[0] if argv else "check"
    if command == "list":
        for s in CATALOG:
            default = "" if s.secret else s.default
            secret = "secret" if s.secret else ""
            _out(f"{s.group}\t{s.name}\t{s.type}\t{default}\t{s.allowed}\t{s.production}\t{secret}")
        return 0
    if command != "check":
        sys.stderr.write("usage: python -m lmqa_models.catalog [check|list]\n")
        return 2
    env = merged_env()
    app_env = (env.get("APP_ENV") or "local").strip().lower()
    problems = production_violations(env)
    for problem in problems:
        _out(f"{'FAIL' if app_env == 'production' else 'warn'} {problem}")
    if app_env != "production":
        _out(
            f"APP_ENV is not production: {len(problems)} setting(s) would be refused in production"
        )
        return 0
    _out("production policy minimums: " + ("violated" if problems else "met"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
