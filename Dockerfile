FROM ghcr.io/astral-sh/uv:0.13.10 AS uvbin

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PATH="/opt/venv/bin:$PATH"

COPY --from=uvbin /uv /uvx /bin/

WORKDIR /app

RUN groupadd --system appuser \
    && useradd --system --gid appuser --home-dir /app appuser \
    && mkdir -p /app/data /app/uploads /app/logs /ms-playwright \
    && chown -R appuser:appuser /app

COPY pyproject.toml uv.lock ./
COPY app ./app
COPY config ./config
RUN uv sync --locked --no-dev \
    && (/opt/venv/bin/playwright install chromium --with-deps || true) \
    && chmod -R a+rx /ms-playwright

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
