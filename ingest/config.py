"""Ingestion settings.

Kept separate from the API ``Settings`` so the ingestion process does not need
API-only secrets (JWT). Every field accepts the plain name from the spec
(``AISSTREAM_API_KEY``) and the repository's ``SHIP_`` prefixed form.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _env(name: str) -> AliasChoices:
    return AliasChoices(name, f"SHIP_{name}")


class IngestSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    aisstream_api_key: SecretStr | None = Field(default=None, validation_alias=_env("AISSTREAM_API_KEY"))
    aisstream_url: str = Field(
        default="wss://stream.aisstream.io/v0/stream", validation_alias=_env("AISSTREAM_URL")
    )
    database_url: str = Field(
        default="postgresql://ship:ship_dev_password@127.0.0.1:5433/ship",
        validation_alias=_env("DATABASE_URL"),
    )
    data_mode: Literal["live", "simulated"] = Field(default="live", validation_alias=_env("DATA_MODE"))
    regions_file: str = Field(default="config/regions.yaml", validation_alias=_env("REGIONS_FILE"))
    allow_global: bool = Field(default=False, validation_alias=_env("INGEST_ALLOW_GLOBAL"))
    log_level: str = Field(default="INFO", validation_alias=_env("LOG_LEVEL"))
    instance: str = Field(default="aisstream-1", validation_alias=_env("INGEST_INSTANCE"))

    # Receiver
    queue_max: int = Field(default=20_000, validation_alias=_env("INGEST_QUEUE_MAX"))
    idle_timeout_s: float = Field(default=60.0, validation_alias=_env("INGEST_IDLE_TIMEOUT_S"))
    backoff_initial_s: float = Field(default=1.0, validation_alias=_env("INGEST_BACKOFF_INITIAL_S"))
    backoff_max_s: float = Field(default=60.0, validation_alias=_env("INGEST_BACKOFF_MAX_S"))

    # Writer
    batch_size: int = Field(default=500, validation_alias=_env("INGEST_BATCH_SIZE"))
    flush_interval_s: float = Field(default=1.0, validation_alias=_env("INGEST_FLUSH_INTERVAL_S"))
    writer_buffer_max: int = Field(default=50_000, validation_alias=_env("INGEST_WRITER_BUFFER_MAX"))
    status_interval_s: float = Field(default=5.0, validation_alias=_env("INGEST_STATUS_INTERVAL_S"))

    # Validation
    max_future_s: float = Field(default=60.0, validation_alias=_env("INGEST_MAX_FUTURE_S"))
    max_age_s: float = Field(default=86_400.0, validation_alias=_env("INGEST_MAX_AGE_S"))
    jump_speed_knots: float = Field(default=60.0, validation_alias=_env("INGEST_JUMP_SPEED_KNOTS"))
    dedup_cache_size: int = Field(default=200_000, validation_alias=_env("INGEST_DEDUP_CACHE_SIZE"))


@lru_cache
def get_ingest_settings() -> IngestSettings:
    return IngestSettings()
