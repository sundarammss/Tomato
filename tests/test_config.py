from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import APISettings, Settings

DSN = "postgresql://tomato:secret@postgres:5432/tomato"
ENV = {
    "DATABASE_URL": DSN.replace("postgresql:", "postgresql+psycopg:"),
    "QUEUE_DATABASE_URL": DSN,
    "REDIS_URL": "redis://redis:6379/0",
}


def test_compose_environment_overrides_local_file(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text("POSTGRES_PASSWORD=private\nREDIS_URL=redis://localhost\n")
    monkeypatch.delenv("ENABLE_EVAL_ROUTES", raising=False)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    settings = Settings(_env_file=dotenv)
    assert settings.redis_url.get_secret_value() == ENV["REDIS_URL"]
    assert settings.enable_eval_routes is False
    assert "secret" not in repr(settings)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("DATABASE_URL", DSN),
        ("DATABASE_URL", "bad-secret"),
        ("QUEUE_DATABASE_URL", DSN + "_other"),
        ("QUEUE_DATABASE_URL", DSN.replace("@postgres", "@elsewhere")),
        ("QUEUE_DATABASE_URL", ENV["DATABASE_URL"]),
        ("REDIS_URL", "https://redis:6379"),
        ("REDIS_URL", "redis://redis:bad-secret"),
    ],
)
def test_reject_unsafe_config_without_echoing_secrets(monkeypatch, field, value):
    for key, setting in (ENV | {field: value}).items():
        monkeypatch.setenv(key, setting)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    assert "secret" not in str(error.value)


def test_local_template_requires_password(tmp_path, monkeypatch):
    for key in (
        *ENV,
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "ENABLE_EVAL_ROUTES",
    ):
        monkeypatch.delenv(key, raising=False)
    template = Path(".env.example").read_text()
    dotenv = tmp_path / ".env"
    dotenv.write_text(template)
    with pytest.raises(ValidationError):
        Settings(_env_file=dotenv)
    dotenv.write_text(
        template.replace("POSTGRES_PASSWORD=", "POSTGRES_PASSWORD=secret")
    )
    settings = Settings(_env_file=dotenv)
    assert (
        settings.database_url.get_secret_value()
        == "postgresql+psycopg://tomato:secret@localhost:5432/tomato"
    )
    assert (
        settings.queue_database_url.get_secret_value()
        == "postgresql://tomato:secret@localhost:5432/tomato"
    )
    assert settings.redis_url.get_secret_value() == "redis://localhost:6379/0"
    assert not settings.enable_eval_routes


@pytest.mark.parametrize(
    "secret", [None, "", "short", " " * 32, "p" * 40, "w" * 40, "r" * 40]
)
def test_api_requires_independent_jwt_secret(monkeypatch, secret):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", "w" * 40)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value.replace("secret", "p" * 40))
    monkeypatch.setenv("REDIS_URL", f"redis://:{'r' * 40}@redis:6379/0")
    if secret is not None:
        monkeypatch.setenv("JWT_SECRET", secret)
    with pytest.raises(ValidationError) as error:
        APISettings(_env_file=None)
    assert "p" * 40 not in str(error.value)
    assert "w" * 40 not in str(error.value)


def test_webhook_tolerance(monkeypatch):
    for key, setting in ENV.items():
        monkeypatch.setenv(key, setting)
    monkeypatch.setenv("JWT_SECRET", "x" * 64)
    monkeypatch.delenv("PAYMENT_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", raising=False)
    assert APISettings(_env_file=None).payment_webhook_tolerance_seconds == 300
    monkeypatch.setenv("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", "30")
    assert APISettings(_env_file=None).payment_webhook_tolerance_seconds == 30
    monkeypatch.setenv("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", "-1")
    with pytest.raises(ValidationError):
        APISettings(_env_file=None)
