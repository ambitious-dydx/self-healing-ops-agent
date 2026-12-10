"""Environment-driven configuration.

Every operational switch is explicit. The defaults are intentionally conservative:
dry-run is on, automatic execution is off, and the LLM planner is disabled.
"""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import RiskLevel


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    app_name: str = "Self-Healing Ops Agent"
    environment: str = "development"
    log_level: str = "INFO"

    database_path: str = "data/self_healing.db"
    correlation_window_seconds: int = Field(default=300, ge=10, le=86_400)

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65_535)
    api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("AGENT_API_KEY"),
    )

    dry_run: bool = True
    auto_execute: bool = False
    auto_execute_max_risk: RiskLevel = RiskLevel.LOW

    llm_enabled: bool = False
    openai_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("OPENAI_API_KEY", "AGENT_OPENAI_API_KEY"),
    )
    openai_base_url: str = Field(
        default="https://api.openai.com/v1",
        validation_alias=AliasChoices("OPENAI_BASE_URL", "AGENT_OPENAI_BASE_URL"),
    )
    openai_model: str = Field(
        default="gpt-4o-mini",
        validation_alias=AliasChoices("OPENAI_MODEL", "AGENT_OPENAI_MODEL"),
    )
    llm_timeout_seconds: float = Field(default=10.0, gt=0, le=120)

    @field_validator("api_key", "openai_api_key", mode="before")
    @classmethod
    def _blank_secret_is_none(cls, value):
        if value is None:
            return None
        if isinstance(value, SecretStr):
            return value if value.get_secret_value() else None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("openai_base_url")
    @classmethod
    def _validate_openai_base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("OPENAI_BASE_URL must be an absolute http(s) URL")
        if parsed.username or parsed.password:
            raise ValueError("OPENAI_BASE_URL must not contain credentials")
        return value

    def llm_available(self) -> bool:
        return self.llm_enabled and self.openai_api_key is not None

    def safe_summary(self) -> dict[str, object]:
        """Return configuration safe to expose through an API or log line."""

        return {
            "environment": self.environment,
            "database_path": self.database_path,
            "correlation_window_seconds": self.correlation_window_seconds,
            "host": self.host,
            "port": self.port,
            "auth_enabled": self.api_key is not None,
            "dry_run": self.dry_run,
            "auto_execute": self.auto_execute,
            "auto_execute_max_risk": self.auto_execute_max_risk.value,
            "llm_enabled": self.llm_enabled,
            "llm_available": self.llm_available(),
            "openai_model": self.openai_model,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
