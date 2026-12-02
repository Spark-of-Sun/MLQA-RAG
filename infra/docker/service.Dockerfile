# One image per Python deployable (blueprint 4.2, 18; KD-1, R-83.2). Build a service with its target:
#
#   docker build -f infra/docker/service.Dockerfile --target identity -t lmqa/identity:local .
#
# Targets and ports: gateway 8000, ingestion 8001, retrieval 8002, generation 8003, citation_validator 8004,
# identity 8005, ops 8006, audit 8007 (the frontend has its own frontend/Dockerfile, port 3000). Each target holds
# only its own package and its workspace dependencies (`uv sync --package`, from the lockfile, not editable).
# Non-root (uid 10001), read-only root filesystem at runtime (compose `read_only: true`), no secrets in the image:
# credentials arrive as environment variables named in .env.example. Base images are pinned by digest (4.5 adoption
# policy, R-85.4); `tools/gen_versions.py` records the compose images, these two are the build bases.
ARG PYTHON_IMAGE=python:3.14-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13@sha256:1ea230654c80de5037be1cee4885211349a1cbae3606d4d69c9bd975783759e1

FROM ${UV_IMAGE} AS uv

# ---- build: the workspace sources once, then one virtual environment per service ---------------------------------
FROM ${PYTHON_IMAGE} AS build-base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY libs ./libs
COPY services ./services

FROM build-base AS venv-gateway
RUN uv sync --frozen --no-dev --no-editable --package gateway

FROM build-base AS venv-ingestion
RUN uv sync --frozen --no-dev --no-editable --package ingestion

FROM build-base AS venv-retrieval
RUN uv sync --frozen --no-dev --no-editable --package retrieval

FROM build-base AS venv-generation
RUN uv sync --frozen --no-dev --no-editable --package generation

FROM build-base AS venv-citation_validator
RUN uv sync --frozen --no-dev --no-editable --package citation-validator

FROM build-base AS venv-identity
RUN uv sync --frozen --no-dev --no-editable --package identity

FROM build-base AS venv-ops
RUN uv sync --frozen --no-dev --no-editable --package ops

FROM build-base AS venv-audit
RUN uv sync --frozen --no-dev --no-editable --package audit

# ---- runtime base ---------------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
RUN groupadd --system --gid 10001 lmqa && useradd --system --uid 10001 --gid lmqa --no-create-home lmqa
WORKDIR /app
# Contracts, prompts and SQL are read at start (authz matrix drift check, prompt registry, boot self-test helpers).
COPY --chown=lmqa:lmqa contracts ./contracts
COPY --chown=lmqa:lmqa prompts ./prompts
COPY --chown=lmqa:lmqa db ./db
COPY --chown=lmqa:lmqa infra/keyguard ./infra/keyguard
# /app/Makefile marks the repository root for lmqa_models.envfile; /app/data/trust is where the gateway publishes the
# trust bundle (public keys only) and the other services read it (a shared volume in compose).
RUN touch /app/Makefile && mkdir -p /app/data/trust && chown -R lmqa:lmqa /app/data
ENV PATH="/app/.venv/bin:${PATH}" LMQA_ROOT=/app LMQA_DATA_DIR=/app/data PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --retries=6 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/v1/health', timeout=2)"
CMD ["sh", "-c", "exec uvicorn ${MODULE}.asgi:app --host 0.0.0.0 --port ${PORT} --proxy-headers --no-server-header"]

# ---- one target per deployable ----------------------------------------------------------------------------------------
FROM runtime AS gateway
COPY --from=venv-gateway --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=gateway PORT=8000
USER 10001:10001
EXPOSE 8000

FROM runtime AS ingestion
# OCR for scanned pages (blueprint 11.1); only ingestion parses documents.
RUN apt-get update && apt-get install --no-install-recommends -y tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY --from=venv-ingestion --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=ingestion PORT=8001
USER 10001:10001
EXPOSE 8001

FROM runtime AS retrieval
COPY --from=venv-retrieval --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=retrieval PORT=8002
USER 10001:10001
EXPOSE 8002

FROM runtime AS generation
COPY --from=venv-generation --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=generation PORT=8003
USER 10001:10001
EXPOSE 8003

FROM runtime AS citation_validator
COPY --from=venv-citation_validator --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=citation_validator PORT=8004
USER 10001:10001
EXPOSE 8004

FROM runtime AS identity
COPY --from=venv-identity --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=identity PORT=8005
USER 10001:10001
EXPOSE 8005

FROM runtime AS ops
COPY --from=venv-ops --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=ops PORT=8006
USER 10001:10001
EXPOSE 8006

FROM runtime AS audit
COPY --from=venv-audit --chown=lmqa:lmqa /app/.venv /app/.venv
ENV MODULE=audit PORT=8007
USER 10001:10001
EXPOSE 8007
