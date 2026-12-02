# syntax=docker/dockerfile:1
# Multi-stage: build the venv with uv, ship only the venv + source on a slim base, run as non-root.
FROM ghcr.io/astral-sh/uv:0.13.7 AS uv

# Web console: built with node, only the static dist is shipped. The MSW fixtures and the OpenAPI
# snapshot sit outside web/ and are imported by the type check, so they are copied at the same
# relative paths.
FROM node:24.15.0-bookworm-slim AS web
WORKDIR /repo/web
COPY web/package.json web/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY web ./
COPY tests/contract/openapi.snapshot.json /repo/tests/contract/openapi.snapshot.json
COPY tests/contract/fixtures /repo/tests/contract/fixtures
RUN npm run build

FROM python:3.12.8-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# Model bake (ADR-0016): fastembed weights (~220 MB) into /opt/fastembed. BAKE_MODELS=0 skips the
# download for a fake-mode-only image (CI): the layer is then empty and HF_HUB_OFFLINE stays 0.
FROM python:3.12.8-slim-bookworm AS models
ARG BAKE_MODELS=1
ENV FASTEMBED_CACHE_PATH=/opt/fastembed
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/src /app/src
RUN mkdir -p /opt/fastembed \
    && if [ "$BAKE_MODELS" = "1" ]; then \
        /app/.venv/bin/python -c "from rag_platform.adapters.embedders import warm_up_models; warm_up_models()"; \
    fi

FROM python:3.12.8-slim-bookworm AS runtime
ARG BAKE_MODELS=1
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    FASTEMBED_CACHE_PATH=/opt/fastembed HF_HUB_OFFLINE=${BAKE_MODELS}
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app
WORKDIR /app
# mlflow artifact root: exists and is owned by the app user so a named volume inherits it
RUN mkdir -p /mlflow/artifacts && chown -R app:app /mlflow
COPY --from=build --chown=app:app /app/.venv /app/.venv
COPY --from=build --chown=app:app /app/src /app/src
COPY --from=models --chown=app:app /opt/fastembed /opt/fastembed
COPY --from=web --chown=app:app /repo/web/dist /app/web/dist
COPY --chown=app:app migrations ./migrations
COPY --chown=app:app alembic.ini ./
# config/ and prompts/ are bind-mounted read-only by compose (they may be empty in a fresh clone)
USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=5 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
CMD ["uvicorn", "rag_platform.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
