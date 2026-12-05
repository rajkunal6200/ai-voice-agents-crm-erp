# Backend

The backend contains the FastAPI application, LiveKit voice agent, company-scoped business services, database schema, tests, and operational scripts.

## Contents

```text
agent/       LiveKit agent sessions, agent modes, prompts, and tools
app/         FastAPI API, configuration, database, and business services
evals/       Live model behavior scenarios
scripts/     Database seeders and telephony/campaign utilities
tests/       Automated API, service, and database tests
pyproject.toml
uv.lock
```

## Requirements

- Python 3.11 or newer
- `uv`
- Docker Compose and the repository's PostgreSQL/pgvector service

## Set up and run the API

From the repository root, prepare the environment and database:

```bash
cp .env.example backend/.env
docker compose up -d
```

Set `DASHBOARD_BOOTSTRAP_EMAIL` and a private
`DASHBOARD_BOOTSTRAP_PASSWORD` in `backend/.env`, then continue from `backend/`:

```bash
cd backend
uv sync --locked
uv run python -m app.db
uv run python -m scripts.seed_erp
uv run python -m scripts.seed_knowledge
uv run python -m scripts.seed_demo_call
uv run uvicorn app.main:app --reload
```

The API listens on `http://localhost:8000`. The Compose database listens on host port `5434`. The first `seed_knowledge` run downloads the local embedding model; it does not require an embedding API key.

The owner account is created from `DASHBOARD_BOOTSTRAP_EMAIL` and
`DASHBOARD_BOOTSTRAP_PASSWORD` the first time the API starts. Change the example
password before use. Start the frontend separately using
[frontend/README.md](../frontend/README.md).

## Run and test the voice agent

### Text conversation without a phone line

1. Start Postgres and initialize the schema using the setup above.
2. Add the LiveKit project URL, API key, and API secret to `backend/.env`.
3. From `backend/`, run:

   ```bash
   uv run python -m agent.main console --text
   ```

4. Type a customer request, such as a question about sample inventory or an order. Confirm that the agent responds and uses the relevant tool.

Text mode is the first check for tool selection and business logic. LiveKit Inference usage can be billed by the provider. HubSpot is optional; without it, CRM-specific lookups and writes are unavailable, while local ERP data remains available.

### Voice conversation through the local microphone

Use the same LiveKit configuration and run:

```bash
uv run python -m agent.main console
```

Allow microphone access and speak a test request. On Linux, install PortAudio (`sudo apt install libportaudio2`) if the audio device cannot open. The console mode tests speech interaction without buying or routing a phone number.

### Inbound phone call

A real inbound call needs a LiveKit project, a phone number or SIP carrier route, and a reachable agent worker.

1. Configure LiveKit and SIP carrier settings in `backend/.env`.
2. From `backend/`, create or inspect the inbound route. Replace the example
   number with the assigned number in E.164 format:

   ```bash
   uv run python -m scripts.setup_telephony --show
   uv run python -m scripts.setup_telephony --inbound +14155550123 --company-id default
   ```

   Use the real phone number in E.164 format. Configure the carrier to route that number to the LiveKit project.
3. Start the development worker in a separate terminal:

   ```bash
   cd backend
   uv run python -m agent.main dev
   ```
4. Call the number from a test phone. Check worker logs, then review the call
   timeline in the dashboard.

For a production worker use `uv run python -m agent.main start`. Keep only one test call active while validating the route.

### Outbound call

Outbound calls need a HubSpot portal with eligible leads, a configured outbound SIP trunk, and a provider-approved caller ID. Preview the campaign first:

```bash
uv run python -m scripts.run_campaign --dry-run
```

Only after confirming the target list and route, place a single test call:

```bash
uv run python -m scripts.run_campaign --limit 1
```

A real outbound call can incur provider charges and contact a real person. Do not use this command against an unreviewed list.

### Dashboard smoke test without a call

If you only need a call history row for a dashboard walkthrough, run:

```bash
uv run python -m scripts.seed_demo_call
```

This creates sample local history and does not place a call.

## Tests and code checks

Start Postgres from the repository root, then run these commands from `backend/`:

```bash
uv run pytest
uv run ruff check .
uv run mypy app agent
```

The tests use the separate `voice_crm_test` database and mock external providers. They do not verify a real LiveKit call, HubSpot write, calendar event, or message delivery. `evals/` measures model behavior against a configured inference service; evaluations are separate from tests and may write to the configured evaluation database or CRM account.

## Configuration and provider setup

Copy the root `.env.example` to `backend/.env`. Keep credentials out of Git. See [Setup and integrations](../docs/INTEGRATIONS.md) and the [go-live checklist](../docs/GO_LIVE_CHECKLIST.md) for each provider's requirements.
