FROM ghcr.io/astral-sh/uv:0.13.10 AS uvbin

FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOME=/tmp/pw-home \
    XDG_CACHE_HOME=/tmp/pw-cache \
    XDG_CONFIG_HOME=/tmp/pw-config \
    PATH="/opt/venv/bin:$PATH"

COPY --from=uvbin /uv /uvx /bin/

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        fonts-liberation \
        fonts-noto-core \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --home-dir /app --shell /bin/sh appuser \
    && mkdir -p /app/data /app/uploads /app/logs /ms-playwright /tmp/pw-home /tmp/pw-cache /tmp/pw-config \
    && chown -R appuser:appuser /app \
    && chmod 1777 /tmp/pw-home /tmp/pw-cache /tmp/pw-config

COPY pyproject.toml uv.lock ./
COPY app ./app
COPY config ./config
RUN uv sync --locked --no-dev \
    && /opt/venv/bin/playwright install --with-deps chromium \
    && (/opt/venv/bin/patchright install chromium || true) \
    && chmod -R a+rx /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY alembic.ini ./
COPY alembic ./alembic

USER appuser
EXPOSE 3000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3000"]

FROM base AS test
USER root
COPY tests ./tests
RUN uv sync --locked --extra test
USER appuser
CMD ["pytest", "-q", "-p", "no:cacheprovider"]
