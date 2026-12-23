# Tomato

Tomato is a real-time food delivery backend. P01 provides a FastAPI service, a separate Procrastinate worker, PostgreSQL 17 and Redis 7.4. The public API currently exposes health checks and documentation. See [phase evidence](docs/progress.md).

## First run

Use Python 3.12, uv, Docker with Compose, and OpenSSL. Run from the repository root. Local ports 5432, 6379 and 8000 must be free. The following Bash command creates a private `.env` only if one does not already exist.

```bash
uv sync --locked
if [ ! -e .env ]; then
  (umask 077 && sed "s/^POSTGRES_PASSWORD=$/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" .env.example > .env)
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

The local URLs in `.env.example` expand the PostgreSQL variables and use `localhost`. Compose supplies `postgres` and `redis` as hostnames inside containers. `DATABASE_URL` uses `postgresql+psycopg://` and `QUEUE_DATABASE_URL` uses `postgresql://`. The rest of both URLs must match. Keep passwords URL-safe. Evaluation routes are disabled by default and arrive in P02.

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

Run `uv run alembic upgrade head` for application migrations and `uv run alembic check` to check for pending changes. P01 has no domain tables or application revisions. Alembic limits reflection to registered application tables. Review explicit table removals when writing migrations.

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
```

Use `uv run pytest -q -m integration` for the transaction demo or `uv run pytest -q -m "not integration"` for unit tests alone. Integration requires a working Docker daemon and permission to start Testcontainers. It starts isolated PostgreSQL and Redis containers and runs migrations and a real one-shot CLI worker. No running development stack is required.

The enqueue helper flushes pending ORM changes and passes the same Psycopg async connection to Procrastinate. The session owns commit, rollback and close. The integration test checks visibility from another session before and after commit, forces rollback, triggers a queue lock conflict and verifies the worker changed the committed row. The test table and job live only in the test suite.
