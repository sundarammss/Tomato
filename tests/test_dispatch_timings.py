import pytest

from scripts.dispatch_timings import summarize


def test_first_offer_timing_distributions():
    lines = [
        f"worker-1 | dispatch_first_offer group_size=2 ready_wait_ms={i} reservation_ms={21 - i}"
        for i in range(1, 21)
    ]
    assert summarize(["other worker event", *lines]) == {
        "first_offers": 20,
        "orders_by_group_size": {2: 20},
        "ready_wait_ms": {"p50": 10, "p95": 19},
        "reservation_ms": {"p50": 10, "p95": 19},
    }


@pytest.mark.parametrize(
    "lines", [[], ["worker-1 | dispatch_first_offer group_size=2"]]
)
def test_does_not_report_missing_timings_as_zero(lines):
    with pytest.raises(ValueError):
        summarize(lines)
