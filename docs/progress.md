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

**PASS · 2026-12-24** — P02 complete. P03 has not started.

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

No P02 checks remain failed or blocked. The local flag stays off. The shared development database was left untouched. Follow the [P01 upgrade steps](../README.md#upgrade-from-p01) for an existing installation. Future resource-specific ownership checks remain **UNRUN** until those routes exist.

**Next** — P03 covers orders, idempotency and history. Stop here until requested.
