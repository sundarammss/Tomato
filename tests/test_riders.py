import pytest
from pydantic import ValidationError

from app.modules.actors.models import Restaurant
from app.modules.riders.schemas import MAX_LATITUDE, RiderLocation
from app.modules.riders.service import find_candidates


@pytest.mark.parametrize(
    "lat,lng", [(0, 0), (-MAX_LATITUDE, -180), (MAX_LATITUDE, 180)]
)
def test_geo_coordinate_limits(lat, lng):
    assert RiderLocation(lat=lat, lng=lng).model_dump() == {"lat": lat, "lng": lng}


@pytest.mark.parametrize(
    "fields",
    [
        {"lat": 85.05112879},
        {"lat": -85.05112879},
        {"lng": 180.001},
        {"lng": -180.001},
        {"lat": float("nan")},
        {"lng": float("inf")},
        {"lat": float("-inf")},
        {"lat": True},
        {"lng": "80"},
        {"lat": None},
        {"received_us": 123},
        {"rider_id": "other"},
    ],
)
def test_bad_ping_fields(fields):
    with pytest.raises(ValidationError):
        RiderLocation.model_validate({"lat": 13, "lng": 80} | fields)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"radius_km": float("nan")},
        {"radius_km": float("inf")},
        {"radius_km": 0},
        {"radius_km": -1},
        {"limit": 0},
    ],
)
async def test_invalid_search_bounds(kwargs):
    with pytest.raises(ValueError):
        await find_candidates(
            None, None, Restaurant(pickup_lat=13, pickup_lng=80), **kwargs
        )


async def test_polar_restaurant_is_outside_geo_coverage():
    assert (
        await find_candidates(None, None, Restaurant(pickup_lat=90, pickup_lng=0)) == []
    )
