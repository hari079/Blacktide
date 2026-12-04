"""Settings for the public ``/api/v1`` surface (auth, CORS, photos, limits)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _env(name: str) -> AliasChoices:
    return AliasChoices(name, f"SHIP_{name}")


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(
        default="postgresql://ship@127.0.0.1:5433/ship",
        validation_alias=_env("DATABASE_URL"),
    )
    environment: str = Field(default="local", validation_alias=_env("ENVIRONMENT"))
    data_mode: Literal["live", "simulated"] = Field(default="live", validation_alias=_env("DATA_MODE"))

    # Auth: "disabled" is only honoured in local/development/test environments.
    auth_mode: Literal["enabled", "disabled"] = Field(default="enabled", validation_alias=_env("AUTH_MODE"))
    jwt_secret: SecretStr | None = Field(default=None, validation_alias=_env("JWT_SECRET"))
    jwt_algorithm: str = "HS256"
    access_token_ttl_s: int = Field(default=900, validation_alias=_env("ACCESS_TOKEN_TTL_S"))
    refresh_token_ttl_s: int = Field(default=7 * 86400, validation_alias=_env("REFRESH_TOKEN_TTL_S"))
    # Optional static service token (legacy SHIP_API_TOKEN), treated as role=admin.
    service_token: SecretStr | None = Field(default=None, validation_alias=_env("API_TOKEN"))

    cors_origins: str = Field(default="", validation_alias=_env("CORS_ORIGINS"))
    rate_limit_per_s: float = Field(default=20.0, validation_alias=_env("RATE_LIMIT_PER_S"))
    rate_limit_burst: int = Field(default=60, validation_alias=_env("RATE_LIMIT_BURST"))

    photos_dir: str = Field(default="data/photos", validation_alias=_env("PHOTOS_DIR"))
    photo_cache_dir: str = Field(default="data/photo_cache", validation_alias=_env("PHOTO_CACHE_DIR"))

    realtime_feed: bool = Field(default=True, validation_alias=_env("REALTIME_FEED"))
    # "kafka" streams positions from ais.clean; "db" polls vessel_latest (no broker needed).
    realtime_source: Literal["kafka", "db"] = Field(default="kafka", validation_alias=_env("REALTIME_SOURCE"))
    ws_max_connections: int = Field(default=1000, validation_alias=_env("WS_MAX_CONNECTIONS"))
    # Serious findings from the data agents start automatic investigations (signed triggers).
    agent_triggers: bool = Field(default=True, validation_alias=_env("AGENT_TRIGGERS"))

    db_pool_min: int = 1
    db_pool_max: int = Field(default=10, validation_alias=_env("DB_POOL_MAX"))

    @model_validator(mode="after")
    def _check(self) -> ApiSettings:
        local = self.environment.lower() in {"local", "development", "test"}
        if self.auth_mode == "disabled" and not local:
            raise ValueError("AUTH_MODE=disabled is only allowed in local/development/test")
        if self.auth_mode == "enabled":
            secret = self.jwt_secret.get_secret_value() if self.jwt_secret else ""
            if len(secret) < 32:
                raise ValueError("JWT_SECRET (>= 32 chars) is required when AUTH_MODE=enabled")
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_api_settings() -> ApiSettings:
    return ApiSettings()
