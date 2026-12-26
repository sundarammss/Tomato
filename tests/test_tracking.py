from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import APISettings
from app.modules.orders.models import OrderStatus
from app.modules.riders.schemas import RiderLocation
from app.modules.tracking.domain import Snapshot, estimate_seconds
from tests.test_config import ENV


@pytest.mark.parametrize(
    "stage,point,seconds",
    [
        ("PLACED", None, None),
        ("ACCEPTED", None, None),
        ("READY", None, None),
        ("PICKED_UP", None, None),
        ("CANCELLED", (0, 1), None),
        ("DELIVERED", None, 0),
        ("READY", (0, 1), 12010),
        ("PICKED_UP", (0, 1), 4004),
        ("PICKED_UP", (0, 2), 0),
    ],
)
def test_route_legs(stage, point, seconds):
    # One degree on the equator is about 111.195 km. Before pickup the rider
    # travels one degree west and two east. Afterwards only one east remains.
    assert (
        estimate_seconds(OrderStatus(stage), point, (0, 0), (0, 2), 100, 1) == seconds
    )


def test_speed_and_road_factor():
    args = (OrderStatus.READY, (13.01, 80), (13, 80), (13.05, 80))
    baseline = estimate_seconds(*args, 25, 1)
    assert estimate_seconds(*args, 50, 2) == baseline
    assert estimate_seconds(*args, 25, 1.3) > baseline


@pytest.mark.parametrize(
    "key,value",
    [
        ("ETA_SPEED_KMH", "0"),
        ("ETA_ROAD_FACTOR", "0.5"),
        ("ETA_SPEED_KMH", "nan"),
        ("ETA_ROAD_FACTOR", "inf"),
    ],
)
def test_invalid_estimate_settings(monkeypatch, key, value):
    for name, setting in ENV.items():
        monkeypatch.setenv(name, setting)
    monkeypatch.setenv("JWT_SECRET", "x" * 64)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError) as error:
        APISettings(_env_file=None)
    assert key.lower() in str(error.value)


def test_stream_changes_and_duplicate_suppression():
    start = Snapshot(
        order_id=uuid4(),
        status=OrderStatus.READY,
        rider_id=None,
        location=None,
        eta_seconds=None,
        observed_at=datetime.now(UTC),
        freshness="unavailable",
    )
    assert start.event_since(None) == "snapshot"
    assert (
        start.model_copy(update={"observed_at": datetime.now(UTC)}).event_since(start)
        is None
    )
    assigned = start.model_copy(update={"rider_id": uuid4(), "freshness": "stale"})
    assert assigned.event_since(start) == "assignment"
    moved = assigned.model_copy(
        update={
            "location": RiderLocation(lat=13, lng=80),
            "eta_seconds": 10,
            "freshness": "fresh",
        }
    )
    assert moved.event_since(assigned) == "location"
    assert assigned.event_since(moved) == "location"
    cancelled = start.model_copy(update={"status": OrderStatus.CANCELLED})
    assert cancelled.event_since(moved) == "status"


@pytest.mark.parametrize("recover", [True, False])
async def test_tracking_retries_transient_presence_failure_only(monkeypatch, recover):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from app.core.errors import DomainError
    from app.modules.riders.schemas import RiderLocation
    from app.modules.tracking import service

    timeout = DomainError(503, "RIDER_PRESENCE_UNAVAILABLE", "Timed out")
    latest = RiderLocation(lat=12.5, lng=80)
    lookup = AsyncMock(side_effect=[timeout, timeout, latest if recover else timeout])
    monkeypatch.setattr(service, "current_location", lookup)
    rider = uuid4()
    if recover:
        assert await service.tracking_location(None, rider) == latest
    else:
        with pytest.raises(DomainError, match="Timed out"):
            await service.tracking_location(None, rider)
    assert lookup.await_count == 3
