"""Environment-based settings for the application foundation."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Mapping

Environment = Literal["development", "production", "test"]
_ALLOWED_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


@dataclass(frozen=True)
class Settings:
    """Typed runtime settings with safe, explicit environment defaults."""

    environment: Environment = "development"
    debug: bool = True
    log_level: str = "INFO"
    database_url: str = "sqlite:///./data/crawler.db"
    database_create_if_missing: bool = False
    upload_dir: Path = Path("./uploads")
    jobs_dir: Path = Path("./data/jobs")
    seen_cache_path: Path = Path("./data/cache/seen_links.db")
    legacy_ai_dir: Path = Path("../legacy/computer_use_ootb")
    legacy_ai_python: Path | None = None
    openai_api_key: str | None = field(default=None, repr=False)
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 3
    llm_retry_base_seconds: float = 1.0
    crawl_job_timeout_seconds: float = 600.0
    auth_signing_secret: str | None = field(default=None, repr=False)
    auth_token_issuer: str = "fe-news-web"
    auth_token_audience: str = "fe-news-web-clients"
    auth_token_lifetime_seconds: int = 28_800

    def __post_init__(self) -> None:
        """Reject invalid environment names and unsafe production debug mode."""
        if self.environment not in {"development", "production", "test"}:
            raise ValueError("APP_ENV must be development, production, or test")
        if self.log_level.upper() not in _ALLOWED_LOG_LEVELS:
            raise ValueError("LOG_LEVEL must be a standard Python logging level")
        if not self.database_url.strip():
            raise ValueError("DATABASE_URL must not be empty")
        if self.environment == "production" and self.debug:
            raise ValueError("APP_DEBUG must be false in production")
        if self.auth_signing_secret is not None and len(
            self.auth_signing_secret.encode("utf-8")
        ) < 32:
            raise ValueError("AUTH_SIGNING_SECRET must contain at least 32 bytes")
        if not self.auth_token_issuer or not self.auth_token_audience:
            raise ValueError("Authentication token issuer and audience must be configured")
        if not 60 <= self.auth_token_lifetime_seconds <= 86_400:
            raise ValueError("AUTH_TOKEN_LIFETIME_SECONDS must be between 60 and 86400")
        if self.llm_timeout_seconds <= 0:
            raise ValueError("LLM_TIMEOUT_SECONDS must be positive")
        if self.llm_max_retries < 0:
            raise ValueError("LLM_MAX_RETRIES must be non-negative")
        if self.llm_retry_base_seconds <= 0:
            raise ValueError("LLM_RETRY_BASE_SECONDS must be positive")
        if self.crawl_job_timeout_seconds <= 0:
            raise ValueError("CRAWL_JOB_TIMEOUT_SECONDS must be positive")

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str] | None = None,
    ) -> Settings:
        """Create settings from environment variables or an injected mapping."""
        source = environment if environment is not None else _load_process_and_dotenv()
        app_environment = source.get("APP_ENV", "development").strip().lower()
        if app_environment not in {"development", "production", "test"}:
            raise ValueError("APP_ENV must be development, production, or test")

        debug_default = app_environment == "development"
        create_database_default = app_environment == "test"
        debug = _parse_bool(
            source.get("APP_DEBUG"),
            default=debug_default,
            name="APP_DEBUG",
        )
        database_create_if_missing = _parse_bool(
            source.get("DATABASE_CREATE_IF_MISSING"),
            default=create_database_default,
            name="DATABASE_CREATE_IF_MISSING",
        )

        return cls(
            environment=app_environment,  # type: ignore[arg-type]
            debug=debug,
            log_level=source.get("LOG_LEVEL", "INFO").strip().upper(),
            database_url=source.get("DATABASE_URL", "sqlite:///./data/crawler.db").strip(),
            database_create_if_missing=database_create_if_missing,
            upload_dir=Path(source.get("UPLOAD_DIR", "./uploads")).expanduser(),
            jobs_dir=Path(source.get("CRAWL_JOBS_DIR", "./data/jobs")).expanduser(),
            seen_cache_path=Path(
                source.get("SEEN_CACHE_PATH", "./data/cache/seen_links.db")
            ).expanduser(),
            legacy_ai_dir=Path(
                source.get("LEGACY_AI_DIR", "../legacy/computer_use_ootb")
            ).expanduser(),
            legacy_ai_python=(
                Path(py_path).expanduser()
                if (py_path := source.get("LEGACY_AI_PYTHON")) is not None
                and py_path.strip()
                else None
            ),
            openai_api_key=(
                api_key.strip()
                if (api_key := source.get("OPENAI_API_KEY")) is not None
                and api_key.strip()
                else None
            ),
            llm_model=source.get("LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
            llm_timeout_seconds=_parse_float(
                source.get("LLM_TIMEOUT_SECONDS"),
                default=30.0,
                name="LLM_TIMEOUT_SECONDS",
            ),
            llm_max_retries=_parse_int(
                source.get("LLM_MAX_RETRIES"),
                default=3,
                name="LLM_MAX_RETRIES",
            ),
            llm_retry_base_seconds=_parse_float(
                source.get("LLM_RETRY_BASE_SECONDS"),
                default=1.0,
                name="LLM_RETRY_BASE_SECONDS",
            ),
            crawl_job_timeout_seconds=_parse_float(
                source.get("CRAWL_JOB_TIMEOUT_SECONDS"),
                default=600.0,
                name="CRAWL_JOB_TIMEOUT_SECONDS",
            ),
            auth_signing_secret=(
                secret
                if (secret := source.get("AUTH_SIGNING_SECRET")) is not None
                and secret.strip()
                else None
            ),
            auth_token_issuer=source.get("AUTH_TOKEN_ISSUER", "fe-news-web").strip(),
            auth_token_audience=source.get(
                "AUTH_TOKEN_AUDIENCE",
                "fe-news-web-clients",
            ).strip(),
            auth_token_lifetime_seconds=_parse_int(
                source.get("AUTH_TOKEN_LIFETIME_SECONDS"),
                default=28_800,
                name="AUTH_TOKEN_LIFETIME_SECONDS",
            ),
        )


def _load_process_and_dotenv() -> dict[str, str]:
    """Load `.env` defaults without overriding explicit process environment variables."""
    merged: dict[str, str] = {}
    dotenv_path = Path(__file__).resolve().parents[1] / ".env"
    if dotenv_path.is_file():
        for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            cleaned_key = key.strip()
            cleaned_val = value.strip().strip('"').strip("'")
            if cleaned_key:
                merged[cleaned_key] = cleaned_val
    merged.update(os.environ)
    return merged


def _parse_bool(value: str | None, *, default: bool, name: str) -> bool:
    """Parse a common environment boolean spelling with useful errors."""
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value")


def _parse_int(value: str | None, *, default: int, name: str) -> int:
    """Parse a decimal environment setting without echoing raw input."""
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _parse_float(value: str | None, *, default: float, name: str) -> float:
    """Parse a floating-point environment setting without echoing raw input."""
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
