import hashlib
import hmac
import json

import httpx
import pytest

from scripts import evaluation as api
from scripts.simulator import Simulation, options, percentiles

LOCAL = ["--base-url", "http://127.0.0.1:8000"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--orders", "0"],
        ["--riders", "501"],
        ["--capacity", "11"],
        ["--poll-interval", "nan"],
        ["--timeout", "-5"],
        ["--concurrency", "0"],
        ["--base-url", "https://example.org"],
        ["--base-url", "http://example.org", "--allow-remote"],
    ],
)
def test_simulation_requires_safe_explicit_target_and_counts(extra):
    with pytest.raises(SystemExit):
        options(LOCAL + extra)


def test_default_workload():
    args = options(LOCAL)
    assert (args.orders, args.riders, args.capacity) == (200, 100, 2)
    assert percentiles([0.01, 0.03, None, 0.02]) == {"p50": 20, "p95": 30}
    assert percentiles([]) == {"p50": None, "p95": None}


def test_outstanding_includes_uncreated_orders_and_stages():
    sim = Simulation(options(LOCAL + ["--orders", "2"]), None, None)
    sim.jobs[0].oid = "first"
    sim.jobs[0].stage = "waiting for offer"
    assert sim.report(1)["outstanding"] == {
        "first": "waiting for offer",
        "request-2": "waiting for admission",
    }


async def test_retries_reuse_signed_bytes_and_idempotency_key(monkeypatch):
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", "local-only")
    attempts = []
    order = {"id": "example", "total": 250.25, "status": "PLACED"}

    def respond(request):
        attempts.append(request)
        if len(attempts) % 2:
            raise httpx.ReadTimeout("lost response")
        if request.url.path == api.WEBHOOK:
            return httpx.Response(409, json={"error": {"code": "PAYMENT_REPLAY"}})
        return httpx.Response(200, json=order)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=LOCAL[1]
    ) as http:
        result = await api.place(http, {"token": "test"}, {"id": "r"}, 12, "stable")
        await api.request(http, api.WEBHOOK, **api.signed_payment(result))
    first, second, paid, retried = attempts
    assert (
        first.headers["Idempotency-Key"]
        == second.headers["Idempotency-Key"]
        == "stable"
    )
    assert first.content == second.content
    assert paid.headers["X-Signature"] == retried.headers["X-Signature"]
    assert paid.content == retried.content
    stamp, digest = paid.headers["X-Signature"][2:].split(",v1=")
    assert (
        hmac.new(
            b"local-only", stamp.encode() + b"." + paid.content, hashlib.sha256
        ).hexdigest()
        == digest
    )
    assert json.loads(paid.content)["data"] == {"order_id": "example", "amount": 250.25}


async def test_bootstrap_is_not_retried():
    calls = 0

    def respond(request):
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=LOCAL[1]
    ) as http:
        with pytest.raises(api.Failure, match="503"):
            await api.actors(http, 12, 1, 1, 1, 2)
    assert calls == 1


async def test_failed_bootstrap_exits_nonzero_with_outstanding_reasons(
    monkeypatch, capsys
):
    from scripts import simulator

    async def missing_hook(*args):
        raise api.Failure("HTTP 404")

    monkeypatch.setattr(api, "actors", missing_hook)
    assert await simulator.main(options(LOCAL + ["--orders", "2"])) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == {"HTTP 404": 1}
    assert len(report["outstanding"]) == 2
    assert report["delivered"] == 0


@pytest.mark.parametrize(
    "change,strict,expected_error",
    [
        ({}, True, None),
        ({"mode": "fallback"}, False, None),
        ({"mode": "fallback"}, True, "Live tool selection"),
        ({"eta_seconds": 120}, True, "Support facts"),
        ({"rider_id": "unrelated"}, True, "Support facts"),
        ({"tools": ["order_snapshot"]}, True, "Support facts"),
        ({"reason_code": "NO_AVAILABLE_RIDERS"}, True, "Invalid delay reason"),
    ],
)
async def test_support_smoke_compares_both_tools_with_sse(
    monkeypatch, change, strict, expected_error
):
    from scripts.smoke import check_support

    state = {
        "order_id": "order",
        "rider_id": "rider",
        "status": "READY",
        "eta_seconds": 436,
        "freshness": "fresh",
    }

    async def reply(http, path, actor, *, json):
        assert path == "/api/support/ask" and json["order_id"] == state["order_id"]
        body = state | {
            "tools": ["tracking_eta"],
            "payment_status": "PAID",
            "mode": "model",
            "answer": "READY, ETA 436 seconds",
        }
        if json["question"] == "Why is it late?":
            return (
                body | {"tools": ["delay_evidence"], "reason_code": "ON_TIME"} | change
            )
        return body

    monkeypatch.setattr(api, "request", reply)
    if expected_error:
        with pytest.raises(api.Failure, match=expected_error):
            await check_support(None, {}, state, strict)
    else:
        await check_support(None, {}, state, strict)
