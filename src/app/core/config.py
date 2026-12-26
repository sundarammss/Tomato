from typing import Self
from urllib.parse import unquote, urlsplit

from pydantic import Field, HttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    database_url: SecretStr
    queue_database_url: SecretStr
    redis_url: SecretStr
    enable_eval_routes: bool = False
    enable_rate_limiting: bool = False
    enable_batch_dispatch: bool = False
    enable_surge_assignment: bool = False
    eta_speed_kmh: float = Field(default=25, ge=1, le=200, allow_inf_nan=False)
    eta_road_factor: float = Field(default=1.3, ge=1, le=10, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_urls(self) -> Self:
        try:
            database = make_url(self.database_url.get_secret_value())
            queue = make_url(self.queue_database_url.get_secret_value())
            redis = urlsplit(self.redis_url.get_secret_value())
            port = redis.port
        except (ArgumentError, ValueError):
            raise ValueError("Invalid dependency URL") from None

        if database.drivername != "postgresql+psycopg" or not all(
            (database.host, database.database, database.username, database.password)
        ):
            raise ValueError(
                "DATABASE_URL requires PostgreSQL, Psycopg and credentials"
            )
        if queue != database.set(drivername="postgresql"):
            raise ValueError(
                "QUEUE_DATABASE_URL must match DATABASE_URL using postgresql://"
            )
        if redis.scheme not in {"redis", "rediss"} or not redis.hostname or port == 0:
            raise ValueError("REDIS_URL requires a Redis host and valid port")
        return self


class APISettings(Settings):
    openrouter_api_key: SecretStr | None = None
    openrouter_base_url: HttpUrl = "https://openrouter.ai/api/v1"
    openrouter_model: str = Field(
        default="openai/gpt-4o-mini", min_length=1, max_length=200, pattern=r"^\S+$"
    )
    openrouter_free_fallback_model: str | None = Field(
        default=None, max_length=200, pattern=r"^[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+:free$"
    )
    support_timeout_seconds: float = Field(default=5, gt=0, le=60, allow_inf_nan=False)
    support_max_tool_calls: int = Field(default=3, ge=1, le=3)
    preparation_delay_seconds: int = Field(default=1200, gt=0)
    dispatch_delay_seconds: int = Field(default=60, gt=0)
    pickup_delay_seconds: int = Field(default=600, gt=0)
    delivery_delay_seconds: int = Field(default=1800, gt=0)
    jwt_secret: SecretStr
    payment_webhook_secret: SecretStr | None = None
    payment_webhook_tolerance_seconds: int = Field(default=300, ge=0)
    payment_reject_exact_replay: bool = False

    @field_validator("openrouter_base_url")
    @classmethod
    def validate_provider_url(cls, url: HttpUrl) -> HttpUrl:
        if url.username or url.password or url.query or url.fragment:
            raise ValueError(
                "Provider URL must not contain credentials, query or fragment"
            )
        if url.scheme != "https" and url.host not in {
            "localhost",
            "127.0.0.1",
            "[::1]",
        }:
            raise ValueError("Remote provider requires HTTPS")
        return url

    @model_validator(mode="after")
    def check_free_route(self) -> Self:
        backup = self.openrouter_free_fallback_model
        if backup and (
            not self.openrouter_model.endswith(":free")
            or backup == self.openrouter_model
        ):
            raise ValueError("A free backup requires a different :free primary model")
        return self

    @model_validator(mode="after")
    def independent_signing_key(self) -> Self:
        key = self.jwt_secret.get_secret_value()
        database_password = make_url(self.database_url.get_secret_value()).password
        redis_password = urlsplit(self.redis_url.get_secret_value()).password
        if (
            len(key.strip().encode()) < 32
            or key == database_password
            or key == unquote(redis_password or "")
            or self.jwt_secret == self.payment_webhook_secret
            or self.jwt_secret == self.openrouter_api_key
        ):
            raise ValueError(
                "JWT_SECRET must be an independent key of at least 32 bytes"
            )
        return self
