import asyncio
import json
from typing import Annotated
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
import pytest_asyncio
from fastapi import Depends
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api import create_app
from app.core.config import APISettings
from app.modules.actors import service
from app.modules.actors.auth import (
    current_actor,
    issue_token,
    require_roles,
    require_self,
)
from app.modules.actors.models import Actor, Restaurant, Rider, RiderSlot, Role
from tests.helpers import run_cli

pytestmark = pytest.mark.integration
URL = "/api/eval/actors"
CLI = "app.modules.actors.cli"
BATCH = {
    "riders": 2,
    "customers": 1,
    "restaurants": 1,
    "near": {"lat": 13.0827, "lng": 80.2707},
    "rider_capacity": 2,
}


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def migrated(isolated_services):
    # Simulate an existing P01 database with the vendor schema already installed.
    queue = ("procrastinate", "--app=app.infrastructure.queue.app")
    await run_cli(*queue, "schema", "--apply")
    await run_cli("alembic", "upgrade", "head")
    await run_cli("alembic", "downgrade", "base")
    await run_cli(*queue, "healthchecks")
    await run_cli("alembic", "upgrade", "head")
    await run_cli("alembic", "check")


@pytest.fixture
async def api(migrated):
    app = create_app(APISettings(enable_eval_routes=True))

    # Exercise the real dependencies without publishing protected test endpoints.
    @app.get("/identity")
    async def identity(actor: Annotated[Actor, Depends(current_actor)]):
        return {"id": actor.id, "role": actor.role}

    @app.get("/rider/{actor_id}")
    async def own_rider(
        actor_id: UUID,
        actor: Annotated[Actor, Depends(require_roles(Role.RIDER))],
    ):
        require_self(actor, actor_id)
        return actor.id

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield client, app.state


def auth(token):
    return {"Authorization": f"Bearer {token}"}


async def counts(state):
    async with state.sessions() as session:
        return [
            await session.scalar(select(func.count()).select_from(model))
            for model in (Actor, Restaurant, Rider, RiderSlot)
        ]


async def test_evaluation_contract_and_identity(api):
    client, state = api
    paths = (await client.get("/openapi.json")).json()["paths"]
    assert set(paths[URL]) == {"post"}
    assert "security" not in paths[URL]["post"]
    errors = paths[URL]["post"]["responses"]["422"]["content"]
    assert (
        errors["application/json"]["schema"]["$ref"]
        == "#/components/schemas/ErrorResponse"
    )
    response = await client.post(URL, json=BATCH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert set(result) == {"riders", "customers", "restaurants"}
    ids, tokens = set(), set()
    for group, members in result.items():
        assert len(members) == BATCH[group]
        for member in members:
            expected = {"id", "token"}
            if group == "riders":
                expected.add("capacity")
                assert member["capacity"] == BATCH["rider_capacity"]
            assert set(member) == expected
            ids.add(member["id"])
            tokens.add(member["token"])
            verified = await client.get("/identity", headers=auth(member["token"]))
            assert verified.status_code == 200
            assert verified.json() == {"id": member["id"], "role": group[:-1]}
    assert len(ids) == len(tokens) == 4

    async with state.sessions() as session:
        restaurant = await session.get_one(
            Restaurant, UUID(result["restaurants"][0]["id"])
        )
        assert (restaurant.pickup_lat, restaurant.pickup_lng) == (13.0827, 80.2707)
        for member in result["riders"]:
            rider_id = UUID(member["id"])
            assert (await session.get_one(Rider, rider_id)).capacity == 2
            slots = await session.scalars(
                select(RiderSlot.slot_number)
                .where(RiderSlot.rider_id == rider_id)
                .order_by(RiderSlot.slot_number)
            )
            assert slots.all() == [1, 2]
    # Actor provisioning never creates rider presence. With throttling on,
    # only expiring request counters may exist in this fresh database.
    keys = [key async for key in state.redis.scan_iter()]
    if state.settings.enable_rate_limiting:
        assert len(keys) == 5
        for key in keys:
            assert key.startswith(b"tomato:limit:") and await state.redis.pttl(key) > 0
    else:
        assert not keys
    with pytest.raises(IntegrityError):
        async with state.sessions.begin() as session:
            session.add(RiderSlot(rider_id=rider_id, slot_number=1))


async def test_role_subject_and_bearer_checks(api):
    client, state = api
    result = (await client.post(URL, json=BATCH)).json()
    first, second = result["riders"]
    path = f"/rider/{first['id']}"
    assert (await client.get(path, headers=auth(first["token"]))).status_code == 200
    for other in [second, result["customers"][0], result["restaurants"][0]]:
        denied = await client.get(path, headers=auth(other["token"]))
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FORBIDDEN"

    key = state.settings.jwt_secret
    wrong_role = issue_token(Actor(id=UUID(first["id"]), role=Role.ADMIN), key)
    unknown = issue_token(Actor(id=uuid4(), role=Role.CUSTOMER), key)
    expired = jwt.encode(
        {"sub": first["id"], "role": "rider", "exp": 1},
        key.get_secret_value(),
        algorithm="HS256",
    )
    # A changed payload even for a real actor must fail with the original signature.
    modified = (
        second["token"].rsplit(".", 1)[0] + "." + first["token"].rsplit(".", 1)[1]
    )
    for headers in [
        {},
        {"Authorization": "Basic bad"},
        auth("invalid"),
        auth(expired),
        auth(wrong_role),
        auth(unknown),
        auth(modified),
        [("Authorization", f"Bearer {member['token']}") for member in (first, second)],
    ]:
        denied = await client.get("/identity", headers=headers)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"] == "Bearer"
        assert denied.json()["error"] == {
            "code": "UNAUTHORIZED",
            "message": "Unauthorized",
            "request_id": denied.headers["x-request-id"],
        }


async def test_invalid_requests_have_no_effect(api):
    client, state = api
    before = await counts(state)
    for invalid in [
        {"riders": -1},
        {"customers": 501},
        {"restaurants": True},
        {"rider_capacity": 0},
        {"rider_capacity": 11},
        {"rider_capacity": 1.5},
        {"riders": "2"},
        {"role": "admin"},
        {"admins": 1},
        {"id": str(uuid4())},
        {"near": {"lat": 91, "lng": 0}},
        {"near": {"lat": 0, "lng": -181}},
        {"near": {"lat": 0}},
        {"near": {"lat": True, "lng": 1}},
        {"near": {"lat": "10", "lng": 0}},
        {"near": {"lat": float("nan"), "lng": 1}},
        {"near": {"lat": 0, "lng": float("inf")}},
    ]:
        response = await client.post(
            URL,
            content=json.dumps(BATCH | invalid),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_REQUEST"
    assert await counts(state) == before


async def test_signing_failure_rolls_back_every_table(api, monkeypatch):
    client, state = api
    before = await counts(state)

    def fail(*args):
        raise RuntimeError("private signing error")

    monkeypatch.setattr(service, "issue_token", fail)
    response = await client.post(URL, json=BATCH)
    assert response.status_code == 500
    assert "private" not in response.text
    assert await counts(state) == before


async def test_concurrent_batches_and_zero_counts(api):
    client, state = api
    before = await counts(state)
    batches = [
        BATCH | {"riders": 100, "restaurants": 0, "customers": 200},
        BATCH | {"riders": 0, "restaurants": 2, "customers": 0},
        BATCH | {"riders": 0, "restaurants": 0, "customers": 0},
        *[BATCH | {"rider_capacity": capacity} for capacity in (1, 2, 3, 4)],
    ]
    barrier = asyncio.Barrier(len(batches))

    async def provision(batch):
        await barrier.wait()
        response = await client.post(URL, json=batch)
        assert response.status_code == 200
        return response.json()

    results = await asyncio.gather(*(provision(batch) for batch in batches))
    ids, tokens = [], []
    for batch, result in zip(batches, results, strict=True):
        for group in ("riders", "restaurants", "customers"):
            assert len(result[group]) == batch[group]
            ids.extend(entry["id"] for entry in result[group])
            tokens.extend(entry["token"] for entry in result[group])
    assert len(ids) == len(set(ids)) == len(set(tokens)) == 318
    after = await counts(state)
    assert [a - b for a, b in zip(after, before, strict=True)] == [318, 6, 108, 220]


async def test_local_cli_and_admin_exclusion(api):
    client, _ = api
    admin = json.loads(await run_cli(CLI, "create-admin"))
    test_batch = json.loads(
        await run_cli(CLI, "create-test-actors", stdin=json.dumps(BATCH).encode())
    )
    member = test_batch["customers"][0]
    renewed = json.loads(await run_cli(CLI, "issue-token", member["id"]))
    assert renewed["id"] == member["id"]
    assert renewed["token"] != member["token"]
    for entry, role in [(admin, "admin"), (member, "customer"), (renewed, "customer")]:
        response = await client.get("/identity", headers=auth(entry["token"]))
        assert response.json() == {"id": entry["id"], "role": role}
    denied = await client.get(f"/rider/{admin['id']}", headers=auth(admin["token"]))
    assert denied.status_code == 403
