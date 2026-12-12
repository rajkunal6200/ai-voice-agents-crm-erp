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
uv run uvicorn app.main:app --reload
```

The API listens on `http://localhost:8000`. The Compose database listens on
host port `5434`. The first `seed_knowledge` run downloads the local embedding
model; it does not require an embedding API key. The sample ERP and knowledge
seeders add data to the `default` company only. A company created through
`/signup` starts empty and remains isolated from that sample data.

The owner account is created from `DASHBOARD_BOOTSTRAP_EMAIL` and
`DASHBOARD_BOOTSTRAP_PASSWORD` the first time the API starts. Change the example
password before use. Start the frontend separately using
[frontend/README.md](../frontend/README.md).

## Dashboard sign-up

Public sign-up is available at `/signup`. Before requesting email codes, set a
unique 64-character `DASHBOARD_OTP_SECRET` in `backend/.env`. Generate it with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Choose one email delivery option:

- **Resend HTTPS API (Render Free):** Set `RESEND_API_KEY` and
  `RESEND_FROM_EMAIL` to a sender on a domain verified with Resend. Requests
  use HTTPS, so they work on Render Free. For a small app, Resend's current
  Free plan includes 3,000 transactional emails per month and a 100-per-day
  limit; check its current [pricing](https://resend.com/pricing).
- **Google Apps Script email bridge (Render Free, no custom domain):** Follow
  [the setup guide](../docs/GOOGLE_APPS_SCRIPT_EMAIL_BRIDGE.md), then set
  `NOTIFICATION_EMAIL_API_URL` and `NOTIFICATION_EMAIL_API_TOKEN` in Render.
  The shared token protects the public Apps Script endpoint. This takes
  priority over Resend and Gmail SMTP.
- **Other email bridge:** Set `NOTIFICATION_EMAIL_API_URL` to your HTTPS
  delivery endpoint. If `NOTIFICATION_EMAIL_API_TOKEN` is set, the endpoint
  must validate `bridge_token` and return JSON `{ "accepted": true }`.
- **Gmail SMTP (local or paid hosting):** Set `GMAIL_SMTP_USER` to the sender
  address and `GMAIL_APP_PASSWORD` to a Google App Password with spaces
  removed. The defaults are `GMAIL_SMTP_HOST=smtp.gmail.com` and
  `GMAIL_SMTP_PORT=587`. Enable 2-Step Verification on the Google account
  before creating its App Password; a regular account password will not work.
  Render Free blocks SMTP ports 25, 465, and 587, so Gmail SMTP will not send
  from a Free web service.

Restart the API after changing `backend/.env`. Open the dashboard's `/signup`
page, enter an email address, and choose **Email me a code**. Codes expire
after ten minutes and can be resent after the cooldown. The endpoint returns a
generic response to protect account privacy. If no code arrives, check the
inbox and spam folder, then verify the delivery settings before requesting a
new one.

Sign-up creates a new company and a manager account scoped to that company.
The company begins with no calls, appointments, orders, or sample products. The
bootstrap owner is separate and can administer all companies.

## Run and test the voice agent

### Text conversation without a phone line

1. Start Postgres and initialize the schema using the setup above.
2. Add the LiveKit project URL, API key, and API secret to `backend/.env`.
3. From `backend/`, run:

   ```bash
   uv run python -m agent.main console --text
   ```

4. Type a customer request, such as a question about sample inventory or an order. Confirm that the agent responds and uses the relevant tool.

Text mode is the first check for tool selection and business logic. LiveKit Inference usage can be billed by the provider. HubSpot is optional: without a company token, CRM lookups and writes are skipped and local ERP data remains available. A configured HubSpot account can still be unavailable during a provider outage.

### Dashboard browser microphone test

Company setup includes **Test Your Agent** above **Phone numbers**. Locally, run `uv run python -m agent.main start` in a separate terminal. The Render Blueprint includes an on-demand free web service for the worker; the API wakes it when a browser test starts. A sleeping free service can take a while to start, so the first test call may take longer to connect. The API and worker both need `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET`. The dashboard must be served from localhost or HTTPS so the browser can request microphone access. Each workspace gets five minutes total, shared across its test calls; a started call uses at least 15 seconds. The agent works from an isolated copy of that workspace's settings, products, knowledge, and appointment hours; test bookings, orders, and tickets appear in the panel and are cleared from that copy before the next test. Test calls do not touch live calendars or CRM records or send customer notifications. Callers can interrupt the agent; it stops speaking, listens, and then responds to the new point while keeping the unfinished request in context. LiveKit inference usage can still be billed.

### Voice conversation through the local microphone

Use the same LiveKit configuration and run:

```bash
uv run python -m agent.main console
```

Allow microphone access and speak a test request. On Linux, install PortAudio (`sudo apt install libportaudio2`) if the audio device cannot open. The console mode tests speech interaction without buying or routing a phone number.

### Inbound phone call

A real inbound call needs a LiveKit project, a phone number or SIP carrier route, and a reachable agent worker. Company managers can add an existing number from **Company setup → Phone numbers**; the API needs `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET`. The dashboard configures LiveKit routing but does not purchase numbers or change settings in Twilio or another carrier.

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

For an optional dashboard walkthrough, run:

```bash
uv run python -m scripts.seed_demo_call
```

This creates synthetic successful and failed calls in the `default` company; it
does not place a call or contact HubSpot. The failed row contains a simulated
provider error for the demo. Do not run this seeder when you want an empty
default dashboard. New signup workspaces are separate and stay empty either
way.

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
