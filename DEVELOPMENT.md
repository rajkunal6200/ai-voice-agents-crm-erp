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

The root `.env.example` is the sanitized template; `backend/.env` is ignored by
Git and holds local credentials. To exercise `/signup`, configure a random
`DASHBOARD_OTP_SECRET` and an email delivery provider, then restart the API.
For local development, Gmail SMTP works with `GMAIL_SMTP_USER` and
`GMAIL_APP_PASSWORD`. Render Free blocks outbound SMTP. Without a custom
domain, use the [Google Apps Script HTTPS bridge](docs/GOOGLE_APPS_SCRIPT_EMAIL_BRIDGE.md)
with `NOTIFICATION_EMAIL_API_URL` and `NOTIFICATION_EMAIL_API_TOKEN`. Resend is
another option when you have a verified sending domain.
Generate a 64-character OTP secret with
`python -c "import secrets; print(secrets.token_hex(32))"`. Gmail needs a Google
App Password and 2-Step Verification. See
[Dashboard sign-up](backend/README.md#dashboard-sign-up).

The `seed_erp` and `seed_knowledge` commands are optional local demo data for
the `default` company. Signup creates a separate empty workspace. The optional
`seed_demo_call` command adds synthetic calls, including a simulated failure,
to `default`; do not run it when you want the default dashboard to remain empty.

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
- Keep company records scoped by `company_id`; new signup workspaces must not inherit the `default` demo data.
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
