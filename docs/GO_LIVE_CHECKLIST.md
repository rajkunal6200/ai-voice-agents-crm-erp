# Local setup and go-live checklist

Optional provider credentials can stay blank until those services are needed.
Do not put secrets in `.env.example` or source files. Use the ignored
`backend/.env` file for local development and a secret store for deployment.

## Start the local application

Run these commands from the repository root:

```bash
cp .env.example backend/.env
docker compose up -d
```

Set `DASHBOARD_BOOTSTRAP_EMAIL` and a private
`DASHBOARD_BOOTSTRAP_PASSWORD` in `backend/.env`. To enable email signup, set
`DASHBOARD_OTP_SECRET` to a unique 64-character random value. Generate one with
`python -c "import secrets; print(secrets.token_hex(32))"`. Then configure
`NOTIFICATION_EMAIL_API_URL`, or configure Resend with `RESEND_API_KEY` and
`RESEND_FROM_EMAIL` from a verified sending domain. For local development or
paid Render services, Gmail SMTP can use `GMAIL_SMTP_USER` and a Google App
Password in `GMAIL_APP_PASSWORD`; Gmail also requires 2-Step Verification.
Render Free blocks outbound SMTP ports 25, 465, and 587. Save the file, then
start the backend:

```bash
cd backend
uv sync --locked
uv run python -m app.db
uv run python -m scripts.seed_erp
uv run python -m scripts.seed_knowledge
uv run uvicorn app.main:app --reload
```

In another terminal, run the frontend:

```bash
cd frontend
npm ci
npm run dev
```

Open `http://localhost:5175` and sign in with the bootstrap account. Postgres
runs on host port `5434`. The first knowledge-base seed downloads a local
embedding model. The sample ERP and knowledge data belongs to the `default`
company. It does not populate new signup workspaces; those start with no calls,
orders, appointments, or products. If you want synthetic call history in the
default company, run `uv run python -m scripts.seed_demo_call` from `backend/`.
This optional demo seeder adds a synthetic failed call as well as a successful
one; it does not contact HubSpot or place a phone call.

The signup form sends a short-lived email code. A verified signup creates a
separate company workspace and a manager account scoped to that workspace;
dashboard API requests for that account cannot read another company's data.
Signup stays unavailable until the OTP secret and an email delivery provider
are set.

To verify sign-up, open `http://localhost:5175/signup`, enter an email address
you can access, and request a code. Check the inbox and spam folder. The health
route only checks that the API is alive; it does not check email delivery. The
OTP request is rate-limited, so wait for the resend cooldown before retrying.

Live voice, HubSpot sync, external calendar events, WhatsApp delivery, and
email/SMS delivery remain disconnected until configured. The API health route
is a liveness check; it does not confirm database or provider readiness.

## Test the voice agent

Detailed text, microphone, inbound-call, and outbound-call instructions are in
[backend/README.md](../backend/README.md#run-and-test-the-voice-agent). Start
with text mode before placing a phone call. Real voice tests require LiveKit
credentials; phone tests also require a routed number or SIP carrier. Provider
usage and phone calls may be billed.

## Configure providers

Run Python commands from `backend/`. Configure only the providers required by
the deployment. Detailed instructions are in [Setup and
integrations](INTEGRATIONS.md).

| Capability | Configuration | Follow-up |
| --- | --- | --- |
| Voice, speech recognition, and speech synthesis | `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`; optionally choose `LLM_MODEL`, `STT_MODEL`, and `TTS_MODEL` | Run `uv run python -m agent.main dev` for development or `uv run python -m agent.main start` for deployment. |
| Inbound calls | LiveKit credentials, a supported number or carrier route | Replace the example number with your E.164 number: `uv run python -m scripts.setup_telephony --inbound +14155550123 --company-id default`, then start the agent worker. |
| Outbound calls | SIP provider credentials, approved caller ID and destinations | Replace the example caller ID: `uv run python -m scripts.setup_telephony --outbound +14155550123`. Configure the printed route in `SIP_OUTBOUND_TRUNKS_JSON`. |
| HubSpot | `HUBSPOT_ACCESS_TOKEN` or `HUBSPOT_COMPANY_TOKENS_JSON` | Use a service key/private app token. Run `uv run python -m scripts.seed_hubspot --dry-run` before writing to the portal. |
| Google Calendar | `GOOGLE_CALENDAR_CLIENT_ID`, `GOOGLE_CALENDAR_CLIENT_SECRET`, `GOOGLE_CALENDAR_REFRESH_TOKEN` | Grant `calendar.freebusy` and `calendar.events`, then configure staff calendars in Company setup. |
| Appointment links | `APPOINTMENT_LINK_SECRET` (at least 32 random characters) and an HTTPS `PUBLIC_API_BASE_URL` | Restart the API. Rotating the secret invalidates existing links. |
| WhatsApp | `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_ACCESS_TOKEN` and the Meta phone number ID | Configure the public webhook at `https://<api-host>/api/whatsapp/webhook` and test using an allowlisted recipient. |
| Email | Render Free: `RESEND_API_KEY` and `RESEND_FROM_EMAIL` (verified domain), or `NOTIFICATION_EMAIL_API_URL`; local/paid SMTP: `GMAIL_SMTP_USER` and `GMAIL_APP_PASSWORD` | A Gmail app password requires 2-Step Verification. HTTP 2xx means the API accepted the email; verify final delivery separately. |
| SMS | `NOTIFICATION_SMS_API_URL` | Connect the provider's delivery endpoint to this HTTP bridge. |
| Error reporting | `SENTRY_DSN` | Optional; keep blank for local work. |

After changing `backend/.env`, restart the API or worker. For production, set
`ENVIRONMENT=production`, configure `DASHBOARD_ALLOWED_ORIGINS` to the exact UI
origin, use HTTPS for `PUBLIC_API_BASE_URL`, and use a secured database and
unique credentials.

## Current project boundaries

- Payment status and invoice URLs are entered manually. The application does
  not collect or verify payments or create invoices.
- Missed-call campaigns are not automated. A failed transfer creates a callback
  escalation for an operator.
- Staff availability is maintained in the dashboard; it does not sync with an
  employee calendar or contact-center presence system.
- Image and scanned-PDF OCR is not configured. Unsupported media is escalated
  for review.
- Automated fraud/sentiment scoring, call-recording consent, multi-question
  surveys, and prewritten legal or medical policies are outside the current
  scope.

## Checks before release

Start Postgres from the repository root, then run backend and frontend checks:

```bash
cd backend
uv run pytest
uv run ruff check .
uv run mypy app agent
cd ../frontend
npm run lint
npm run build
```

Run one controlled smoke test for each provider that is enabled. For voice,
start with one inbound test call. For outbound, inspect the target list with
`uv run python -m scripts.run_campaign --dry-run` from `backend/` before using
`--limit 1`. Evals score model tool selection separately from deterministic
tests and require an inference provider.

## Previous local verification — 2026-12-05

This is a historical run, not a current release sign-off. Repeat the checks
above before releasing a new build.

- Applied the schema to the local `voice_crm` database; demo data was already
  present.
- Backend tests: **275 passed**.
- Ruff: passed.
- Mypy: passed, 31 source files checked.
- Frontend lint and production build: passed.
- No live provider smoke tests were run. LiveKit, Google Calendar, HubSpot,
  WhatsApp, SIP, email, and SMS still need intentional validation when enabled.
