# Development guide

## Repository layout

- `backend/agent/` contains the LiveKit worker, agents, and tool boundary.
- `backend/app/` contains the API, configuration, database layer, and business services.
- `frontend/` contains the React and TypeScript application.
- `backend/scripts/` contains seeders and operational commands.
- `backend/tests/` contains deterministic tests backed by PostgreSQL.
- `backend/evals/` contains model behavior scenarios.

See [Architecture](docs/ARCHITECTURE.md) for runtime boundaries.

## Set up a development environment

```bash
cp .env.example backend/.env
docker compose up -d
cd backend
uv sync --locked
uv run python -m app.db
cd ../frontend
npm ci
```

Set a private dashboard bootstrap password in `backend/.env` before starting
the API. External provider credentials are optional for the local dashboard
and mocked provider tests.

## Run checks

Run backend commands from `backend/` and frontend commands from `frontend/`. Start Postgres from the repository root.

```bash
cd backend
uv run pytest
uv run ruff check .
uv run mypy app agent
cd ../frontend
npm run lint
npm run build
```

The test suite uses the `voice_crm_test` database on the Compose PostgreSQL service; start Compose from the repository root before running tests. Do not point it at production data. Tests set their database URL before importing application modules because the database engine is created during import.

Evals are separate from unit tests. They exercise model behavior, require an inference provider, and can write data to the configured evaluation database. Run them only with a dedicated test configuration.

## Engineering conventions

- Read runtime configuration through `app.config.settings`; keep secrets out of source control.
- Keep `backend/app/services/` independent of LiveKit. Translate service errors at the agent tool boundary.
- Use asynchronous I/O for database and HTTP operations.
- Put related database writes in a transaction. Preserve database constraints that protect stock and booking availability under concurrent requests.
- Treat agent instructions and tool docstrings as part of the runtime interface. Responses are spoken aloud, so keep caller-facing language concise and plain.
- Keep `uv.lock` and `frontend/package-lock.json` in sync with dependency changes. Use `uv sync --locked` and `npm ci` to verify lockfiles.
- Add or update tests when changing behavior, especially for permissions, company scoping, retries, and database constraints.

## Pre-push checklist

- Run backend tests, lint, and type checks.
- Run the dashboard lint and production build.
- Review the diff for secrets, local artifacts, generated bundles, and unrelated changes.
- Document any provider setup or known product boundary that affects users.
