# Implementation progress

## P01 · Foundation and atomic queue insertion

**PASS · 2026-12-23** — Ready for P02. No later phase started.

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

**Next** — P02 covers authenticated actors, roles and the evaluation route. Evaluation remains off by default.
