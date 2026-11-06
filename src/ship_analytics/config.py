from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Language-model settings from ``SHIP_LLM_*``. Other services own their settings."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="SHIP_", extra="ignore")

    llm_provider: str = "ollama"  # ollama | openai-compatible
    llm_model: str = "qwen2.5:3b"
    llm_base_url: str = "http://localhost:11434"
    llm_api_key: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
