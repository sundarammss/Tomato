# Implementation progress

## P01 · Foundation and atomic queue insertion

**PASS · 2026-12-23** — Foundation verified before P02.

FastAPI serves liveness, readiness, Swagger and OpenAPI. Request IDs correlate structured logs and sanitized errors. Lifespan owns the SQLAlchemy engine, Redis client and Procrastinate pool. The API and CLI worker build the same task registry. The manual `tomato.check_redis` job verifies connectivity from the worker.

The session flushes its ORM writes and lends its active Psycopg async connection to Procrastinate. A single transaction owns both writes and delays job visibility until commit. Each job that uses the ORM opens its own session. Test data and task registration stay in the test package. Alembic reflects registered application tables only. P01 has no domain schema changes.

### Checks

| Result | Command or check | Evidence |
|---|---|---|
| PASS | `uv sync --locked` and `uv lock --check` | Existing dependency set preserved. 96 packages resolved in the lock check. |
| PASS | `uv run ruff check .` and `uv run ruff format --check .` | No lint findings. 19 files formatted correctly. |
| PASS | `uv run pytest -q` | 13 passed in 14.45 s, no skips. Includes settings, redaction, error envelopes, request IDs, docs, and real integration. |
| PASS | `uv run pytest -q -m integration --tb=short` | One integration test passed in isolation. Testcontainers ran PostgreSQL 17 and Redis 7.4. |
| PASS | `uv run alembic upgrade head`, `uv run alembic check`, `uv run procrastinate --app=app.infrastructure.queue.app healthchecks` | Host processes reached localhost. Reapplying Alembic succeeded and detected no pending changes after queue installation. |
| PASS | `git diff --check` | No whitespace errors. |

The separate reader saw no row or job before commit. The writer saw both pending writes. Forced rollback left neither, commit exposed both, and a duplicate queueing lock raised `AlreadyEnqueued` and rolled back its flushed row. A CLI worker launched with `--app=tests.worker.app worker --queues=p01 --one-shot` exited successfully. Its job changed the committed row to processed and the only job ended in `succeeded`.

### Compose rehearsal

Ran the [first-run commands](../README.md#first-run) under a separate project name with temporary storage. To reproduce the checks with free local ports, use this equivalent temporary override. The database and cache contents disappear when their containers stop. Use the README for persistent development data.

```bash
work=$(mktemp -d)
cat > "$work/check.yaml" <<'YAML'
services:
  postgres:
    volumes: !override
      - type: tmpfs
        target: /var/lib/postgresql/data
  redis:
    volumes: !override
      - type: tmpfs
        target: /data
YAML
dc=(docker compose -p "tomato-p01-$$" -f compose.yaml -f "$work/check.yaml")
"${dc[@]}" up -d --wait
"${dc[@]}" run --rm api uv run --locked --no-dev alembic upgrade head
"${dc[@]}" run --rm api uv run --locked --no-dev procrastinate --app=app.infrastructure.queue.app schema --apply
"${dc[@]}" --profile app up -d
"${dc[@]}" --profile app ps
curl --retry 15 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:8000/ready
"${dc[@]}" exec -T api uv run --locked --no-dev alembic check
"${dc[@]}" exec -T api uv run --locked --no-dev procrastinate --app=app.infrastructure.queue.app defer tomato.check_redis
"${dc[@]}" logs --tail 12 worker
```

- **PASS** — Both data services became healthy. The API and worker ran with runtime packages only. The two database hosts resolved from configuration as `postgres` and the cache host as `redis`.
- **PASS** — HTTP GET on `http://127.0.0.1:8000/docs`, `/openapi.json`, `/health` and `/ready` succeeded. OpenAPI listed only `/health` and `/ready`. The integration test saw 503 before the queue schema existed and 200 after installation.
- **PASS** — Worker logs showed success for `tomato.check_redis`. A direct query of `procrastinate_jobs` confirmed `succeeded`. After `stop worker`, the worker logged shutdown and exited 0.
- **PASS** — With `stop redis` and separately `stop postgres`, readiness returned 503 while liveness returned 200. After `up -d --wait redis`, readiness recovered to 200. API shutdown logged completion on SIGTERM (container exit 143). The temporary project was removed with `--profile app down` without deleting shared volumes.

### Limits and next step

No failed or blocked P01 checks remain. **UNRUN** — Upgrading a pre-existing older Procrastinate installation and restarting with persistent volumes. The rehearsal used a fresh 3.12.0 schema. The [upgrade instructions](../README.md#schema-changes) keep vendor SQL separate from application migrations. Readiness checks dependencies, while the worker is verified by running a job.

## P02 · JWT, roles and evaluation actors

**PASS · 2026-12-24** — P02 verified again before P03.

### Behavior and decisions

- `POST /api/eval/actors` appears only when `ENABLE_EVAL_ROUTES=true`. The default stays off. The [README](../README.md#evaluation-actors) covers the public contract, flag and local credential commands.
- Alembic revision `0001_actors` creates `actors`, `restaurants`, `riders` and `rider_slots`. Actor IDs are opaque UUID strings. Provisioning inserts records and signs credentials inside one transaction. The response is returned after commit. Each restaurant uses the requested center. Rider creation leaves Redis presence empty.
- Each rider gets slots 1 through capacity. The composite primary key prevents duplicate slot numbers per rider. Capacity is fixed at creation and has no update operation.
- Chosen bounds are 0–500 actors per group and 1–10 slots per rider. This supports the evaluation load while bounding the number of records per call. An all-zero batch returns three empty arrays.
- One-hour HS256 tokens have a unique token ID. Authentication requires a valid signature, canonical subject, expiry and role matching the stored actor. Authorization separately checks allowed roles and subject identity. The API and local CLI require a separate signing key. The CLI can create an admin or test batch and reissue a token for a stored identity. There is no public role selector.

### Verification

| Result | Check | Evidence |
|---|---|---|
| PASS | P01 baseline before edits · `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q` | 13 passed in 14.67 s, including the real worker and transaction rollback. |
| PASS | `uv run pytest -q tests/test_integration.py --tb=short` | P01 queue regression passed with the P02 migration installed. |
| PASS | `uv run pytest -q tests/test_actors_integration.py --tb=short` | Six actor integration tests passed on isolated PostgreSQL 17 and Redis 7.4. |
| PASS | Final `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved, no lint or whitespace issues, 33 files formatted. |
| PASS | Final `uv run pytest -q` | 41 passed in 34.97 s. No failures or skips. Includes all previous checks in the test suite. |

The final suite also verified these cases.

- **Migrations** — Applied the queue schema before the actor migration, ran `alembic upgrade head`, `alembic downgrade base`, queue health checks, then upgraded again and ran `alembic check`. The existing queue schema survived. Downgrade was tested only on a disposable database.
- **Credentials** — All three evaluation groups authenticated immediately. Invalid, expired, modified, unknown-subject and stored-role-mismatch tokens returned 401. A valid actor using another rider’s ID or a disallowed role received 403. Test-only protected routes exercised the actual dependencies. Extra fields, admin selection and invalid values returned 422.
- **Atomicity and concurrency** — A forced signing failure rolled back all four tables. PostgreSQL rejected duplicate slot keys. Seven simultaneous requests, including 100 riders and 200 customers in one batch, committed 318 distinct actors and tokens, 108 riders, six restaurants and 220 slots.
- **Compose** — Ran the [fresh install](../README.md#first-run) in a separate project with tmpfs data mounts and an ephemeral loopback API port. Runtime-only API and worker started. Readiness and docs returned 200. With evaluation enabled, the sample request produced four valid tokens and four slots. Disabling evaluation removed the OpenAPI operation and returned 404. The local admin CLI succeeded with evaluation disabled. The P01 Redis check job reached `succeeded`. Removed the temporary stack without deleting shared volumes.

### Scope and next step

No P02 checks remain failed or blocked. The local flag stays off. The shared development database was left untouched. See the [upgrade instructions](../README.md#upgrade-from-p01-p02-or-p03) for an existing installation.

## P03 · Orders, idempotency and history

**PASS · 2026-12-24** — Creation and retrieval were verified again before P04.

### Behavior and decisions

- `POST /api/orders` accepts a customer JWT, exactly one `Idempotency-Key` and the restaurant, delivery coordinates and numeric INR total. It returns 201 for creation, 200 with the same ID and current state on a matching retry, and 409 for changed input. The key is scoped to the authenticated customer.
- `GET /api/orders/{id}` permits the owner, owning restaurant, assigned rider or admin. Missing orders and unrelated actors receive the same 404. See the [request walkthrough](../README.md#create-retry-and-read-an-order) for examples, validation bounds and error codes.
- Migration `0002_orders` follows `0001_actors`. The first insert claims the customer and key using PostgreSQL `ON CONFLICT DO NOTHING RETURNING`. Only the winner creates the order and initial event. A deferred composite foreign key checks order ownership at commit. Under PostgreSQL READ COMMITTED, a conflicting request uses a new statement to read the committed winner and compare fingerprints. Rollback releases the claim.
- Fingerprints cover the canonical restaurant UUID, validated coordinates and integer paise. Decimal JSON parsing prevents an extra fraction of a paisa disappearing before validation. The mock accepts customer quotes. Trusted pricing remains outside the competition contract.
- The domain service applies authorization, payment prerequisites, legal steps, cancellation limits and terminal states. Each successful step appends the actor, UTC timestamp and old/new state. A partial unique index permits only one initial event per order. New orders start PLACED with payment PENDING and no rider.

### Verification

| Result | Command or check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q` | 41 passed in 39.87 s, including P02 credentials, role boundaries and the P01 real worker. |
| PASS | `uv run pytest -q tests/test_actors_integration.py tests/test_integration.py --tb=short` | 7 passed with the new migration. Upgrade, downgrade, reapplication, queue schema preservation and worker execution all succeeded. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved. Lint, formatting for 43 files and whitespace checks passed. |
| PASS | `uv run pytest -q --tb=short` | 88 passed in 57.32 s, no skips. Included 73 unit and 15 integration cases using isolated PostgreSQL 17 and Redis 7.4. |
| PASS | `uv run pytest -q tests/test_orders_integration.py -k twenty` | Both race cases passed independently in 18.00 s. Six other tests were deselected. |

The 20-request test used a synchronization barrier and separate request sessions. With identical input, one request returned 201 and 19 returned 200 with the same ID. Racing two totals ten times each produced one 201, nine matching replays and ten 409 conflicts. In each case the committed counts increased by exactly one order, one initial event and one key.

Tests also verified two customers using the same key, invalid totals and locations, unknown restaurants, cross-actor reads, rollback after explicitly flushing all three rows, key reuse after failure and current-state replay after an internal cancellation. PostgreSQL rejected an invalid amount, duplicate placement history and a key reassigned to the wrong customer.

A separate temporary Compose project ran the README fresh installation with runtime-only dependencies, evaluation enabled, tmpfs storage and an ephemeral loopback port. Three live HTTP races with 20 requests each produced three 201 responses and 57 replays. Direct PostgreSQL counts showed three orders, three events and three keys. Each readback, cross-customer 404 and changed-total 409 passed. Readiness, docs, OpenAPI and `alembic check` passed. The temporary stack was removed without modifying shared data.

### Scope and next step

No failed or blocked P03 checks remain. Status changes were tested internally. Payment verification, public status changes and real rider assignment are outside P03. The shared development database was left untouched.

## P04 · Signed payments and restaurant acceptance

**PASS · 2026-12-24** — A signed success unlocks one restaurant acceptance. Invalid requests leave orders and payment receipts unchanged.

### Behavior and decisions

- `POST /api/payments/webhook` verifies a single `X-Signature` over the timestamp, a literal period and the original bytes using HMAC-SHA256 and [Python's digest comparison](https://docs.python.org/3.12/library/hmac.html#hmac.compare_digest). Verification runs before FastAPI parses JSON. Each delivery must be within the configured tolerance, inclusive of ±300 seconds by default. The webhook requires no JWT and returns 503 without a signing key.
- Orders and webhooks share decimal JSON parsing, reject duplicate properties and compare integer paise. A matching amount is required even for a second provider ID. For retries, a normalized fingerprint covers the ID, event type, order UUID and paise. A fresh signature or re-encoded JSON can therefore represent the same payment. A conflicting use of the ID returns 409.
- Migration `0003_payment_events` gives provider IDs a global primary key. A partial unique index also limits each order to one applied receipt. PostgreSQL resolves competing claims even when requests lock different orders. If an amount check fails, the transaction rolls back the claim. A valid second ID is retained for audit without updating the already paid order.
- Payment, acceptance and cancellation take the same [PostgreSQL row lock](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-ROWS) before deciding. Payment changes only payment state and the update time. A cancelled order stays CANCELLED when paid late and the receipt has `requires_review=true`.
- `POST /api/orders/{id}/status` checks the JWT and ownership. The owning restaurant can accept a paid PLACED order. The customer can cancel while PLACED, and the owning restaurant or an admin can cancel through READY. A retry by the actor who made the current change returns the order without adding history. See the [signed walkthrough](../README.md#pay-and-accept-an-order) for the request bodies, settings and response codes.

### Verification

| Result | Command or check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q` | 88 passed in 55.57 s. P03 replay, conflicting payloads, rollback, access checks and both 20-request races passed. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages, unchanged dependencies and lockfile, 53 formatted Python files. |
| PASS | `uv run pytest -q` | 135 passed in 75.64 s, no skips. 108 unit and 27 integration cases, including PostgreSQL 17, Redis 7.4, migrations up/down/up, queue schema preservation and actual worker execution. |
| PASS | `uv run pytest -q tests/test_payments_integration.py` | All 12 P04 integration cases passed independently in 16.39 s. |
| PASS | Temporary Compose project with runtime-only packages, tmpfs databases and a random loopback port | API and worker started. `/ready` returned 200 after startup retries and `alembic check` detected no outstanding operations. |

The concurrency tests ran 20 identical payment requests and separately 20 distinct IDs on one order. Each run applied payment once. Twenty concurrent restaurant requests added one ACCEPTED event. Two orders racing for the same provider ID produced one 200 and one 409. Customer cancellation racing acceptance had one winner. Racing payment with cancellation preserved both the money and the terminal status.

Tests also covered malformed and stale signatures, altered whitespace, wrong secrets, missing orders, incorrect totals, attempted payment overrides, unauthorized transitions, rollback after flush and rejection of a second applied receipt by PostgreSQL.

The live HTTP rehearsal used two orders. Unpaid acceptance returned 409 and tampered bodies returned 401. Each order received 20 valid deliveries of one signed event and 20 acceptance attempts. SQL showed two applied receipts, one flagged for review, two placements, one acceptance and one cancellation. The temporary stack was removed and shared development data was left untouched.

### Scope and next step

No P04 checks remain failed or blocked. Existing stacks need the [upgrade steps](../README.md#upgrade-from-p01-p02-or-p03). A private webhook key is configured in the ignored local `.env`. Refunds remain manual. READY and rider order transitions are unavailable.

## P05 · Rider location and nearest eligible candidates

**PASS · 2026-12-24** — Known coordinates produced the expected order and each fresh ping renewed the online window.

### Behavior and decisions

- `POST /api/riders/{id}/location` requires a stored rider identity matching the URL. Only finite `lat` and `lng` within Redis GEO limits are accepted. The [README walkthrough](../README.md#rider-location-and-candidate-lookup) covers the request, the 200 response with `updated`, and 401, 403, 422 and retryable 503 errors.
- The API records receipt time in microseconds before authentication. One Redis Lua script compares timestamps, writes GEO in longitude, latitude order and sets the precise location hash to expire 60 seconds from receipt. Equal, older and already expired updates cannot move the rider or extend presence. No location history goes to PostgreSQL.
- Internal `find_candidates` uses [GEOSEARCH](https://redis.io/docs/latest/commands/geosearch/) from the restaurant with a default 5 km radius, ascending distances and position hashes. It expands the nearest results until enough riders qualify and all ties at the boundary are included. Equal distances use ascending rider UUID. A caller can exclude specific riders.
- PostgreSQL verifies rider role, fixed slots and capacity. Each assigned nonterminal order consumes one slot. The existing schema already supplies these facts. No new migration, dependency or environment setting was needed. Tests seed assigned orders directly in isolated PostgreSQL because no assignment endpoint exists in P05.
- After the capacity read, a second Redis script checks receipt age, expiry and whether the GEO position still matches the search. Stale members are removed in the same operation as the freshness check, so cleanup cannot delete a newly refreshed location. Redis errors stop lookup and produce a sanitized retryable failure.

### Verification

| Result | Check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv run pytest -q` | 135 passed in 73.71 s, including signed payment, conflicting and concurrent retries, rollback, cancellation and exactly one restaurant acceptance. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved, 60 files formatted, no lint or whitespace findings. |
| PASS | `uv run pytest -q` | 166 passed in 149.69 s, no skips. 129 unit and 37 integration cases including all P01–P04 regressions, PostgreSQL 17, Redis 7.4, migration checks and the real Procrastinate worker. |
| PASS | `uv run pytest -q tests/test_riders_integration.py -k coordinate_order` | One passed in 13.79 s, nine deselected. Verified raw GEO coordinate order, movement, exclusions and riders just inside and outside 5 km. |
| PASS | Isolated Compose rehearsal with runtime dependencies, tmpfs data and loopback HTTP | Readiness passed after startup, `alembic check` found no outstanding operations, cross-rider writes returned 403 and lookup followed movement. |

The wall-clock test used the actual 60-second TTL. Both riders were eligible just before the first expiry. Only the rider refreshed after five seconds remained eligible after it. Lookup removed the stale GEO entry and a new ping immediately restored eligibility.

Twenty synchronized updates retained the newest timestamp, coordinates and expiry. A delayed HTTP request could not overwrite the newer point. A rider reconnecting during lookup survived cleanup. A first page of 16 full riders and a first page of stale entries both exposed the next eligible rider. Another test checked 20 tied riders across pages.

The live API accepted real rider pings. Internal distances changed from 1.1124 and 2.2246 km to 0.5561 and 1.1124 km, reversing the rider order. With only the temporary Redis container stopped, the endpoint returned 503 and the lookup raised the corresponding error. After restart, fresh pings reproduced both rankings. The temporary project was removed without touching shared data.

### Scope and next step

Location expiry is automatic. GEO cleanup is lazy in searched areas. The API and Redis clocks should be synchronized. Candidate lookup is a snapshot and reserves no capacity. P06 adds the reservation step.

## P06 · READY, offers, expiry and worker recovery

**PASS · 2026-12-25** — Durable READY, exclusive reservations and automatic reoffers passed with a real worker.

### Behavior and decisions

- The owning restaurant can move a paid ACCEPTED order to READY. The API locks the order and commits its transition, event and `tomato.dispatch` job using the same Psycopg connection. The P01 enqueue helper now accepts a queueing lock and schedule time. Its original import remains available. A failed enqueue rolls back all three changes. An identical READY retry by the same actor is safe.
- Migration `0004_offers` adds attempt and round history. Each offer references an existing numbered rider slot. Partial unique indexes allow one PENDING or ACCEPTED hold per order and per slot. A separate unique index on orders with a non-null acceptance timestamp preserves the single historical winner rule after release. Uniqueness within a round prevents a second attempt with the same rider.
- The worker searches outside row locks. It then locks the order, rider and slot in order, checks that no newer attempt or assignment won, rechecks available capacity and validates the searched position against fresh Redis presence. This final Redis call has a 250 ms budget with client retries disabled. Failed candidates release their locks before another candidate is tried. A reservation consumes capacity without setting `orders.rider_id`.
- The PostgreSQL clock supplies the offer creation time and the 30-second deadline. The offer and its scheduled expiry job commit together. The job targets one ID and deadline. It rechecks after locking, reschedules early work and ignores obsolete work. Expiry releases the hold and queues the next attempt atomically. A rider already tried in this round only qualifies again after remaining candidates are exhausted. Empty searches schedule retries after 250 ms, 500 ms and then one second. No worker sleeps or holds a connection for the response window.
- `GET /api/riders/{id}/offers` requires that rider's JWT and returns only unexpired pending offer and order IDs. A pending offer grants no order access. Restaurant or admin cancellation invalidates the pending offer in the order transaction. A queued timer for a cancelled offer can finish harmlessly.
- The API and worker register the same tasks. The CLI worker owns its SQLAlchemy and Redis pools, opens independent sessions per job and defaults to four concurrent jobs with 200 ms polling. Exceptions use bounded retries. Every five seconds a periodic task checks stalled jobs and up to 100 stranded orders and 100 overdue offers. Heartbeats run every three seconds with a 15-second threshold. Queueing locks deduplicate pending repairs. Savepoints isolate duplicate queue inserts during repair and retries. See the [upgrade and walkthrough](../README.md#ready-and-rider-offers).

### Verification

| Result | Check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv run pytest -q tests/test_riders.py tests/test_riders_integration.py` | All 31 P05 checks passed in 79.62 s including movement, capacity, the full 60-second presence window, renewal, concurrent writes and outage handling. |
| PASS | `uv run pytest -q tests/test_dispatch_integration.py -k "not real_expiry" --tb=short --show-capture=no` | Seven passed in 19.70 s, one deselected. Includes queue conflict rollback, duplicate and early expiry, concurrent reservations, rechecks, repair and database constraints. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved, 71 formatted files, no lint or whitespace findings. No dependency or configuration additions. |
| PASS | `uv run pytest -q --tb=short --show-capture=no` | 185 passed in 194.94 s, no skips. 140 unit and 45 integration cases covered all previous phases, migrations up/down/up, queue preservation, real workers, the 30-second deadline and 60-second rider expiry. |
| PASS | Isolated Compose rehearsal | Runtime-only API and worker, PostgreSQL 17 and Redis 7.4 started with tmpfs storage and loopback HTTP. Readiness, queue installation and `alembic check` succeeded. The temporary stack was removed without changing development data. |

Four synchronized dispatches competed for the same nearest rider across two orders. Each order received one offer on a different rider. Three orders racing for two slots produced two holds. Cancelling one immediately freed its slot. Direct database checks rejected a nonexistent slot, two holds for one order or slot and a second historical acceptance. A forced queue collision left ACCEPTED unchanged without a READY event. A separate failure after scheduling expiry rolled back both the reservation and the job.

The P01 job-count assertion now counts its own queue because periodic reconciliation also enqueues work. P04 still rejects illegal jumps. The legal ACCEPTED → READY step is now tested with the dispatch queue installed.

### Observed latency

The worker test ran one active order at a time with two eligible riders and one CLI worker. READY took 44 ms with the worker stopped. After startup and a search without riders, a fresh ping produced a visible offer in 520 ms. With the worker warm and six duplicate dispatch jobs, the first offer appeared in 115 ms. A real 30-second wait produced the next rider's offer 275 ms after the database deadline.

A separate Compose run used one paid order, two riders sending fresh locations, one worker with four concurrent job slots and an HTTP client polling roughly every 50 ms around the expected events. READY to first visible offer was 182 ms. The second rider saw the replacement 30.225 s after the first was observed. SQL measured 257.593 ms from deadline to replacement creation. Both deadlines were exactly 30 seconds from creation. The final states were EXPIRED and CANCELLED. Nine reconciliation jobs completed successfully. These are individual local smoke measurements.

### Scope and next step

P06 simulated a stalled job with a missing worker heartbeat and verified its recovery in PostgreSQL. P07 adds process termination and the rider delivery flow.

## P07 · Offer acceptance, pickup and delivery

**PASS · 2026-12-25** — Delivery and dispatch races verified through HTTP and PostgreSQL.

`POST /api/riders/{id}/offers/{offerId}/accept` takes no body. The rider must match the JWT, path and offer. A new acceptance requires fresh Redis presence and a valid reservation for an unassigned paid READY order. An offline rider can ping and retry before expiry. A Redis outage returns 503 without changing the reservation.

Acceptance, timeout and cancellation lock the order, rider, numbered slot and offer in that order. PostgreSQL's `clock_timestamp()` is read after the locks and bounded presence check, so time spent waiting counts against the deadline. Equality is expired. The transaction changes PENDING to ACCEPTED on the existing slot, assigns the rider and writes a READY → READY history entry. Migration `0005_assignment_event` links this entry to the offer and limits each order to one assignment. Restaurant READY retries still find the original restaurant event.

Only the assigned rider can use the existing status endpoint for PICKED_UP and then DELIVERED. Pickup retains the reservation. Delivery completes the offer and frees its slot. A winning rider can retry the same acceptance through delivery and receive the current order without new writes. A restaurant or admin can cancel through READY. Cancellation releases either kind of hold and clears the current rider to revoke access, preserving the original acceptance timestamp and assignment event.

### Checks

| Result | Check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv run pytest -q tests/test_dispatch.py tests/test_dispatch_integration.py --tb=short --show-capture=no` | All 19 P06 checks passed in 53.95 s, including duplicate dispatch, enqueue rollback, delayed worker startup, a new ping and real 30-second expiry with replacement. |
| PASS | `uv run pytest -q tests/test_delivery_integration.py::TestDeliveryRaces --tb=short --show-capture=no -x` | 11 passed in 27.46 s with two CLI workers. |
| FAIL → fixed | Initial full suite, reproduced with `uv run pytest -q tests/test_delivery_integration.py -k redis_outage --tb=short` | 211 passed and one failed. After the expected 503 the fixture deleted the Redis client before testing rollback. It now restores the original client in a finally block. |
| PASS | `uv run pytest -q tests/test_delivery_integration.py -k "redis_outage or duplicate_accepts_and_delivery" --tb=short --show-capture=no` | Three passed in 20.18 s, 12 deselected. Forced rollback left the reservation pending and the next acceptance succeeded. |
| PASS | Populated PostgreSQL 17 upgrade rehearsal | Ran `alembic upgrade 0004_offers`, seeded a paid READY order with three events and a pending offer, ran `alembic upgrade head` twice and `alembic check`. Existing data survived unchanged, no schema drift was detected and a duplicate assignment violated `uq_order_assignment`. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved and 76 files formatted. No lint or whitespace findings. No dependency changes. |
| PASS | `uv run pytest -q --tb=short --show-capture=no` | Final run passed all 212 tests in 232.69 s, including 152 unit and 60 integration cases across P01–P07. No skips. |

### Race and recovery evidence

Requests started together at a barrier using separate sessions. Fresh reads verified committed winners, events, reservation state and slot reuse. Ten duplicate accepts competed with a wrong rider and an early timeout. Repeated pickup and delivery each wrote one event. A stale acceptance lost to a replacement, and cancellation left no held slot regardless of which request won first. Two distinct worker IDs were observed dispatching while blocked on the same rider. Two orders competing for one slot and three competing for two slots each left exactly one waiting order. Delivery made the freed slot available to that order without a fresh ping.

One acceptance waited behind a real rider lock across its deadline and returned 409 before the expiry job ran. The deadline races adjust only the relevant test rows. The P06 regression waits the actual 30 seconds. A separate test killed an isolated worker with SIGKILL while dispatch was blocked in PostgreSQL. No partial offer survived. A restarted worker retried the same job successfully and left one pending reservation.

### HTTP walkthrough and scope

An isolated Compose stack used PostgreSQL 17, Redis 7.4, a runtime-only API and two workers. Readiness and `alembic check` passed. With two online capacity-one riders, the first offer was visible 182 ms after READY. Twelve concurrent HTTP accepts returned the same assigned order with a single assignment in SQL. The wrong rider was denied. The winner picked up and delivered, and the customer read back DELIVERED. Without a new ping, the same rider received the next order on the same slot 144 ms after its READY. After cancellation of that second order, neither terminal order held a slot. These are single local observations. The temporary stack was removed and the shared development database was left unchanged.

**Demo** — `uv run pytest -q tests/test_delivery_integration.py -k duplicate_accepts_and_delivery` runs the isolated two-worker delivery flow. See the [HTTP example](../README.md#accept-an-offer-and-deliver) for a manual walkthrough.

## P08 · Live SSE tracking and ETA

**PASS · 2026-12-25** — Owner-only live tracking and ETA verified across API processes and through Compose.

### Behavior and decisions

- `GET /api/orders/{id}/track` checks the customer JWT and ownership before opening the stream. Other roles receive 403 and unrelated customers receive 404. The first event is always the current snapshot. Each subsequent status, assignment or location event includes the full state and approximate ETA. Delivery and cancellation hide location, send the final state and close. A terminal reconnect receives one snapshot.
- Status and assignment handlers publish a Redis signal only after PostgreSQL commits a real change. A retry does not publish again. The existing atomic location script signals only the updated rider's channel after accepting a newer ping. Messages contain no coordinates. Pending offers create no rider subscription. No new tables or dependencies were needed.
- Each stream waits for the order subscription acknowledgement before reading current state. Once assigned, it also subscribes to that rider before reading the location. A short PostgreSQL session verifies the owner and current assignment after the Redis read. This prevents a racing cancellation from leaking the next location. A shared event flag coalesces bursts while FastAPI bounds the outgoing buffers. Disconnects close both subscriptions. A five-second idle refresh detects missed notifications and stale presence. A lost connection can recover by opening a fresh stream.
- The ETA formula uses Haversine distance via the restaurant before pickup and directly to the destination afterwards. Defaults are 25 km/h and a 1.3 road factor, configurable in `.env`. The estimate excludes traffic, stops and preparation. Unknown or cancelled ETAs are null, delivery is zero. The [README walkthrough](../README.md#track-an-order-live) covers event fields, freshness, error codes, heartbeats, headers and reconnects.

### Verification

| Result | Check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv run pytest -q tests/test_acceptance.py tests/test_delivery_integration.py --tb=short --show-capture=no` | 27 passed in 50.20 s. P07 delivery, capacity reuse, concurrent acceptance, timeout and cancellation races, and worker restart passed. |
| PASS | `uv run pytest -q -s tests/test_tracking_integration.py -k live_delivery --tb=short` | A real HTTPX-SSE client connected to a separate Uvicorn process. A CLI worker dispatched the order. The three READY estimates were 646, 729 and 833 seconds, then 417 at pickup and zero at delivery. |
| PASS | `uv run pytest -q tests/test_tracking.py tests/test_tracking_integration.py --tb=short --show-capture=no` | All 23 P08 tests passed in 48.41 s. Includes 15 unit and eight integration cases with real PostgreSQL 17 and Redis 7.4. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved, 83 files formatted and no lint or whitespace findings. Local documentation links and Bash examples passed static checks. |
| PASS | `uv run pytest -q --tb=short --show-capture=no` | 235 passed in 281.04 s with no skips. All 167 unit and 68 integration tests passed across P01–P08, including the real 30-second offer expiry, 60-second presence expiry and worker recovery checks. |
| PASS | Isolated Compose first run, `alembic check` and README curl walkthrough | Runtime-only API and worker started with temporary database and Redis storage on an isolated project. Readiness passed after startup retries. No outstanding migration operations. The project was removed without touching development data. |

### Evidence and limits

A second database session observed the committed state at publish time. Failed transitions and idempotent replays produced no extra publications. A deliberately dropped cancellation signal still led to a terminal event on refresh. Expiring only the test rider's Redis key produced null location and ETA until a fresh ping. A ten-ping burst returned the latest point with no checked-out session between reads. A controlled cancellation between the location read and database check suppressed that point.

Two concurrent customers tracked separate orders sharing a capacity-two rider. Only assigned orders received movement. Cancelling one stopped that subscription while the other continued. Redis subscriber counts returned to zero on disconnect and completion. Other checks covered authorization, the 15-second idle comment, early Redis failure, anti-buffering headers and reconnection after missed movement.

The Compose run used the README commands on a dynamic loopback port. `curl -N` saw ACCEPTED, READY, assignment, two movements five seconds apart, pickup and delivery. ETA went from 263 to 255 to 243 seconds, remained 243 at the restaurant and reached zero at delivery. The stream closed on its own.

This is a current-state stream. Rapid updates can coalesce and reconnects do not replay history. Each client uses one order subscription and at most one rider subscription. Production proxy behavior and high-load capacity remain unverified.

## P09 · Grounded support and operational delay reasons

**PASS · 2026-12-26** — P09 implementation and local acceptance checks passed. The external OpenRouter check remains unrun.

### Behavior and decisions

- `POST /api/support/ask` takes a customer JWT, order UUID and question. The API checks ownership before any provider call, releases the session and reauthorizes when it reads the facts. While a provider response was paused in a test, the pool had zero checked-out connections. A simultaneous cancellation succeeded and the answer reflected CANCELLED.
- A lifespan-managed asynchronous OpenAI client asks an OpenRouter-compatible model to select read-only functions. The model receives only recognized English support words. It cannot supply an order ID, actor, query or mutation. The server checks the entire tool list and its empty arguments before execution. The provider gets one request, a five-second default timeout and no retries. The server limits distinct function requests to three by default.
- `order_snapshot`, `tracking_eta` and `delay_evidence` share a read-only PostgreSQL repeatable-read snapshot. Tracking reuses P08 presence and ETA. Dispatch eligibility reuses the P05 search with Redis cleanup disabled. Evidence uses existing history, latest offer, assignment, pickup and database time. No schema, queue, package or lockfile change was required.
- The server renders the answer and factual fields from tool outputs. It ignores model prose. Mode and selected tools appear in logs and responses. Missing credentials, invalid tool selections and provider failures run the same tools using deterministic selection. An unavailable Redis service gives unknown freshness and ETA for an assigned rider. Expired presence instead provides evidence of an offline rider.
- `GET /api/admin/orders/{id}/delay` returns the current reason and supporting evidence, including time thresholds. This route requires an admin JWT and never invokes a provider. See [support setup and precedence](../README.md#ask-about-an-order) for the operational defaults and public contract.

### Verification

| Result | Check | Observed outcome |
|---|---|---|
| PASS | Before edits, `uv run pytest -q tests/test_tracking.py tests/test_tracking_integration.py --tb=short --show-capture=no` | 23 passed in 51.93 s. P08 authorization, assignment, two movements and ETA changes, pickup, delivery, stale data, reconnects and disconnect cleanup passed. |
| PASS | `uv run pytest -q tests/test_support.py tests/test_support_integration.py --tb=short --show-capture=no` | 41 passed in 23.33 s. Includes 36 unit and five integration tests with PostgreSQL 17, Redis 7.4, the real SDK and a local HTTP test server. |
| PASS | `.venv/bin/pytest -q -m 'not integration' --tb=short` | 203 passed in 0.76 s, 73 integration tests deselected. |
| PASS | `uv run pytest -q tests/test_support_integration.py -k sdk_tracking_and_delay --tb=short --show-capture=no` | Standalone walkthrough passed in 13.20 s with four tests deselected. |
| FAIL | Initial `uv run pytest -q --tb=short --show-capture=no` | 275 passed and one failed in 299.25 s. The P05 pre-expiry search found only the renewed rider. The original test failed before recording the remaining TTL, so the exact timing of that search is unknown. |
| PASS | `uv run pytest -q tests/test_riders_integration.py -k location_renewal_expiry_and_return --tb=short --show-capture=no` | One passed in 72.55 s, nine deselected. The test now checks the exact 60-second deadline, follows Redis time instead of relying on one long sleep and checks the TTL before and after the search in the last 1.2 seconds. The production window is unchanged. |
| PASS | Final `uv run pytest -q --tb=short --show-capture=no --junitxml=/tmp/tomato-p09-final-1798280957.xml` | After an interrupted rerun, a fresh run passed all 276 tests in 304.54 s. The saved report confirms 203 unit and 73 integration cases across P01–P09, including the corrected presence test, with zero failures, errors or skips. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved, 93 Python files formatted, no lint or whitespace findings. |
| PASS | Isolated Compose first run, `alembic check`, README support commands and `uv run python scripts/check_support_provider.py "$credentials/actors.json"` with temporary loopback ports | The runtime-only API and worker started. No migration drift. An ACCEPTED order showed ON_TIME after seven seconds against 1200. Both fallback answers matched the current order. The script exited nonzero on fallback and passed when a second API process used a controlled loopback provider. Temporary services and storage were removed. |
| UNRUN | External OpenRouter model | No `OPENROUTER_API_KEY` was present. Use the [provider check](../README.md#check-the-support-provider) with an authorized key and synthetic order. The local provider tests verify the SDK path and response handling only. |

### Failure and concurrency checks

Unrelated customers received 404 and forbidden roles received 403 before provider access. Unsupported functions, malformed inputs, cross-order arguments, repeated or excessive calls, a provider 503 and timeout all failed safely. Prompt injection could not cancel or read another order. Fabricated delivery, traffic and ETA claims did not appear in answers. Tests confirmed that customer questions returned the expected tools and current facts for fresh movement, stale presence and delivery.

An overdue preparation, empty live search, expired response window, overdue pickup, overdue delivery and stale rider each returned the corresponding reason. Tests adjusted timestamps only in isolated fixtures. A live replacement supersedes an older timeout. Availability checks preserved stale GEO entries. No offer was issued or expired by a support read.

**Demo** — `uv run pytest -q tests/test_support_integration.py -k sdk_tracking_and_delay` follows an order through assignment, movement, pickup, loss of rider presence and delivery using the local provider fixture.

**Next** — P10 covers black-box acceptance and the simulator. It has not started.

## P10 · Black-box acceptance and simulation

**PASS · Local evaluation · 2026-12-26** — [Reproduction commands](../README.md#local-evaluation-and-simulator) use the existing FastAPI and Procrastinate processes with PostgreSQL 17 and Redis 7.4. The evaluation overlay isolates the data and enables actor creation, the public test signing key and strict replay handling. Normal Compose retains private development settings. The rehearsal uses synthetic actors and the existing support fallback.

### What changed

- A ping between GEO search and slot reservation used to skip the closest rider even when they stayed closest. Dispatch now checks the fresh position and the current distance ordering against the eligibility snapshot. On movement it releases locks and retries, then schedules another job after three unstable searches. A unique held slot and one winning offer per order remain database invariants. The new races cover staying first, falling behind, being overtaken, leaving the radius and persistent movement.
- Offer polls now read the signed subject's actor and unexpired offers in one outer join. The server still checks the stored role and path ownership, even with an empty inbox. The connection pool reuses its existing maximum of 15 connections. Location writes still use Redis GEO and the 60-second presence record.
- Migration `0006_payment_deliveries` adds a unique digest of the verified signature. Strict mode claims it in the event transaction. Ten identical concurrent requests produced one 200 and nine 409 responses. A fresh signature can retry the same event without applying payment again. Older database rows have no original signature, so strict replay detection starts when enabled. No receipt pruning is implemented.
- The two clients use only documented HTTP and SSE routes. The separate SQL audit checks accepted offers against order ownership and sweeps reservation intervals to measure peak occupancy. The simulator bounds polling, staggers moving riders, uses a separate SSE pool and cancels its task group on request failures. A CI workflow runs the suite and a disposable smoke and small streamed run.

### Checks and observations

| Result | Command or scenario | Evidence |
|---|---|---|
| PASS | Fresh Compose project, Alembic upgrade, queue schema installation, startup, repeat upgrade and `alembic check` | Readiness succeeded and no schema drift was detected. Repeated with another fresh project after the first load failure. |
| PASS | `uv run python scripts/smoke.py --base-url "$url" --latitude 12` | Both runs passed. The second run observed the replacement rider after 30.44 s from the READY request. Late acceptance returned 409. Confirmed ownership, exact signed replay, unpaid rejection, two SSE moves with changing ETA, terminal state and both local support questions. |
| FAIL | Initial 300 orders over 110 s, 100 riders, 1 s poll target, 32 connections and tracking | One tracking read timed out. The initial client stopped polling and finished only 164 orders. The API logged a Redis read timeout. Only 1,386 pings completed. This exposed saturation and motivated the query, pool and simulator changes. |
| FAIL | Same two-minute test after bounding pollers and optimizing SQL | All 300 assigned once. At timeout 281 deliveries were acknowledged and 285 had committed by the SQL check. The remaining 15 slots belonged to unfinished orders in that run. The worker's p95 to first offer was 307 ms. Client p95 to assignment reached 10.47 s. |
| PASS | 200-order burst, 100 moving riders, capacity 2, seed 42, concurrency 12 and 2 s poll target | 200/200 delivered in 57.14 s, 1,217 pings. Client READY-to-first-offer p50/p95 6.26/13.07 s and assignment 7.30/13.68 s. Database first-offer p50/p95 197/375 ms. Tracking disabled for this run. |
| PASS | 300 orders, 100 moving riders, capacity 2, seed 42, `--duration 100 --timeout 120 --concurrency 16 --poll-interval 3 --track` | 300/300 delivered in 108.04 s. 2,242 pings, 2,622 polls, 300 completed streams with movement. Client first-offer p50/p95 2.18/7.66 s, assignment 2.65/8.38 s and tracking connection to first event 476/782 ms. Database first-offer p50/p95 138/222 ms. |
| PASS | `scripts/check_simulation.sql` on the two successful full workloads | Each order had exactly one winning offer and the correct final rider. Peak held slots per rider was two. Zero over-capacity intervals, expired offers, remaining holds, outstanding orders or client errors. |
| PASS | `uv run python scripts/simulator.py --base-url "$url" --latitude 13 --orders 8 --riders 4 --track` | Final small rehearsal completed 8/8 deliveries and streams in 9.35 s. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | Lock resolved 96 packages. All 98 Python files formatted and no lint or whitespace findings. |
| FAIL | Repeat of the 100-second admission schedule while regression tests were running | After 31.56 s a transient Redis read exceeded 250 ms and closed one stream. The client cancelled the workload and reported 25 deliveries instead of continuing to issue orders. Added up to two bounded retries of the live location read in tracking only. The order and rider binding is still checked after reading Redis. |
| PASS | `uv run pytest -q --tb=short` | 280 passed before poll optimization. The subsequent full run passed 294 in 428.88 s, including 79 integration cases. This preceded the last simulator error test and two tracking retry cases. |
| PASS | `uv run pytest -q -m 'not integration' --tb=short` | 216 passed, 79 deselected after adding the simulator bootstrap failure case and before adding the final two tracking cases. |
| PASS | `uv run pytest -q tests/test_tracking.py tests/test_tracking_integration.py tests/test_simulator.py --tb=short` | All 38 passed in 93.32 s after the tracking fix. This covers transient and sustained Redis errors, real streaming, loss of authorization on cancellation and simulator failure handling. |
| PASS | Final `uv run pytest -q -m 'not integration' --tb=short` | 218 passed and 79 integration cases deselected. The total of 297 distinct tests is covered across runs. |
| PASS | Fresh single-process stack smoke after the tracking fix | Both scenarios passed. Replacement after 30.71 s, correct late rejection and no Alembic drift. |
| FAIL | Same streamed load on the fresh single-process stack | The client cancelled after 63.07 s with 83 deliveries and a tracking interruption. The API logged repeated Redis timeouts, and the client completed only 221 polls. Bounded read retries alone could not sustain the workload. |
| PASS | Evaluation overlay with `WEB_CONCURRENCY=3`, clean install and smoke | Verified three Uvicorn processes inside the API service and one separate queue worker. The normal development profile is unchanged. No schema drift. Replacement arrived after 30.36 s, and the first rider's late request was rejected. |
| PASS | Final 300-order streamed run using the README command | 300/300 delivered in 108.46 s, 2,256 pings, 3,588 polls and 300/300 streams with movement and a terminal event. Zero errors, outstanding orders, timeouts or replacements. First observed offer p50/p95 1,985/2,864 ms, acceptance 2,058/2,921 ms, first live snapshot 66/119 ms. SQL confirmed 300 first offers, 67/107 ms p50/p95 to create the offer and 2,890 ms p95 to accept. Each order had one correct winner, peak occupancy was two, zero intervals exceeded capacity and zero holds remained. |
| PASS | Final default 200-order burst with 100 riders and capacity two on the same evaluation profile | 200/200 delivered in 33.85 s, 767 pings and 1,311 polls. Zero errors, timeouts, replacements, duplicate winners or over-capacity intervals. No holds remained. First observed offer p50/p95 7.35/9.29 s, acceptance 7.53/9.53 s. SQL first-offer p50/p95 5.83/7.21 s. |
| UNRUN | Hosted GitHub Actions, public deployment and external AI provider | Only local services and the existing fallback were used. No publication, external model call, deployment or bonus work. |

### Walkthrough and limits

An offer reserves one numbered slot, and the order and slot constraints prevent competing workers from creating duplicate holds. A successful acceptance consumes the same reservation. The database clock is checked after acquiring the locks, so even an unprocessed expiry job cannot make a late acceptance valid. A second signature for a payment can create a delivery receipt without creating another payment effect.

The three-process API profile shares HTTP and tracking work while keeping dispatch in the queue worker. All three API processes use PostgreSQL and Redis to see the same state. The 300-order test admitted orders for 100 seconds and included six simulated seconds in transit. The unpaced burst had higher tail latency, including time waiting for the worker. Production capacity remains unverified. All temporary projects were removed.

**Demo** — Follow [Local evaluation and simulator](../README.md#local-evaluation-and-simulator). The SQL output separates worker latency from acceptance and polling delays.

**Next** — External AI integration, bonuses, repository visibility and deployment remain deferred by request.

## M7 · Live OpenRouter integration after P10

**Local API with external tool selection · 2026-12-26** — The [live AI rehearsal](../README.md#live-ai-rehearsal) uses the existing async OpenAI SDK, PostgreSQL, Redis, SSE and dispatch worker. The optional Compose overlay enables the key for the API while ordinary evaluation remains offline. Credentials stay out of version control. No schema, public route or response changes.

OpenRouter selects a function. The server validates the name and empty arguments, binds the authenticated owner, re-reads facts and builds the answer. The optional free backup travels in the same request with a single time budget. The application checks that backup and primary are distinct free variants. An invalid provider call or exhausted provider route still leads to local selection. A successful HTTP response alone cannot establish live AI operation.

| Result | Check | Evidence |
|---|---|---|
| FAIL | Initial provider probes | The configured free Gemma route returned HTTP 429. An initial alternate route timed out at 5 and 15 seconds. Both failures selected local tools. |
| PASS | `uv run python scripts/smoke.py --base-url "$url" --require-model --latitude 12` on a fresh synthetic stack | The backup Liquid model selected tracking_eta. Gemma selected delay_evidence. Both responses were in model mode, agreed with the assigned READY order and matched the SSE ETA of 436 seconds. Delay evidence indicated normal progress. The order was delivered. The ignored first offer in the second scenario was replaced after 30.20 s and late acceptance was rejected. |
| PASS | Real 60-second no-supply scenario | Created a paid READY order in an area with zero riders. A different customer received 404 and the customer could not read the admin report (403). The admin report initially said ON_TIME. At 61 seconds it reported NO_AVAILABLE_RIDERS with an empty eligibility check. The model-selected delay_evidence response agreed and left the rider and ETA unknown. The restaurant cancelled the test order afterwards. |
| PASS | `uv run pytest -q tests/test_support.py tests/test_support_integration.py tests/test_http.py tests/test_config.py --tb=short --show-capture=no` | 66 passed in 19.14 s. Includes the controlled SDK provider, rate limiting, invalid tool arguments, authorization and free backup validation. |
| PASS | Offline smoke after recreating only the temporary API without the live overlay | Both answers used fallback and matched the 429-second SSE estimate. Delivery and the late-acceptance scenario passed. Replacement was observed after 30.33 s. Temporary services were removed. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved and 98 Python files formatted. No lint or whitespace findings. The README rehearsal passed Bash syntax validation. The private key was absent from the changed files. |
| PASS | `uv run pytest -q --tb=short --show-capture=no` | All 309 tests passed in 338.01 s. The suite uses isolated services and a controlled local model fixture. The external model checks above ran separately. |

**M7 live verification passed locally.** The model chose which facts to read. The order, rider, ETA and delay classification came from authorized tools. A future provider outage can still produce `mode=fallback`. Use the strict smoke check when demonstrating a live model. Public deployment, hosted evaluation and bonus features remain outside this verification.

## B1, B2 and B3 · Optional hackathon bonuses

### What changed

- **B1 · Shared throttling.** Redis increments a signed actor's per-operation counter and records expiry in one atomic script. Public operations and invalid credentials use a hashed peer address. Expiry stays fixed on rejection. HTTP 429 carries the standard error and a whole-second `Retry-After`. A stream consumes one opening request. Redis errors and limiter timeouts log a warning and allow the underlying operation to enforce its usual checks.
- **B2 · Paired dispatch.** Migration `0007_route_stops` adds a waiting-order index and a durable four-stop plan joined to two independent offer attempts. The worker checks proximity, detours, time budgets and the nearest rider for both orders before taking locks. It locks orders in UUID order, then the rider and slots, checks the two positions and deadline again and commits both offers and expiry jobs atomically. An incompatible or lost pairing falls back to ordinary dispatch.
- **B2 · Access and ETA.** The rider-only routes endpoint derives remaining stops from accepted offers and active orders. Partial acceptance, cancellation, expiry and delivery remove inapplicable stops without rewriting another order's history. Tracking and support share one route-aware calculation. Notifications after commit let the affected customer see the ETA change without exposing the other order or its destination.
- **B3 · Local pressure.** A missed search samples the last 60 seconds of waiting demand and free slots on fresh riders within 5 km. Delays are bounded to 125–1,000 ms, with an upper bound of 250 ms at age 30 seconds. This preserves eligibility, ranking, capacity and the actual acceptance deadline.
- The [bonus walkthrough](../README.md#optional-bonuses) documents each independent flag, the exact budgets, the rider response and the disposable Compose demo. All flags default off. No new package or service is required. The CI matrix runs both configurations.

### Verification and corrections

The first anonymous-window test shared the provisioning client's address with earlier setup. A separate address isolates the window. The first all-enabled suite had two failures in 331 tests. The actor test now checks for exactly five expiring counters when enabled and an empty Redis database when disabled. The recovery test creates the overdue reservation before making the two other orders READY so that a valid pair cannot consume its stranded-order fixture.

A subsequent cross-process burst under concurrent workloads exposed a 250 ms Redis timeout. The limiter's availability policy allowed all 70 requests. The limiter now uses the same two-second budget as location writes. The assertion remains exactly 60 successful requests and 10 HTTP 429 responses. The initial evaluation stack also logged one limiter timeout before the API restart.

| Result | Check | Observations |
|---|---|---|
| PASS | Original regression suite with switches off | 309 passed in 345.24 s. |
| PASS | Fresh Compose evaluation with `compose.bonuses.yaml` | Applied app migrations, installed the queue schema once, repeated `alembic upgrade head` and ran `alembic check`. No drift. Three API processes and the independent worker reached the temporary PostgreSQL 17 and Redis 7.4 services. |
| PASS | `scripts/check_bonuses.py --latitude 14` and again after API restart at latitude 17 | The rider saw only the accepted order at first. Accepting its peer changed the far customer's live ETA from 393 to 405 seconds in the first run and 392 to 403 in the second. Both deliveries followed the ordered stops and left an empty route. 15 of 70 additional location requests returned 429 after five normal pings. Offer polling remained available. |
| PASS | Queue and surge comparison in `tests/test_bonus_integration.py` | On the same orders, measured PostgreSQL retry schedules changed from 250 to 500 ms with zero supply, 250 to 125 ms with three waiting and two slots, and 1,000 to 250 ms for a 70-second-old order elsewhere. Balanced demand preserved the base delay. The worker logged two waiting orders and zero slots with retry delays of 500 and 1,000 ms in the demo. |
| PASS | Initial seed-42 burst under concurrent test traffic | 200/200 delivered in 59.19 s. 16 pairs accepted. Client first-offer p95 was 15.27 s. Database first-offer p95 was 11.67 s. |
| PASS | Initial streamed simulation under concurrent test traffic | 300/300 delivered in 109.11 s. 300 streams with movement and completion, 11 accepted pairs. Client first-offer p95 4.74 s, database first-offer p95 804 ms. SQL found zero incorrect winners, excess reservations, held slots or invalid pairs in either simulation. |
| PASS | Standard payment, nearest-rider, support, tracking, delivery and expiry smoke before and after limiter correction | Real replacement after 30.58 s at latitude 12 and 31.29 s at latitude 18. Both rejected late acceptance. Evaluation overlay deliberately used local support fallback. |
| PASS | Final streamed simulation at latitude 19 using `--orders 300 --riders 100 --capacity 2 --seed 42 --duration 100 --timeout 120 --concurrency 16 --poll-interval 3 --track` | 300/300 delivered in 108.91 s with 2,263 pings and 3,579 polls. All 300 streams showed movement and completion. Client p50/p95 first offer 2.03/3.34 s, assignment 2.32/3.80 s and first tracking event 286/535 ms. PostgreSQL first offer 291/604 ms, peak occupancy two, 20 fully accepted pairs. Zero timeouts, replacements, duplicate winners, excess capacity, invalid pairs, outstanding orders, errors or new limiter warnings. |
| PASS | `ENABLE_RATE_LIMITING=true ENABLE_BATCH_DISPATCH=true ENABLE_SURGE_ASSIGNMENT=true uv run pytest -q --tb=short --show-capture=no` | 333 passed in 488.50 s. No skips. |
| PASS | `ENABLE_RATE_LIMITING=false ENABLE_BATCH_DISPATCH=false ENABLE_SURGE_ASSIGNMENT=false uv run pytest -q --tb=short --show-capture=no` | 333 passed in 431.21 s. No skips. Bonus-specific tests turn the features on in their own fixtures even on a default installation. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages resolved, 106 files formatted, no lint or whitespace errors. |
| PASS | Standalone burst after the test suites finished, latitude 20, `--orders 200 --riders 100 --capacity 2 --seed 42` | 200/200 delivered in 35.07 s, 797 pings and 1,617 polls. SQL confirmed 10 accepted pairs, peak occupancy two, no excess reservations, incorrect winners, invalid pairs or remaining holds. Zero errors, timeouts, replacements or new limiter warnings. Client p50/p95 first offer 10.30/13.35 s, assignment 10.48/13.44 s. Database first-offer p50/p95 9.50/11.99 s. |
| UNRUN | Hosted CI, public deployment, external AI calls with bonuses and public evaluation | Local synthetic workloads only. Both disposable stacks were removed. |

**B1–B3 passed locally.** The unpaced, single-pickup burst still has high offer latency, including time in the worker queue. The paced 300-order run met the two-minute target. Neither run establishes production throughput. The route is guidance, with per-order status rules enforced independently. A Redis outage can temporarily disable throttling. Public deployment and the optional UI remain outside this change.

**Demo** — Run [Optional bonuses](../README.md#optional-bonuses) on a new temporary project. For the concurrency walkthrough, run `uv run pytest -q tests/test_bonus_integration.py`. A race for the last slot forces single dispatch, a failed second expiry enqueue rolls back the whole pair, and a throttled reconnection leaves an existing stream open.

## M4 and M7 · Dispatch correctness, concentrated demand and delay evidence

### Reproduction and fixes

- **FAIL before correction.** The saved external audit reproduced C receiving the offer twice, once per bonus configuration. A had regained capacity before B filled up. The regression now lives in `tests/test_dispatch_integration.py` and also covers A becoming free while B still has a slot.
- **M4.** Removed the snapshot of unavailable riders. Dispatch reranks on a lost reservation, checks current SQL capacity and fresh Redis distance order under the reservation locks, and retains only round-specific exclusions. A slow check rolls back before another search. Three unstable passes defer through the existing queue. Unique order and slot constraints and the 30-second deadline are unchanged.
- **M4.** A bounded group of queued first attempts with identical pickup coordinates shares the initial search, selected rider locks, slot reads, final ranking and transactional expiry enqueue. The worker takes order locks in UUID order, then rider locks in UUID order, then numbered slots. A conflict invalidates the plan. No waiting timer was added. B2 independently decides whether two orders can share a persisted itinerary. No schema, broker or package change.
- **FAIL before correction.** Two real expiry transactions and a live third offer yielded `ON_TIME` at 65 seconds of READY wait. The ops and customer tools now read the count of expired attempts alongside the latest offer in one consistent snapshot. A pending replacement preserves `RIDER_OFFER_TIMEOUT` and its own response window. An overdue first pending offer without a proven cause gives `UNKNOWN`. Assignment changes the stage clock to pickup.

### Burst measurements

Used the [isolated benchmark](../README.md#measure-a-concentrated-burst) with a new area per run, three API processes, 200 orders, 100 moving riders, capacity two, seed 42, common pickup, 12 HTTP connections, two-second poll target and no pacing. Runs were sequential. Each row is one observation. Client timing includes HTTP requests and polling. The SQL timing ends at the worker's offer timestamp.

| Configuration | Database first offer p95 | Client assignment p95 | Delivered | Accepted routes |
|---|---:|---:|---:|---:|
| Previous code, one worker × four jobs, bonuses on, prior investigation | 14.42 s | 16.45 s | 200 | 18 |
| Intermediate grouped code, one worker × four jobs | 5.31 s | 7.38 s | 200 | 87 |
| Grouped code, one worker × two jobs | 1.26 s | 6.48 s | 200 | 74 |
| Grouped code, two workers × two jobs each | 2.77 s | 6.76 s | 200 | 80 |
| Final default, one worker × two jobs, bonuses off | 1.66 s | 4.18 s | 200 | 0 |
| Final default, one worker × two jobs, bonuses on | 1.35 s | 6.13 s | 200 | 77 |

All five new bursts delivered every order with zero incorrect winners, over-capacity intervals, open holds, invalid routes or offer expiries. The initial two-job run logged one ranking timeout followed by a successful queue retry. The final code handles a timed-out recheck by releasing the transaction and reranking. Final runs logged no tracebacks. Lower concurrency limits redundant planning for a shared pickup. Different hardware or a geographically distributed workload can favor a different setting. Use the worker's `--concurrency` override to compare. Earlier and intermediate runs used different revisions, so the table does not isolate a causal effect for each individual change.

### Final verification

| Result | Check | Evidence |
|---|---|---|
| PASS | Original external race test, both flag configurations | 2 passed in 24.22 s on the final code. The closer released rider won both times. The repository adds variants with B still available. |
| PASS | `scripts/dispatch_timings.py` on the final enabled burst | 200 records. READY to successful worker invocation p50/p95 125/944 ms, reservation work 217/585 ms. Percentiles are computed separately. The SQL audit and client use different start and end points. |
| PASS | Paced simulation at latitude 20, `--orders 300 --riders 100 --capacity 2 --seed 42 --duration 100 --timeout 120 --concurrency 16 --poll-interval 3 --track` | 300/300 delivered in 109.14 s. 300 streams with movement and completion. Client p95 first offer 2.89 s, assignment 2.95 s, first tracking event 177 ms. Database first-offer p95 223 ms. Worker wait and reservation p95 44 and 195 ms. Zero duplicate winners, capacity violations, outstanding orders, expired offers or replacements. |
| PASS | Saved wall-clock three-rider scenario against the disposable API | `ON_TIME` at 2 s. At 32 s support returned `RIDER_OFFER_TIMEOUT` with one earlier expiry. At 62 and 65 s it reported two earlier expiries and a pending third offer. The third rider accepted with a bodyless request and delivered the order. |
| PASS | `scripts/smoke.py` and `scripts/check_bonuses.py` | Payments, access control, nearest rider, movement, ETA, support and delivery passed. The timeout scenario saw a replacement after 30.40 s and rejected late acceptance. The pair changed the second ETA from 378 to 387 seconds. The burst throttled 15 requests and preserved polling. |
| PASS | `uv lock --check`, `uv run ruff check .`, `uv run ruff format --check .`, `git diff --check` | 96 packages, 111 formatted files, no lint or whitespace errors. Migration to head on a fresh database, queue schema installation and `alembic check` passed. |
| PASS | Both full regression runs below | 350 passed per configuration, no failures or skips. The runs took 447.36 s and 445.89 s on separate disposable test databases. The tests include simultaneous group planning, rollback, bounded reranking, cancellation, real expiry, the model tool path via a loopback provider and provider fallback. |
| UNRUN | 24-hour sustained capacity, hosted evaluation and live OpenRouter calls | No production throughput claim. The HTTP rehearsal used local fallback and the integration tests exercised the SDK against a local provider. The temporary benchmark stack was removed. |

```bash
ENABLE_RATE_LIMITING=true ENABLE_BATCH_DISPATCH=true ENABLE_SURGE_ASSIGNMENT=true uv run pytest -q --tb=short --show-capture=no
ENABLE_RATE_LIMITING=false ENABLE_BATCH_DISPATCH=false ENABLE_SURGE_ASSIGNMENT=false uv run pytest -q --tb=short --show-capture=no
```

**Remaining limit.** The common-pickup optimization targets concentrated restaurant demand. It does not combine unrelated pickup locations. End-to-end burst acceptance still includes polling and HTTP contention. Verify sustained load and the production topology separately before making a 50,000-orders-per-day claim.
