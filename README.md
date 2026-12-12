# AI Voice Agents for CRM & ERP

A multi-company customer service application with a LiveKit voice agent, a FastAPI backend, and a React dashboard. PostgreSQL stores company settings, inventory, orders, appointments, knowledge documents, conversations, and call history. Optional adapters connect HubSpot, Google Calendar, WhatsApp, email, and SMS services.

People can create an account at `/signup` after email verification. Each signup
gets a new, private workspace with no sample calls or business records; the
bootstrap owner account remains the administrator for all workspaces.

## Project structure

```text
backend/    Python API, voice agent, services, tests, scripts, and evaluations
frontend/   React and TypeScript dashboard
docs/       Setup, integration, architecture, and release guides
.github/    GitHub Actions checks
docker-compose.yml
.env.example
README.md
```

Detailed instructions are in [Backend](backend/README.md), [Frontend](frontend/README.md), and [Development](DEVELOPMENT.md). The [docs index](docs/README.md) links to provider setup and release information.

## Live demo

- Dashboard: [ai-voice-agents-crm-erp-dashboard.onrender.com](https://ai-voice-agents-crm-erp-dashboard.onrender.com)
- API health: [ai-voice-agents-crm-erp-api.onrender.com/api/health](https://ai-voice-agents-crm-erp-api.onrender.com/api/health)

The demo uses Render's free plans. See [Deployment](docs/DEPLOYMENT.md) for sign-in setup and service limits. The free database expires after 30 days; do not store important data there.

## Requirements

- Python 3.11 or newer and `uv`
- Docker Compose
- Node.js 22 or newer and npm

## Local quickstart

From the repository root:

```bash
cp .env.example backend/.env
docker compose up -d
```

Edit `backend/.env` and set a private `DASHBOARD_BOOTSTRAP_PASSWORD`. Then
start the backend:

```bash
cd backend
uv sync --locked
uv run python -m app.db
uv run python -m scripts.seed_erp
uv run python -m scripts.seed_knowledge
uv run uvicorn app.main:app --reload
```

In a second terminal, start the dashboard:

```bash
cd frontend
npm ci
npm run dev
```

Open `http://localhost:5175` and sign in with the bootstrap email and password
from `backend/.env`, or open `http://localhost:5175/signup` to create a private
workspace. The local API runs at `http://localhost:8000` and the dashboard at
`http://localhost:5175`. The database seed commands above add sample products
and knowledge to the `default` workspace only; they do not fill new signup
workspaces. The local dashboard works without external provider credentials.
Live voice and external integrations need their own configuration; see
[provider setup](docs/INTEGRATIONS.md).

### Enable email sign-up

In `backend/.env`, set `DASHBOARD_OTP_SECRET` to a unique 64-character random
value. Generate one with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

For local development, Gmail delivery uses `GMAIL_SMTP_USER` and
`GMAIL_APP_PASSWORD` (a Google App Password; 2-Step Verification must be
enabled). Render Free blocks outbound SMTP, so configure Resend there with
`RESEND_API_KEY` and `RESEND_FROM_EMAIL` from a verified sender domain, or use
the [Google Apps Script HTTPS bridge](docs/GOOGLE_APPS_SCRIPT_EMAIL_BRIDGE.md)
with `NOTIFICATION_EMAIL_API_URL` and `NOTIFICATION_EMAIL_API_TOKEN` on Render
Free. The email bridge takes priority over Resend, which takes priority over
Gmail SMTP. Restart the API after changing `backend/.env`, then open `/signup`
and request a code. Codes expire after ten minutes. See
[Backend setup](backend/README.md#dashboard-sign-up) for details.

If you want sample call history in the `default` workspace, run
`uv run python -m scripts.seed_demo_call` from `backend/`. It creates synthetic
demo calls and is not part of normal setup or signup.

## Voice agent testing

The backend guide explains how to test the agent in text mode, with a local microphone, and through an inbound or outbound phone route. Real voice and phone tests require LiveKit and carrier configuration; provider usage may be billed. Start with the safe text test before placing calls: [Run and test the voice agent](backend/README.md#run-and-test-the-voice-agent).

## Checks

Start Postgres from the repository root, then run backend checks from `backend/`
and frontend checks from `frontend/`:

```bash
cd backend
uv run pytest
uv run ruff check .
uv run mypy app agent
cd ../frontend
npm run lint
npm run build
```

The GitHub Actions workflow runs these checks on pushes and pull requests. See [DEVELOPMENT.md](DEVELOPMENT.md) for the development environment and testing boundaries.
