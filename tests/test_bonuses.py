from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.core.config import Settings
from app.modules.dispatch.batching import Trip, plan_route
from app.modules.dispatch.surge import surge_delay
from tests.test_config import ENV

NOW = datetime(2026, 12, 26, tzinfo=UTC)
ORIGIN = (10.0, 80.0)


def test_plan_compares_pickup_and_delivery_orders(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    a = Trip(UUID(int=1), NOW, (10.002, 80), (10.007, 80))
    b = Trip(UUID(int=2), NOW, (10.001, 80), (10.01, 80))
    plan = plan_route(ORIGIN, a, b, NOW, Settings(_env_file=None))
    assert plan.sequence == (b.order_id, a.order_id, a.order_id, b.order_id)
    assert plan.distance == pytest.approx(1.112, abs=0.001)


@pytest.mark.parametrize(
    ("pickup", "one", "two", "age"),
    [
        (10.006, 10.007, 10.008, 0),  # pickups too far apart
        (10, 10.001, 10.03, 0),  # incompatible drops
        (10, 9.994, 10.006, 0),  # close enough but either detour exceeds 1 km
        (10, 10.001, 10.002, 580),  # no time for the acceptance window
        (10, 10.1, 10.101, 0),  # delivery deadline
    ],
)
def test_infeasible_plan(monkeypatch, pickup, one, two, age):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    first = Trip(UUID(int=1), NOW, ORIGIN, (one, 80))
    second = Trip(UUID(int=2), NOW - timedelta(seconds=age), (pickup, 80), (two, 80))
    assert plan_route(ORIGIN, first, second, NOW, Settings(_env_file=None)) is None


@pytest.mark.parametrize(
    ("base", "demand", "supply", "age", "ms"),
    [
        (250, 3, 0, 0, 500),
        (1000, 12, 0, 2, 1000),
        (500, 2, 2, 3, 500),
        (500, 3, 2, 3, 250),
        (250, 5, 1, 2, 125),
        (1000, 0, 0, 30, 250),
    ],
)
def test_surge_caps_and_aging(base, demand, supply, age, ms):
    assert surge_delay(
        timedelta(milliseconds=base), demand, supply, timedelta(seconds=age)
    ) == timedelta(milliseconds=ms)
