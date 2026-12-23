from typing import Self
from urllib.parse import urlsplit

from pydantic import SecretStr, model_validator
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
