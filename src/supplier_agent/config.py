"""Settings loaded from `.env` (pydantic-settings).

Secrets are `SecretStr`, so they show as '**********' in prints, logs and reprs.
Call `.get_secret_value()` only at the moment you send the key to an API.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class MissingSettingError(RuntimeError):
    """Raised when code needs a setting that is empty in `.env`."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Distributors
    mouser_api_key: SecretStr | None = None
    mouser_cart_api_key: SecretStr | None = None
    digikey_client_id: SecretStr | None = None
    digikey_client_secret: SecretStr | None = None
    digikey_env: Literal["production", "sandbox"] = "production"
    element14_api_key: SecretStr | None = None
    element14_store: str = "in.element14.com"

    # Web search (last resort)
    tavily_api_key: SecretStr | None = None

    # LLMs
    groq_api_key: SecretStr | None = None
    google_api_key: SecretStr | None = None
    daily_llm_budget_usd: float = 1.0
    daily_searches_per_user: int = 30  # public demo: protects distributor quotas (0 = no limit)

    # LangSmith
    langsmith_api_key: SecretStr | None = None
    langsmith_tracing: bool = True
    langsmith_project: str = "supplier-discovery"

    # Supabase
    supabase_url: str | None = None
    supabase_anon_key: SecretStr | None = None
    supabase_service_key: SecretStr | None = None  # FastAPI only, never Streamlit
    supabase_db_password: SecretStr | None = None
    supabase_db_url: SecretStr | None = None  # may contain a {password} placeholder

    # App
    fastapi_url: str = "http://localhost:8000"

    def require(self, *names: str) -> None:
        """Fail early, with a clear message, if any of these settings is empty."""
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            upper = ", ".join(n.upper() for n in missing)
            raise MissingSettingError(f"Missing in .env: {upper}")

    @property
    def db_url(self) -> str:
        """Postgres connection string with the password filled in."""
        self.require("supabase_db_url")
        url = self.supabase_db_url.get_secret_value()  # type: ignore[union-attr]
        if "{password}" in url:
            self.require("supabase_db_password")
            url = url.replace("{password}", self.supabase_db_password.get_secret_value())  # type: ignore[union-attr]
        return url

    def apply_langsmith_env(self) -> None:
        """LangChain/LangSmith read os.environ, so copy our values there."""
        if not self.langsmith_api_key:
            os.environ["LANGSMITH_TRACING"] = "false"
            return
        os.environ["LANGSMITH_API_KEY"] = self.langsmith_api_key.get_secret_value()
        os.environ["LANGSMITH_TRACING"] = str(self.langsmith_tracing).lower()
        os.environ["LANGSMITH_PROJECT"] = self.langsmith_project


@lru_cache
def get_settings() -> Settings:
    return Settings()
