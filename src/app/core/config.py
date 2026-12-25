from typing import Self
from urllib.parse import unquote, urlsplit

from pydantic import Field, SecretStr, model_validator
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
    eta_speed_kmh: float = Field(default=25, ge=1, le=200, allow_inf_nan=False)
    eta_road_factor: float = Field(default=1.3, ge=1, le=10, allow_inf_nan=False)
    jwt_secret: SecretStr
    payment_webhook_secret: SecretStr | None = None
    payment_webhook_tolerance_seconds: int = Field(default=300, ge=0)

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
        ):
            raise ValueError(
                "JWT_SECRET must be an independent key of at least 32 bytes"
            )
        return self
