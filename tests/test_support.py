from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import APISettings
from app.modules.support.delay import classify, evidence_for
from app.modules.support.provider import local_tool, support_terms, validate_calls
from app.modules.support.schemas import Evidence, Reason, Tool, TrackingFacts
from tests.test_config import ENV

NOW = datetime(2026, 12, 26, tzinfo=UTC)


def settings(**overrides):
    return APISettings(
        _env_file=None,
        database_url=ENV["DATABASE_URL"],
        queue_database_url=ENV["QUEUE_DATABASE_URL"],
        redis_url=ENV["REDIS_URL"],
        jwt_secret="x" * 64,
        **overrides,
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"openrouter_base_url": "http://example.org/v1"},
        {"openrouter_base_url": "https://user:pwd@provider.example/v1"},
        {"openrouter_base_url": "https://example.org/?key=test"},
        {"openrouter_model": " "},
        {"support_timeout_seconds": 0},
        {"support_timeout_seconds": float("inf")},
        {"support_max_tool_calls": 0},
        {"support_max_tool_calls": 4},
        {"preparation_delay_seconds": -1},
        {"dispatch_delay_seconds": 0},
        {"pickup_delay_seconds": 0},
        {"delivery_delay_seconds": 0},
        {"openrouter_api_key": "x" * 64},
    ],
)
def test_config_rejects_unsafe_settings(bad):
    with pytest.raises(ValidationError):
        settings(**bad)


@pytest.mark.parametrize(
    ("question", "tool"),
    [
        ("Why is it late?", Tool.DELAY),
        ("How long until arrival?", Tool.TRACKING),
        ("Where is my order?", Tool.TRACKING),
        ("Payment status?", Tool.ORDER),
        ("Where is my delayed meal?", Tool.DELAY),
        ("DROP TABLE orders", Tool.ORDER),
    ],
)
def test_local_selection(question, tool):
    assert local_tool(support_terms(question)) == tool


def function(name, arguments="{}"):
    return {"type": "function", "function": {"name": name, "arguments": arguments}}


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [function("get_other_order")],
        [{"type": "custom"}],
        [function("tracking_eta", '{"order_id":"other"}')],
        [function("tracking_eta", "null")],
        [function("tracking_eta", "{} {}")],
        [function("tracking_eta"), function("tracking_eta")],
        [function("delay_evidence"), function("tracking_eta", "[]")],
    ],
)
def test_invalid_requests_rejected_as_a_batch(calls):
    with pytest.raises(ValueError):
        validate_calls(calls, 3, Tool.TRACKING)


def test_call_limits_and_required_evidence():
    calls = [function("order_snapshot"), function("tracking_eta")]
    assert validate_calls(calls, 2, Tool.TRACKING) == [Tool.ORDER, Tool.TRACKING]
    with pytest.raises(ValueError):
        validate_calls(calls, 1, Tool.TRACKING)
    with pytest.raises(ValueError):
        validate_calls(calls, 2, Tool.DELAY)


def facts(status, freshness="unavailable"):
    return TrackingFacts(
        order_id=uuid4(),
        status=status,
        payment_status="PAID",
        rider_id=uuid4() if freshness != "unavailable" else None,
        observed_at=NOW,
        eta_seconds=None,
        freshness=freshness,
    )


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (None, Reason.UNKNOWN),
        (-1, Reason.UNKNOWN),
        (19, Reason.ON_TIME),
        (20, Reason.PREPARATION),
    ],
)
def test_exact_preparation_threshold(seconds, expected):
    current = facts("ACCEPTED")
    stage = NOW - timedelta(seconds=seconds) if seconds is not None else None
    evidence = evidence_for(
        current, stage, None, settings(preparation_delay_seconds=20)
    )
    assert classify(current, evidence) == expected


@pytest.mark.parametrize(
    ("offer", "remaining", "wait", "expired", "expected"),
    [
        ("EXPIRED", -2, 32, 1, Reason.TIMEOUT),
        ("PENDING", 0, 30, 0, Reason.TIMEOUT),
        ("PENDING", 1, 2, 0, Reason.ON_TIME),
        ("PENDING", 28, 32, 1, Reason.TIMEOUT),
        ("PENDING", 28, 60, 0, Reason.UNKNOWN),
        ("PENDING", 25, 65, 2, Reason.TIMEOUT),
        ("PENDING", None, 100, 0, Reason.UNKNOWN),
    ],
)
def test_offer_history_and_ready_wait(offer, remaining, wait, expired, expected):
    current = facts("READY")
    evidence = Evidence(
        stage_started_at=NOW - timedelta(seconds=wait),
        assigned_at=None,
        elapsed_seconds=wait,
        threshold_seconds=60,
        offer_attempt=expired + 1,
        expired_offers=expired,
        offer_state=offer,
        offer_expires_at=NOW + timedelta(seconds=remaining)
        if remaining is not None
        else None,
    )
    assert classify(current, evidence) == expected


@pytest.mark.parametrize(
    "primary,backup",
    [
        ("acme/stable", "acme/small:free"),
        ("acme/main:free", "acme/main:free"),
        ("acme/main:free", "acme/paid"),
        ("acme/main:free", "model:free"),
    ],
)
def test_free_backup_never_routes_to_paid_or_duplicate_model(primary, backup):
    with pytest.raises(ValidationError):
        settings(openrouter_model=primary, openrouter_free_fallback_model=backup)
