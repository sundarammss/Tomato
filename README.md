# Tomato

**[Live API and Swagger UI](https://tomato.indiasouthcentral.cloudapp.azure.com/docs)** · [OpenAPI JSON](https://tomato.indiasouthcentral.cloudapp.azure.com/openapi.json) · [Readiness](https://tomato.indiasouthcentral.cloudapp.azure.com/ready)

Tomato offers a paid, ready order to the nearest online rider with room to carry it. Customers follow the delivery through a live event stream and can ask about delays. FastAPI handles HTTP and streaming. A separate Procrastinate worker handles dispatch, timeouts and recovery.

[Test logins](#test-logins) · [API contract](#api-contract) · [Feature status](#feature-status) · [Setup](#first-run) · [Environment example](.env.example) · [Architecture](ARCHITECTURE.md) · [Azure deployment](AZURE.md) · [AI usage log](#ai-usage-log) · [Tests](#tests)

## Test logins

The live demo uses synthetic orders and one-hour bearer tokens. No account registration is needed. In [Swagger UI](https://tomato.indiasouthcentral.cloudapp.azure.com/docs), expand `POST /api/eval/actors`, choose **Try it out**, paste the JSON below and click **Execute**.

```json
{
  "riders": 2,
  "restaurants": 1,
  "customers": 1,
  "near": {"lat": 13.0827, "lng": 80.2707},
  "rider_capacity": 2
}
```

Copy the token for the desired role into **Authorize** without the `Bearer` prefix. To switch roles, log out in the same dialog and paste the next token. For HTTP clients, use `Authorization: Bearer <token>`. Keep tokens private. The admin CLI is restricted to operators with database access.

| Role | Credential | Try first |
|---|---|---|
| Customer | `customers[0].token` | [Create an order](#create-retry-and-read-an-order) with `restaurants[0].id` and a fresh `Idempotency-Key`. |
| Restaurant | `restaurants[0].token` | After the [signed mock payment](#pay-and-accept-an-order), set `ACCEPTED` and then `READY`. |
| Rider | `riders[0].token` | [Send a location](#rider-location-and-candidate-lookup) near the pickup every five seconds. Use the same rider ID to poll and accept. |
| Admin | [Create a local admin](#local-credentials) | Read `GET /api/admin/orders/{id}/delay` on the same installation. The public hook never issues admin tokens. |

For an automated walkthrough, run [the smoke test](scripts/smoke.py) on the [disposable local stack](#local-evaluation-and-simulator). It signs the original payment bytes, checks the nearest offer, observes rider movement and ETA, completes a delivery, and verifies a second order's real 30-second expiry.

## API contract

| Method and path | Caller and request |
|---|---|
| `POST /api/eval/actors` | Public when enabled. Use the [test login request](#test-logins). |
| `POST /api/orders` | Customer. Send `Idempotency-Key` and JSON with `restaurant_id`, `delivery_location` and `total`. |
| `GET /api/orders/{id}` | Owner, owning restaurant, assigned rider or admin. Order responses include `id`, `status` and `total`. |
| `POST /api/payments/webhook` | Mock provider. Send `X-Signature` and the [signed payment event](#pay-and-accept-an-order). |
| `POST /api/orders/{id}/status` | Authorized actor. Send the target `status` only. See [transition rules](ARCHITECTURE.md#from-payment-to-delivery). |
| `POST /api/riders/{id}/location` | Matching rider. Send numeric `lat` and `lng`. |
| `GET /api/riders/{id}/offers` | Matching rider. Each item under `offers` contains `offer_id` and `order_id`. |
| `POST /api/riders/{id}/offers/{offerId}/accept` | Matching rider. Use the returned `offer_id` as `offerId` and send an empty body. |
| `GET /api/orders/{id}/track` | Owning customer. Use an [SSE client](#track-an-order-live) with a bearer token. |
| `POST /api/support/ask` | Owning customer. Send `order_id` and `question`. |
| `GET /api/admin/orders/{id}/delay` | Admin. Read delay evidence and the reason code. |
| `GET /api/riders/{id}/routes` | Matching rider, when batching is enabled. Read remaining accepted stops. |

## Feature status

| Area | Status and evidence |
|---|---|
| M1–M2 · Identity and orders | Four JWT roles, validation, cancellation and customer-scoped idempotency. [Race tests](tests/test_orders_integration.py) cover simultaneous retries. |
| M3–M4 · Presence and dispatch | Redis GEO, 60-second presence, 5 km search and 30-second offers. [Worker tests](tests/test_dispatch_integration.py) and [acceptance tests](tests/test_delivery_integration.py) exercise capacity and late acceptance. |
| M5 · Tracking | [Customer SSE](#track-an-order-live) includes status, movement and estimated travel time. A stale position makes the active ETA unknown. |
| M6 · Payment | HMAC verification gates acceptance. The live demo rejects identical signed replays with HTTP 409. Local strict rejection is opt-in. |
| M7 · Support | [Order and delay tools](#ask-about-an-order) use authorized records. Provider availability varies. The response identifies model selection or local fallback. |
| G1–G2 · Engineering | [Integration tests](#tests) use real PostgreSQL, Redis and workers. The [simulator](scripts/simulator.py) defaults to 200 orders and 100 moving riders. |
| Bonuses | The Azure evaluation configuration enables [shared throttling, route pairing and surge-aware retries](#optional-bonuses). Surge changes retry timing while preserving nearest-rider ranking. All three default off locally. |

In the **27 December 2026 Azure rehearsal**, 100 moving riders delivered 300 orders in 111.07 seconds. All 300 streams showed movement and completed. The [database audit](scripts/check_simulation.sql) found zero incorrect winners and zero over-capacity intervals. The 95th percentile was 476 ms from READY to offer creation and 6.29 s from the client's READY request to observed acceptance, including polling. The [paced scenario](#local-evaluation-and-simulator) used a common pickup, six-second simulated trips and 100 seconds of admissions. Sustained 50,000-order days remain unverified.

## AI usage log

| When | How AI was used | Verification and limits |
|---|---|---|
| 23–26 Dec 2026 | Codex assisted with the order and dispatch design, backend implementation and integration tests. | The [engineering log](docs/progress.md) records migrations, failed experiments, corrections, worker races and live SSE checks. |
| 26–27 Dec 2026 | At runtime, OpenRouter selects `order_snapshot`, `tracking_eta` or `delay_evidence`. Only allowlisted support terms go to the model. The server binds identity and order, validates empty arguments and builds the answer from tool results. | [Provider tests](tests/test_support_integration.py) cover invalid calls, outages and invented text. A live retest used the model for both questions. Other runs used local selection for lateness. Check `mode` and `tools` on each response. |
| 27 Dec 2026 | Codex assisted the deployment rehearsal, API audit and documentation. | Anonymous HTTPS checks, signed test payments, expiry, tracking and bonus tests exercised the evaluation API. The [strict provider check](#live-ai-rehearsal) treats fallback as a failed model check. |

## First run

Use Python 3.12, uv, Docker with Compose, and OpenSSL. Run from the repository root. Local ports 5432, 6379 and 8000 must be free. The following Bash command creates a private `.env` only if one does not already exist.

```bash
uv sync --locked
if [ ! -e .env ]; then
  (umask 077 && sed -e "s/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" \
    -e "s/^JWT_SECRET=$/JWT_SECRET=$(openssl rand -hex 32)/" \
    -e "s/^PAYMENT_WEBHOOK_SECRET=$/PAYMENT_WEBHOOK_SECRET=$(openssl rand -hex 32)/" .env.example > .env)
fi
docker compose up -d --wait
docker compose run --rm api uv run --locked --no-dev alembic upgrade head

# Run exactly once on a fresh database.
docker compose run --rm api uv run --locked --no-dev procrastinate --app=app.infrastructure.queue.app schema --apply

docker compose --profile app up -d
docker compose --profile app ps
curl --retry 15 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:8000/ready
```

The first container start installs locked runtime packages and can take a minute. Open [Swagger UI](http://127.0.0.1:8000/docs) or [OpenAPI JSON](http://127.0.0.1:8000/openapi.json). For subsequent starts use `docker compose --profile app up -d`. Stop with `docker compose --profile app down` to retain the data volumes. Keep the original database password when reusing an existing volume.

The default Compose services are PostgreSQL and Redis. The `app` profile adds the API and worker. To run both Python processes on the host after setup, stop the container copies with `docker compose stop api worker` and keep the two data services running. Use separate terminals.

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
uv run procrastinate --app=app.infrastructure.queue.app worker
```

The local URLs in `.env.example` expand the PostgreSQL variables and use `localhost`. Compose supplies `postgres` and `redis` as hostnames inside containers. `DATABASE_URL` uses `postgresql+psycopg://` and `QUEUE_DATABASE_URL` uses `postgresql://`. The rest of both URLs must match. Keep passwords URL-safe. Keep `ENABLE_EVAL_ROUTES=false` outside isolated evaluation environments.

## Local evaluation and simulator

Use the Python environment and private `.env` from [First run](#first-run). The following Bash rehearsal starts its own Compose project with temporary PostgreSQL and Redis storage, no exposed data ports and a dynamically selected loopback API port. It needs Compose with `!override` support. Stopping this project's data containers discards their contents. Keep the unique project name and use only synthetic data.

```bash
dc=(docker compose -p "tomato-rehearsal-$$" -f compose.yaml -f compose.evaluation.yaml)
"${dc[@]}" up -d --wait
"${dc[@]}" run --rm api uv run --locked --no-dev alembic upgrade head
"${dc[@]}" run --rm api uv run --locked --no-dev procrastinate --app=app.infrastructure.queue.app schema --apply
"${dc[@]}" --profile app up -d
url="http://$("${dc[@]}" port api 8000)"
curl --retry 60 --retry-all-errors --retry-delay 2 -fsS "$url/ready"
"${dc[@]}" exec -T api uv run --locked --no-dev alembic upgrade head
"${dc[@]}" exec -T api uv run --locked --no-dev alembic check

# Allow about 35 seconds for the real unanswered offer and replacement.
PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test uv run python scripts/smoke.py --base-url "$url" --latitude 12

# Burst and two-minute rehearsal use separate pickup areas.
PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test uv run python scripts/simulator.py \
  --base-url "$url" --latitude 15 --orders 200 --riders 100 --capacity 2 --seed 42
PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test uv run python scripts/simulator.py \
  --base-url "$url" --latitude 16 --orders 300 --riders 100 --capacity 2 --seed 42 \
  --duration 100 --timeout 120 --concurrency 16 --poll-interval 3 --track

# Optional read-only audit of this disposable database, then cleanup.
"${dc[@]}" exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/check_simulation.sql
"${dc[@]}" --profile app down
```

For an existing installation, apply `uv run alembic upgrade head` before enabling strict replay rejection. A previously received event remains idempotent, but only signatures received in strict mode have a replay record.

The evaluation overlay sets `WEB_CONCURRENCY=3` for Uvicorn. Three API processes share the polling and SSE load inside the API container. The separate Procrastinate worker still owns dispatch. Each API process has its own connection pools, so account for the combined connection limit when sizing PostgreSQL. Normal local Compose keeps its existing Uvicorn defaults.

The overlay enables actor creation and strict signed replay rejection, sets the competition webhook secret and leaves the provider key blank. See [Live AI rehearsal](#live-ai-rehearsal) for an explicit provider check. The smoke test exercises both questions with the existing local fallback. The scripts use the shell's `PAYMENT_WEBHOOK_SECRET` or the public evaluation value. They do not load the developer's `.env`. For an isolated development API with ordinary webhook acknowledgements, pass `--ack-replay` to smoke and supply its private webhook key through the shell environment. Remote targets require explicit `--allow-remote` and HTTPS. Use only an authorized environment. On repeat runs, change the pickup latitude by at least one degree so nearby riders and outstanding orders cannot interfere.

The simulator creates one customer per order, one restaurant per 20 orders at a common pickup point and a seeded moving fleet. It refreshes each rider every five seconds, signs real requests, polls for offers and spends six simulated seconds in transit. It bounds concurrent HTTP requests and uses a separate connection pool for SSE. Order retries keep their original key and payment retries keep their original signed bytes. Actor creation is never retried automatically. `--duration` spreads admissions over the given seconds. `--timeout` covers the whole run including setup and delivery. The script exits nonzero on failures and reports the last stage for each unfinished order.

- Client p50/p95 run from the start of the READY request to the first observed offer and successful acceptance. Polling and HTTP delays count. The tracking metric measures connection to first live snapshot. The smoke test separately checks two position changes, ETA updates and the terminal event.
- The client sees only offers returned by polls and acceptance responses. It counts explicit expiry errors, replacement offers, duplicate successful acceptances and excess visible pending or active orders. The SQL audit checks winners, pending and accepted holds, overlapping reservation intervals, expiry and worker timings independently. It assumes a unique pickup latitude per run and models expired reservations through their deadline. The race tests exercise the actual constraints with separate connections and workers.
- Use `uv run pytest -q` for the full regression suite. GitHub Actions also runs the real worker races, wall-clock expiry, offline and recovery cases, a clean install, smoke and a small streamed simulation. Local measurements are in [progress](docs/progress.md).

### Measure a concentrated burst

Run this on the isolated stack above after readiness, in a fresh area without other clients. Use the same load settings for each configuration and let the previous run finish first.

```bash
since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test uv run python scripts/simulator.py \
  --base-url "$url" --latitude 22 --orders 200 --riders 100 --capacity 2 --seed 42
"${dc[@]}" logs --no-color --since "$since" worker | uv run python scripts/dispatch_timings.py
"${dc[@]}" exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/check_simulation.sql
```

Each committed first offer produces a `dispatch_first_offer` worker log. `ready_wait_ms` measures READY to the start of the invocation that created the offer, including any earlier retry waits. `reservation_ms` measures that invocation's work through the database offer timestamp. For an order that became READY during the invocation, the measurement starts at READY. The SQL audit measures total time to the offer. The simulator also includes HTTP and rider polling in its acceptance time. Compare these distributions separately.

At a busy pickup, the worker can share a search across up to 16 already queued first attempts at identical pickup coordinates. It starts when at least four such orders are waiting, without adding a timer. Orders, riders and slots are locked in stable order, then the worker checks fresh positions and capacity again. Grouped offers and their distinct expiry jobs commit atomically. Jobs already satisfied by a peer worker become harmless reads. A ranking change or a 250 ms recheck timeout releases locks before another search. This optimization works with both settings of B2. Only B2 creates a shared delivery route.

## Optional bonuses

All three switches default to `false`. Set any combination in the private `.env` for the API and worker. On an existing installation, apply migration `0007_route_stops` and recreate both services. Let active pairs finish before switching batching off so riders keep access to their itineraries.

```bash
docker compose run --rm api uv run --locked --no-dev alembic upgrade head
docker compose --profile app up -d --force-recreate --no-deps api worker
```

For an isolated demo, **replace the first line** of the [evaluation recipe](#local-evaluation-and-simulator) with the following array, then run the remaining setup through `alembic check`.

```bash
dc=(docker compose -p "tomato-bonuses-$$" -f compose.yaml -f compose.evaluation.yaml -f compose.bonuses.yaml)
```

Use a fresh pickup area. The script makes two orders READY before the rider comes online. It checks the partial itinerary, the live ETA after the second acceptance, both deliveries in stop order and an excessive burst of pings. The log shows the measured retry decisions. The SQL audit counts planned and fully accepted pairs. Run the simulators before cleanup if desired.

```bash
PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test uv run python scripts/check_bonuses.py --base-url "$url" --latitude 14
"${dc[@]}" logs worker | grep dispatch_retry
"${dc[@]}" exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < scripts/check_simulation.sql
"${dc[@]}" --profile app down
```

### B1 · Shared rate limits

`ENABLE_RATE_LIMITING=true` enables a fixed window in Redis. One Lua operation increments a counter and sets its expiry on the first request. Every API process uses the same key for a signed subject, HTTP method and route template. Changing an order ID or refreshing a token preserves the same allowance. Anonymous traffic uses a hash of the client IP per operation. Configure trusted proxy addresses carefully when forwarding IPs.

| Operation | Requests per window |
|---|---|
| Rider location | 60 per 10 seconds |
| Rider offer polling | 150 per 10 seconds |
| Customer stream openings | 30 per 10 seconds |
| Customer support | 12 per minute |
| Other authenticated operations | 120 per 10 seconds |
| Evaluation actor creation or invalid credentials | 30 per 10 seconds |
| Payment webhook | 600 per 10 seconds |

HTTP 429 uses the shared `TOO_MANY_REQUESTS` error and a `Retry-After` header in whole seconds. Rejections do not extend the window. An established SSE connection uses no additional quota. Health, readiness and documentation remain available. Redis errors or a two-second limiter timeout log `rate_limit_unavailable` and let the underlying operation run with its usual authentication and dependency checks. These application limits allow bursts at window boundaries.

### B2 · Two orders on one route

`ENABLE_BATCH_DISPATCH=true` lets the worker combine paid READY orders on their first offer. It considers up to 12 nearby candidates, oldest first, without waiting for new demand. Both pickups must have the same nearest eligible rider within 5 km, with at least two free slots. Pickups can be at most 500 m apart and destinations at most 1.5 km apart.

The worker compares four sequences with both pickups before either delivery. It chooses the shortest feasible sequence for the first compatible partner. Travel to either customer can add at most 1 km versus going directly via that customer's restaurant. The distance budget uses Haversine. Travel time uses the configured ETA speed and road factor. The planner reserves the full 30-second offer window and targets pickup within 10 minutes and delivery within 30 minutes of each READY transition. These are eligibility checks for pairing. An unpaired order still follows ordinary dispatch.

The worker locks both orders in UUID order, then the rider and numbered slots. It rechecks availability, positions and time before committing two offers, two expiry jobs and four stops together. Each offer retains independent acceptance, cancellation, expiry and slot release. If one expires it follows the ordinary retry rules.

Only the signed-in rider can read `GET /api/riders/{id}/routes`. It returns a list of `{route_id, stops}` objects, with each stop containing `order_id`, `action` (`PICKUP` or `DELIVER`), `lat` and `lng`. Only accepted, unfinished stops appear. An empty list means no active paired itinerary. Stop order is guidance for the rider. The existing status endpoint enforces pickup before delivery independently for each order. Tracking and support use the remaining route through the customer's own stop. They never return the peer's order ID or planned stops.

### B3 · Surge-aware retries

`ENABLE_SURGE_ASSIGNMENT=true` adapts worker retries after a search misses. Within 5 km of the pickup, demand counts paid, unassigned orders that became READY in the last 60 seconds and have no held offer. Supply counts free slots on registered riders with a fresh Redis position. The normal 250, 500 and 1,000 ms backoff doubles with zero supply, halves when demand exceeds positive supply and stays unchanged otherwise. Retry delays stay between 125 ms and one second. After 30 seconds of waiting, a 250 ms ceiling protects older orders, including those outside a hotspot.

The structured `dispatch_retry` event records demand, free slots, age, base delay and selected delay. Surge preserves distance ranking, capacity, search radius and offer expiry. To compare scheduled PostgreSQL jobs with identical demand and supply and only the flag changed, run `uv run pytest -q tests/test_bonus_integration.py -k surge`.

## Upgrade from P01, P02 or P03

Preserve your PostgreSQL password and existing queue schema. Add any missing signing keys, apply the outstanding migrations, then recreate the Python services to pick up the new code and settings.

```bash
if ! grep -q '^JWT_SECRET=' .env; then
  printf '\nJWT_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
fi
if ! grep -q '^PAYMENT_WEBHOOK_SECRET=' .env; then
  printf '\nPAYMENT_WEBHOOK_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
fi
docker compose up -d --wait
uv run alembic upgrade head
docker compose --profile app up -d --force-recreate --no-deps api worker
```

The API and provisioning CLI require an independent `JWT_SECRET` of at least 32 bytes. Generate it randomly and keep it out of Git. Database, Redis and payment credentials must stay separate from the signing key.

For P04 through P06 installations use the [dispatch upgrade instructions](#ready-and-rider-offers).

## Evaluation actors

The endpoint is public when enabled. Run the following against an initialized local stack. This example stores the bearer tokens in a private temporary directory and prints only the group counts.

```bash
ENABLE_EVAL_ROUTES=true docker compose --profile app up -d
curl --retry 20 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:8000/ready
credentials=$(mktemp -d)
batch='{"riders":2,"restaurants":1,"customers":1,"near":{"lat":13.0827,"lng":80.2707},"rider_capacity":2}'
curl -fsS http://127.0.0.1:8000/api/eval/actors \
  -H 'Content-Type: application/json' -d "$batch" -o "$credentials/actors.json"
uv run python -c 'import json,sys; print({k:len(v) for k,v in json.load(sys.stdin).items()})' < "$credentials/actors.json"
ENABLE_EVAL_ROUTES=false docker compose --profile app up -d
curl --retry 20 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:8000/ready
```

With host Uvicorn, set the flag before starting the process. With the flag off, the route is absent from OpenAPI and returns the standard 404. Disabling creation leaves existing credentials valid until expiration.

- `POST /api/eval/actors` requires the five fields shown. Counts are integers from 0 to 500 per group. Capacity is an integer from 1 to 10. Finite latitude spans −90 to 90 and longitude −180 to 180. Invalid values, additional fields and attempted role selection return 422.
- Success returns 200 with `riders`, `restaurants` and `customers` arrays. Each entry contains a string `id` and `token`. Riders also include `capacity`. Each request creates new actors in one transaction. Restaurants use the exact supplied pickup point. Each rider receives fixed slots numbered 1 through capacity and starts offline.
- Send credentials as `Authorization: Bearer <JWT>`. The server accepts only HS256, requires a subject, role and expiration, then checks the stored actor. Tokens last one hour. Invalid credentials return 401 with a Bearer challenge. Disallowed roles return 403. Order reads conceal unrelated orders with 404.

### Local credentials

Only trusted local operators should run the CLI. These commands use the `batch` and private directory from the example above. They also work with the public hook disabled.

```bash
uv run python -m app.modules.actors.cli create-admin > "$credentials/admin.json"
printf '%s' "$batch" | uv run python -m app.modules.actors.cli create-test-actors > "$credentials/test.json"
actor_id=$(uv run python -c 'import json,sys; print(json.load(sys.stdin)["customers"][0]["id"])' < "$credentials/test.json")
uv run python -m app.modules.actors.cli issue-token "$actor_id" > "$credentials/customer.json"
```

Admin creation and token reissue return `id` and `token`. Reissue reads the existing actor's role from PostgreSQL. Remove the private credential files after use.

## Create, retry and read an order

Start with the [first-run setup](#first-run) or [upgrade an existing stack](#upgrade-from-p01-p02-or-p03). Use the private JSON file from [Evaluation actors](#evaluation-actors) in the same shell. The public evaluation route can stay disabled once you have the credentials.

```bash
uv run python - "$credentials/actors.json" <<'PYTHON'
import json, sys, uuid
import httpx

with open(sys.argv[1]) as source:
    actors = json.load(source)
headers = {"Authorization": "Bearer " + actors["customers"][0]["token"]}
payload = {
    "restaurant_id": actors["restaurants"][0]["id"],
    "delivery_location": {"lat": 13.09, "lng": 80.28},
    "total": 250.25,
}
key = {"Idempotency-Key": str(uuid.uuid4())}
with httpx.Client(base_url="http://127.0.0.1:8000", headers=headers) as client:
    for expected in (201, 200):
        response = client.post("/api/orders", headers=key, json=payload)
        assert response.status_code == expected, response.text
        print(expected, response.json()["id"])
    order = client.get("/api/orders/" + response.json()["id"])
    order.raise_for_status()
    print(order.json())
    with open(sys.argv[1] + ".order", "w") as target:
        json.dump(order.json(), target)
PYTHON
```

- **Create** — `POST /api/orders` requires a customer JWT and exactly one `Idempotency-Key` (1–255 visible ASCII characters, no spaces). Use a fresh key for each intended order. The customer ID comes from the token. New orders return 201 with `id`, `status` (`PLACED`), `total`, `payment_status` (`PENDING`), `rider_id` (null), `created_at` and `updated_at` in UTC.
- **Retry** — Reusing the same key and normalized payload returns 200 with the same ID and current order state. A different restaurant, location or total returns 409 with `IDEMPOTENCY_CONFLICT`. Each customer has an independent key space. Failed transactions release the key.
- **Read** — `GET /api/orders/{id}` permits the owning customer, owning restaurant, assigned rider and admin. Missing and unrelated orders both return 404. A missing restaurant on creation returns 404. Invalid credentials return 401, non-customer creation returns 403 and invalid fields or missing keys return 422.
- **Amount** — Supply a positive JSON number in INR with up to two decimal places, at most 9,999,999,999,999.99. The API validates decimal precision before storing integer paise and returns numeric INR. The competition mock accepts a customer quote. Real commerce would need server-side pricing from a trusted catalog.

The service records each legal transition with actor, timestamp and previous and new state. Payment receipts are stored separately from order status history.

## Pay and accept an order

Run the [order example](#create-retry-and-read-an-order) first. This local provider example reads the saved order and uses the independent signing secret from the API environment. Keep this key on trusted systems. Set `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test` **only for isolated competition evaluation**. A missing or blank key disables the webhook with 503. Existing JWT and order operations remain available.

```bash
uv run python - "$credentials/actors.json" <<'PYTHON'
import hmac, json, sys, time, uuid
from pathlib import Path
import httpx
from app.core.config import APISettings

actors = json.loads(Path(sys.argv[1]).read_text())
order = json.loads(Path(sys.argv[1] + ".order").read_text())
auth = {"Authorization": "Bearer " + actors["restaurants"][0]["token"]}
path = f"/api/orders/{order['id']}/status"
body = json.dumps({"id": str(uuid.uuid4()), "type": "payment.succeeded",
                   "data": {"order_id": order["id"], "amount": order["total"]}}).encode()
key = APISettings().payment_webhook_secret.get_secret_value().encode()
with httpx.Client(base_url="http://127.0.0.1:8000") as client:
    def accept():
        return client.post(path, headers=auth, json={"status": "ACCEPTED"})

    assert accept().status_code == 409
    stamp = str(int(time.time()))
    digest = hmac.digest(key, stamp.encode("ascii") + b"." + body, "sha256").hex()
    headers = {"X-Signature": f"t={stamp},v1={digest}", "Content-Type": "application/json"}
    for _ in range(2):
        payment = client.post("/api/payments/webhook", content=body, headers=headers)
        assert payment.status_code == 200, payment.text
    result = accept().raise_for_status().json()
    assert result == accept().raise_for_status().json()
    print(result["payment_status"], result["status"])  # PAID ACCEPTED
PYTHON
```

- **Webhook** — `POST /api/payments/webhook` requires exactly one `X-Signature` and no JWT. Sign the ASCII Unix timestamp, a period and the unchanged UTF-8 JSON bytes. Missing, malformed, invalid or stale signatures return 401. `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` defaults to 300 in either direction, inclusive.
- **Validation** — Use `payment.succeeded`, an event ID of 1–255 visible ASCII characters without spaces, the order UUID and the exact numeric INR total. Unknown orders return 404. Invalid fields, duplicate properties and mismatched amounts return 422. A rejected event leaves its ID free for correction.
- **Retries** — Success returns 200 with `{"received":true}`. By default an identical retry also returns 200. With `PAYMENT_REJECT_EXACT_REPLAY=true`, the second use of the same authenticated signature returns 409 `PAYMENT_REPLAY`. The example above assumes the default. Re-signing the same logical event with a fresh timestamp is safe in either mode. Reusing its ID with different payment data returns 409. Another valid ID is recorded without applying payment twice. Payment sets `PAID` and leaves the order status unchanged. Payments arriving after cancellation are flagged for manual review. There is no automatic refund.
- **Status** — `POST /api/orders/{id}/status` requires a bearer token and accepts only the `status` field. The owning restaurant can send `{"status":"ACCEPTED"}` for a paid PLACED order. For `{"status":"CANCELLED"}`, the owning customer may cancel while PLACED and the owning restaurant or admin may cancel through READY. Success and same-actor retries of the current change return 200 with the order.
- Invalid credentials return 401, unauthorized actors 403, missing orders 404 and invalid fields 422. Unpaid acceptance returns 409 with `PAYMENT_REQUIRED`. Invalid steps return 409 with `INVALID_TRANSITION`.

## Rider location and candidate lookup

Use the private file from [Evaluation actors](#evaluation-actors) in the same shell. This sends a single ping for the first rider. A rider client sends a fresh point every five seconds.

```bash
uv run python - "$credentials/actors.json" <<'PYTHON'
import json, sys
import httpx

with open(sys.argv[1]) as source:
    rider = json.load(source)["riders"][0]
response = httpx.post(
    f"http://127.0.0.1:8000/api/riders/{rider['id']}/location",
    headers={"Authorization": "Bearer " + rider["token"]},
    json={"lat": 13.0827, "lng": 80.2707},
)
print(response.raise_for_status().json())
PYTHON
```

- `POST /api/riders/{id}/location` requires that rider's JWT. Send only finite JSON numbers `lat` and `lng`. The [Redis GEO range](https://redis.io/docs/latest/commands/geoadd/) is −85.05112878 to 85.05112878 for latitude and −180 to 180 for longitude. The evaluation and delivery coordinate ranges stay unchanged. Pickup points outside GEO coverage yield no candidates.
- A successful write returns 200 with `{"updated":true}`. The API stamps requests on receipt. An older, equal-timestamp or already expired update returns 200 with `{"updated":false}` and leaves the location and expiry unchanged. A new ping renews the rider's 60-second window from receipt. Keep the API and Redis clocks synchronized.
- Invalid credentials return 401, a different rider or role returns 403, and invalid fields return 422. On 503 `RIDER_PRESENCE_UNAVAILABLE`, retry with the latest coordinates. Candidate lookup also fails closed during a Redis outage.
- The internal `app.modules.riders.service.find_candidates` searches from restaurant pickup within 5 km by default. It checks PostgreSQL capacity and Redis freshness, skips riders who moved during the check, and orders equal distances by rider UUID. A GEO entry can remain after expiry until a lookup removes it. Only fresh records qualify. Lookup makes no reservations and has no public endpoint.

Run `uv run pytest -q tests/test_riders_integration.py -k coordinate_order` for a short demonstration with real services. For expiry, races, capacity and outages run `uv run pytest -q tests/test_riders_integration.py`. The expiry test waits one full minute.

## READY and rider offers

For an initialized P04 through P06 stack, keep the existing queue schema. Run the following from the repository root. The API and worker need the same updated code. Keep the existing PostgreSQL volume and signing keys.

```bash
docker compose up -d --wait
uv run alembic upgrade head
docker compose --profile app up -d --force-recreate --no-deps api worker
```

The owning restaurant sends `{"status":"READY"}` to `POST /api/orders/{id}/status` for a paid ACCEPTED order. The response is the usual order with `rider_id` still null. READY, its history entry and the dispatch job commit together. A queue failure rolls back the change and returns 503 `DISPATCH_UNAVAILABLE`. A same-actor retry of READY returns 200 without scheduling extra work.

Run `uv run pytest -q -s tests/test_dispatch_integration.py -k real_expiry` for an isolated walkthrough. It starts the worker after READY, introduces riders, races duplicate jobs and waits for a real 30-second deadline. The test prints measured latencies.

To try the running API, first complete [Pay and accept an order](#pay-and-accept-an-order) with a fresh batch of actors. Use the same shell and an isolated pickup area with no other online riders.

```bash
uv run python - "$credentials/actors.json" <<'PYTHON'
import json, sys, time
from pathlib import Path
import httpx

actors = json.loads(Path(sys.argv[1]).read_text())
order = json.loads(Path(sys.argv[1] + ".order").read_text())
near, far = actors["riders"][:2]
def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}

with httpx.Client(base_url="http://127.0.0.1:8000") as client:
    def ping_both():
        for rider, lat in [(near, 13.0837), (far, 13.0927)]:
            client.post(f"/api/riders/{rider['id']}/location", headers=auth(rider),
                        json={"lat": lat, "lng": 80.2707}).raise_for_status()

    ping_both()
    client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"},
                headers=auth(actors["restaurants"][0])).raise_for_status()
    for second in range(40):
        if second and second % 5 == 0:
            ping_both()
        for rider in (near, far):
            result = client.get(f"/api/riders/{rider['id']}/offers",
                                headers=auth(rider)).raise_for_status().json()
            if result["offers"]:
                print(second, rider["id"], result)
        time.sleep(1)
PYTHON
```

- `GET /api/riders/{id}/offers` requires the matching rider JWT. It returns 200 with `{"offers":[{"offer_id":"…","order_id":"…"}]}` or `{"offers":[]}`. The database clock filters expired offers even if the worker is down. Missing credentials return 401, the wrong role or rider returns 403, and invalid UUIDs return 422.
- The worker rechecks fresh presence, distance ranking and free slot counts after locking the selected rider and slots. Only riders already tried in the current round remain excluded. If a closer rider becomes free, a selected rider fills up or a ping changes the result, it releases the row locks, searches again and defers to the queue after three unstable attempts. The worker reserves a numbered slot for 30 seconds. A pending offer grants no order read access. On timeout, the worker tries an untried rider first. By default, if nobody qualifies it waits 250 ms, then 500 ms, then at most one second between scheduled attempts. A new round can reuse riders after exhausting the current round. Restaurant or admin cancellation releases a pending slot immediately. Cancel the demo order with `{"status":"CANCELLED"}` to stop retries.
- Workers poll for due jobs every 200 ms, use two concurrent jobs by default and retry failures with increasing delays. Every five seconds a periodic task checks [stalled jobs](https://procrastinate.readthedocs.io/en/stable/howto/production/retry_stalled_jobs.html), missing dispatch work and overdue offers. Heartbeats run every three seconds with a 15-second stall threshold. Queueing locks coalesce pending repairs. See [measured results](docs/progress.md#p06--ready-offers-expiry-and-worker-recovery).

## Accept an offer and deliver

Run `uv run pytest -q tests/test_delivery_integration.py -k duplicate_accepts_and_delivery` for a short isolated demonstration with two worker processes. Run `uv run pytest -q tests/test_delivery_integration.py` for all delivery races and the worker restart test. This suite starts its own PostgreSQL and Redis containers and interrupts only its own test worker.

For a local HTTP walkthrough, use a fresh paid, ACCEPTED order from [Pay and accept an order](#pay-and-accept-an-order). Run this example instead of the 40-second timeout example. Keep the same shell, a running worker and an isolated pickup area. The script sends a fresh rider ping, marks the order READY, finds that order's offer and completes delivery.

```bash
uv run python - "$credentials/actors.json" <<'PYTHON'
import json, sys, time
from pathlib import Path
import httpx

actors = json.loads(Path(sys.argv[1]).read_text())
order = json.loads(Path(sys.argv[1] + ".order").read_text())
rider = actors["riders"][0]
auth = {"Authorization": "Bearer " + rider["token"]}
restaurant = {"Authorization": "Bearer " + actors["restaurants"][0]["token"]}
base = f"/api/riders/{rider['id']}"
status = f"/api/orders/{order['id']}/status"
with httpx.Client(base_url="http://127.0.0.1:8000") as client:
    client.post(base + "/location", headers=auth, json={"lat": 13.0837, "lng": 80.2707}).raise_for_status()
    client.post(status, headers=restaurant, json={"status": "READY"}).raise_for_status()
    for _ in range(40):
        rows = client.get(base + "/offers", headers=auth).raise_for_status().json()["offers"]
        match = next((row for row in rows if row["order_id"] == order["id"]), None)
        if match:
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("No matching offer. Check worker logs and other nearby riders.")
    accept = f"{base}/offers/{match['offer_id']}/accept"
    assigned = client.post(accept, headers=auth).raise_for_status().json()
    assert assigned["status"] == "READY" and assigned["rider_id"] == rider["id"]
    assert client.post(accept, headers=auth).raise_for_status().json() == assigned
    for lat in (13.0833, 13.0827):
        time.sleep(5)
        client.post(base + "/location", headers=auth, json={"lat": lat, "lng": 80.2707}).raise_for_status()
    for target in ("PICKED_UP", "DELIVERED"):
        time.sleep(1)
        result = client.post(status, headers=auth, json={"status": target}).raise_for_status()
        print(result.json()["status"])
PYTHON
```

| Request | Who and when | Effect |
|---|---|---|
| `POST /api/riders/{id}/offers/{offerId}/accept` with no body | The online rider named in the JWT, path and pending offer, before its deadline | Returns 200 with the assigned READY order. The existing slot remains held. |
| `POST /api/orders/{id}/status` with `{"status":"PICKED_UP"}` | Assigned rider on READY | Keeps the accepted slot and closes the cancellation window. |
| Same path with `{"status":"DELIVERED"}` | Assigned rider after pickup | Completes the offer, frees the slot and preserves the rider and history. |
| Same path with `{"status":"CANCELLED"}` | Owning restaurant or admin through READY | Releases a pending or accepted slot. Clears an active assignment and revokes rider read access while preserving the acceptance record. |

Only the winning rider can replay the exact acceptance for the current order, including after delivery. A replay returns the current order without adding an event. Retrying the current pickup or delivery status as the same rider is also safe.

Invalid credentials return 401. A disallowed role or a different rider in the path returns 403. Missing offers and offers belonging to a different rider return 404. Invalid UUIDs or a nonempty acceptance body return 422. Expired, superseded, cancelled or otherwise unavailable offers return 409. A rider with expired presence receives 409 `RIDER_OFFLINE` and can ping and retry while the offer remains valid. Redis failure returns 503 and leaves the reservation unchanged.

The server checks [PostgreSQL's actual clock](https://www.postgresql.org/docs/17/functions-datetime.html#FUNCTIONS-DATETIME-CURRENT) after taking the locks. An acceptance that waited past its deadline fails even when the expiry worker has not run.

## Track an order live

Only the owning customer can open `GET /api/orders/{id}/track`. With a running P07 stack, recreate the API to pick up the new code and optional settings. There is no schema change.

```bash
docker compose --profile app up -d --force-recreate --no-deps api
```

For a live demo, complete [Pay and accept an order](#pay-and-accept-an-order) with a fresh order. Start this stream in the same shell **before** running [Accept an offer and deliver](#accept-an-offer-and-deliver). The private header file keeps the bearer token out of the curl command line.

```bash
order_id=$(uv run python -c 'import json,sys; print(json.load(sys.stdin)["id"])' < "$credentials/actors.json.order")
uv run python -c 'import json,sys; print("Authorization: Bearer " + json.load(sys.stdin)["customers"][0]["token"])' \
  < "$credentials/actors.json" > "$credentials/customer.header"
curl -N -fsS -H @"$credentials/customer.header" -H 'Accept: text/event-stream' \
  "http://127.0.0.1:8000/api/orders/$order_id/track" &
tracker=$!
```

Wait for `event: snapshot`, run the delivery example, then use `wait "$tracker"`. Run the stream command again after delivery to receive the final snapshot and exit. For a standalone test with HTTPX-SSE, Uvicorn and a worker, use `uv run pytest -q -s tests/test_tracking_integration.py -k live_delivery`.

Each SSE event contains the complete current view. The event name is `snapshot` on connection, `status` on a stage change, `assignment` when a rider accepts or `location` on movement, expiry or a change in route ETA. ETA updates travel with the event that caused them. For example, an unassigned order looks like this.

```text
event: status
data: {"order_id":"<order UUID>","status":"READY","rider_id":null,"location":null,"eta_seconds":null,"observed_at":"2026-12-25T12:00:00Z","freshness":"unavailable"}
```

- `observed_at` is the UTC snapshot time. A `fresh` rider location contains numeric `lat` and `lng`. An assigned rider with missing or expired presence is `stale`. Unassigned and terminal orders have `unavailable` location. Both cases hide coordinates. A pending offer reveals no rider.
- Approximate travel time is the Haversine distance in km multiplied by `ETA_ROAD_FACTOR` (default 1.3, range 1–10), divided by `ETA_SPEED_KMH` (default 25, range 1–200) and rounded up to whole seconds after conversion. A single delivery goes via the restaurant before pickup and directly to the destination after pickup. A paired delivery includes remaining accepted stops through the customer's destination. The estimate excludes preparation, dwell time and traffic. Unknown and cancelled ETAs are null. Delivery returns zero.
- Redis Pub/Sub carries change signals. A transient Redis presence failure triggers up to two additional tracking reads before a stream closes. Each retry reads fresh data outside any database transaction. The server refreshes from PostgreSQL and Redis on notification and every five idle seconds to catch expiry or missed updates. Rapid pings can coalesce. Reconnect for current state. There is no historical replay. DELIVERED and CANCELLED send a final state and close the connection.
- [FastAPI SSE](https://fastapi.tiangolo.com/tutorial/server-sent-events/) sends idle comment heartbeats about every 15 seconds and sets `Cache-Control: no-cache` and `X-Accel-Buffering: no`. Keep buffering disabled on any intermediary.
- Standard JSON errors apply before streaming. Invalid credentials return 401, other roles 403, an unrelated or missing order 404 and an invalid UUID 422. A failed Redis subscription returns 503. If tracking fails midstream, reconnect to recover.

## Ask about an order

For a running P08 stack, recreate the API with `docker compose --profile app up -d --force-recreate --no-deps api`. There is no new migration. Missing provider credentials enable local answers. Use the same private directory and order from [Pay and accept an order](#pay-and-accept-an-order). This example also creates an admin in your local test database.

```bash
uv run python -m app.modules.actors.cli create-admin > "$credentials/admin.json"
uv run python - "$credentials" <<'PYTHON'
import json, sys
from pathlib import Path
import httpx

folder = Path(sys.argv[1])
owner = json.loads((folder / "actors.json").read_text())["customers"][0]
order_id = json.loads((folder / "actors.json.order").read_text())["id"]
admin = json.loads((folder / "admin.json").read_text())
def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}

with httpx.Client(base_url="http://127.0.0.1:8000", timeout=65) as client:
    for question in ("Where is my order?", "Why is it late?"):
        body = {"order_id": order_id, "question": question}
        result = client.post("/api/support/ask", json=body, headers=auth(owner)).raise_for_status().json()
        print(result["mode"], result["tools"], result["answer"])
    report = client.get(f"/api/admin/orders/{order_id}/delay", headers=auth(admin)).raise_for_status().json()
    print(report["reason_code"], report["evidence"])
PYTHON
```

- `POST /api/support/ask` accepts only an order UUID and a trimmed question of 1–500 characters. Only the owning customer can ask. The response includes `answer`, `mode`, `tools`, `order_id`, `status`, `payment_status`, `rider_id`, `observed_at`, `eta_seconds`, `freshness` and `reason_code`. Unrequested or unavailable fields can be null. A delay assessment with insufficient evidence returns `UNKNOWN`. ETA follows [live tracking](#track-an-order-live).
- `GET /api/admin/orders/{id}/delay` is admin-only. It returns tracking facts, a reason code and evidence with stage and assignment times, elapsed seconds, the threshold, latest offer attempt, state, deadline, the count of persisted EXPIRED offers (`expired_offers`) and any availability check. It never calls the model.
- Both return 200 on success, 401 for invalid credentials, 403 for other roles, 404 for a missing or concealed order and 422 for invalid input. Valid local fallback answers also return 200.

### How delay reasons work

A replacement offer starts its own 30-second response window. The dispatch clock continues from the original READY event until assignment. Once assigned, the pickup clock starts and earlier dispatch timeouts no longer explain the active stage. The first applicable rule wins. Thresholds are positive seconds and include equality. These defaults are operational estimates, independent of the 30-second offer window and 60-second rider presence window.

| Current evidence | Reason |
|---|---|
| PLACED, terminal order or missing timing evidence | `UNKNOWN` |
| ACCEPTED for at least `PREPARATION_DELAY_SECONDS` (1200) | `RESTAURANT_PREPARATION_DELAY` |
| Unassigned READY with a past deadline or an expired attempt | `RIDER_OFFER_TIMEOUT`, including while a new offer is pending. The customer sees earlier expiries and the current pending state separately. An overdue pending row can establish a timeout before worker cleanup. |
| Unassigned READY with the first offer still live after the dispatch threshold | `UNKNOWN`. Report the total wait and pending state. There is no confirmed timeout yet. |
| READY without any offers for at least `DISPATCH_DELAY_SECONDS` (60) | `NO_AVAILABLE_RIDERS` only after an empty live eligibility check. Available riders or unavailable evidence leave the cause `UNKNOWN`. |
| Assigned READY or PICKED_UP with stale presence | `RIDER_OFFLINE`. Redis failure gives `UNKNOWN`. |
| Fresh rider waiting at least `PICKUP_DELAY_SECONDS` (600) since assignment or `DELIVERY_DELAY_SECONDS` (1800) since pickup | `PICKUP_DELAY` or `DELIVERY_DELAY`, respectively |
| Normal preparation, dispatch, offer response or travel within its window | `ON_TIME` |

### Live AI rehearsal

The ordinary evaluation overlay clears the API key so CI and load tests stay offline. For the live check, set `OPENROUTER_API_KEY` privately in the ignored `.env`, set `OPENROUTER_BASE_URL=https://openrouter.ai/api/v1` and choose a free tool-calling primary such as `OPENROUTER_MODEL=google/gemma-4-26b-a4b-it:free`. Keep the private JWT and database configuration from [First run](#first-run). Do not share the output of a rendered Compose configuration or service environment.

Use Bash from the repository root. This creates synthetic actors on a separate, temporary stack. The last overlay enables live calls only for the API. Leave the worker and schema setup on the ordinary evaluation configuration.

```bash
(
  set -e
  dc=(docker compose -p "tomato-ai-$$" -f compose.yaml -f compose.evaluation.yaml)
  live=("${dc[@]}" -f compose.support.yaml)
  trap '"${dc[@]}" --profile app down' EXIT
  "${dc[@]}" up -d --wait
  "${dc[@]}" run --rm api uv run --locked --no-dev alembic upgrade head
  "${dc[@]}" run --rm api uv run --locked --no-dev procrastinate --app=app.infrastructure.queue.app schema --apply
  "${dc[@]}" --profile app up -d worker
  "${live[@]}" --profile app up -d --no-deps api
  url="http://$("${live[@]}" port api 8000)"
  curl --retry 60 --retry-all-errors --retry-delay 2 -fsS "$url/ready"
  PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test uv run python scripts/smoke.py --base-url "$url" --latitude 12 --require-model
)
```

Azure and the live overlay give model selection ten seconds per question by default. They configure `OPENROUTER_FREE_FALLBACK_MODEL=liquid/lfm-3-1.7b:free` alongside a distinct `:free` primary. [OpenRouter routing](https://openrouter.ai/docs/guides/routing/model-fallbacks) can switch models within a request. To enable this in development, set both model IDs in the API environment and recreate the API.

With the free pair configured, the API reserves 40% of the time budget for one retry. It retries invalid tool calls, timeouts and transient provider errors with a stricter prompt, preferring the other model when it can identify which one failed. It never sends the rejected output back. Authentication errors and rate limits with a `Retry-After` header go straight to local selection. Leaving the backup unset in ordinary development limits the API to one request.

- `mode=model` means a validated model tool call was executed. The structured `support_tool_selection` log classifies the returned model as `primary`, `backup` or `other` if its reported identifier differs. Both model routes use the same authorization and tool validation.
- `mode=fallback` means local rules selected the tool. The app still reads authorized facts. Check `support_provider_retry` and `support_provider_fallback` in the API logs if the provider is unavailable or returns invalid calls.
- `--require-model` fails if either question uses local selection. The smoke test compares the paid order, assigned rider, freshness and ETA against the customer stream after two movements. It also checks the delay classification and real offer expiry. The ordinary smoke test permits fallback.

### Check the support provider

Run `uv run pytest -q tests/test_support.py tests/test_support_integration.py` for the offline checks. These use the OpenAI SDK against a local test server and real isolated data services.

For a real check, configure `OPENROUTER_API_KEY` privately in the API's ignored `.env` and use an authorized [tool-calling model](https://openrouter.ai/docs/guides/features/tool-calling). The defaults are `OPENROUTER_BASE_URL=https://openrouter.ai/api/v1`, `OPENROUTER_MODEL=openai/gpt-4o-mini`, `SUPPORT_TIMEOUT_SECONDS=5` and `SUPPORT_MAX_TOOL_CALLS=3` (1–3). A live check can incur provider charges. Use a stable synthetic order and unexpired owner credentials.

```bash
docker compose --profile app up -d --force-recreate --no-deps api
curl --retry 30 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:8000/ready
uv run python scripts/check_support_provider.py "$credentials/actors.json"
```

The script requires `mode=model` and checks each answer's tools and current order state. The API sends only recognized English support words for tool selection. The server supplies the actor and order to read-only tools. A single provider request can select `order_snapshot`, `tracking_eta` or `delay_evidence` with empty arguments. The server writes the factual answer locally. Timeouts, unsupported calls, missing credentials or insufficient tool selection use the same local tools with `mode=fallback`. The API logs the mode and selected tools without recording the question.

## Verify the services

- `GET /health` returns 200 when the API can respond.
- `GET /ready` checks PostgreSQL, the queue table via the queue connection, and Redis PING within a five-second budget. Failure returns 503. Worker availability is checked separately.
- Every response carries `X-Request-ID`. Errors use `{"error":{"code":"NOT_FOUND","message":"Not Found","request_id":"..."}}`. Validation errors use 422, and unexpected errors use 500. Request logs omit query strings and bodies.

Run this manual job with the Compose worker running. Look for `tomato.check_redis` finishing with `Success` in the worker logs.

```bash
uv run procrastinate --app=app.infrastructure.queue.app defer tomato.check_redis
docker compose logs --tail 20 worker
```

## Schema changes

Run `uv run alembic upgrade head` for application migrations and `uv run alembic check` to check for pending changes. Revision `0001_actors` creates actors, restaurants, riders and rider slots. Revision `0002_orders` adds orders, history and customer-scoped idempotency keys. Revision `0003_payment_events` adds provider receipts and limits each order to one applied payment. Revision `0004_offers` adds offer history and exclusive order and rider slot reservations. Revision `0005_assignment_event` links the unique assignment event on an order to its winning offer. Revision `0006_payment_deliveries` stores a unique digest for each verified delivery in strict replay mode. Revision `0007_route_stops` stores paired stops and indexes waiting orders by timestamp and ID. Alembic limits reflection to registered application tables. Review explicit table removals when writing migrations.

For a **Procrastinate upgrade**, record the installed schema version (3.12.0 on this fresh install) and back up the database. Follow the [upstream migration procedure](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/migrations.md). Stop all API and worker processes. With the target release installed locally, list the bundled SQL files.

```bash
migrations=$(uv run procrastinate --app=app.infrastructure.queue.app schema --migrations-path)
ls "$migrations"
```

Apply only outstanding files after the recorded version through the target version, in filename order, including both pre and post scripts. Set `file` to each selected filename in turn. Keep each script separate because some use concurrent indexes.

```bash
docker compose exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$migrations/${file:?select an outstanding SQL file}"
```

Record successful files, restart the updated services and check readiness. Never repeat `schema --apply` on an installed database.

## Tests

```bash
uv lock --check
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
ENABLE_RATE_LIMITING=true ENABLE_BATCH_DISPATCH=true ENABLE_SURGE_ASSIGNMENT=true uv run pytest -q
uv run pytest -q tests/test_bonuses.py tests/test_bonus_integration.py
```

Run `uv run pytest -q tests/test_payments_integration.py` for P04 payment and acceptance races or `uv run pytest -q tests/test_orders_integration.py -k twenty` for the P03 race demonstration. Use `uv run pytest -q tests/test_actors_integration.py` for the P02 walkthrough, `uv run pytest -q tests/test_integration.py` for the P01 transaction demo or `uv run pytest -q -m "not integration"` for unit tests alone. Integration requires a working Docker daemon and permission to start Testcontainers. It starts isolated PostgreSQL and Redis containers and runs migrations and a real one-shot CLI worker. No running development stack is required.

The enqueue helper flushes pending ORM changes and passes the same Psycopg async connection to Procrastinate. The session owns commit, rollback and close. The integration test checks visibility from another session before and after commit, forces rollback, triggers a queue lock conflict and verifies the worker changed the committed row. The test table and job live only in the test suite.
