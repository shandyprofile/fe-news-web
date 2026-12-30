# FE News Web

FastAPI modular monolith for managing crawled news, manual news curation, categories, sources, users, and AI-assisted classification/crawling.

## Requirements

- Python >= 3.11
- Dependencies defined in `pyproject.toml`

## Configuration

Copy `.env.example` to `.env` and configure the required variables:

```bash
cp .env.example .env
```

Key environment variables:

- `AUTH_SIGNING_SECRET`: Secret key for HS256 JWT signing (**minimum 32 bytes**). Leave blank to disable login.
- `DATABASE_URL`: SQLite connection URL (default: `sqlite:///./data/crawler.db`).
- `DATABASE_CREATE_IF_MISSING`: Set `false` when attaching an existing database.
- `OPENAI_API_KEY`: Required for AI classification and crawl pipeline execution.
- `CRAWL_CONFIG_DIR`: Path to the internal pipeline configuration and prompt directory (default: `./config`).
- `CRAWL_JOBS_DIR`: Isolated per-job working directory for crawl outputs (default: `./data/jobs`).

## Running Locally

Apply database migrations (if needed):

```bash
alembic upgrade head
```

Start the development server:

```bash
uvicorn app.main:app --reload --host 127.0.0.1 --port 3000 --env-file .env
```

## Running with Docker Compose

```bash
docker compose up --build -d
```

Health check endpoint: `GET /api/v1/health`

```
curl -i http://localhost:3000/api/v1/health
```

## Testing

```bash
pytest
```
