# Architecture

## Runtime components

```mermaid
flowchart LR
    phone[Phone] --> livekit[LiveKit]
    livekit --> agent["Agent runtime<br/>backend/agent/"]
    agent --> tools["Agent tools<br/>backend/agent/tooling.py"]
    tools --> services["Business services<br/>backend/app/services/"]
    whatsapp[WhatsApp] --> api["FastAPI API<br/>backend/app/main.py"]
    api --> services
    services --> db[(PostgreSQL + pgvector)]
    browser["React dashboard<br/>frontend/"] --> api
```

The application runs as three parts: the LiveKit agent worker, the FastAPI API,
and the React frontend. The API and agent share the service layer and
PostgreSQL database. External providers are configured independently through
application settings.

## Repository responsibilities

| Path | Responsibility |
| --- | --- |
| `backend/agent/` | LiveKit sessions, agent instructions, routing, and tool definitions. |
| `backend/app/main.py` | HTTP routes, authentication, webhook handling, and API lifecycle. |
| `backend/app/services/` | Company-scoped business operations and external provider adapters. |
| `backend/app/db.py` | SQLAlchemy async engine, schema setup, and database helpers. |
| `backend/app/observability/` | Structured logging and optional error reporting. |
| `frontend/` | Browser UI and typed API client. |
| `backend/scripts/` | Seed data and operational commands. |
| `backend/tests/` | Deterministic behavior and database-backed invariants. |
| `backend/evals/` | Model behavior scenarios that are scored rather than asserted. |

## Service boundary and errors

Services do not depend on LiveKit. They raise domain errors from `backend/app/errors.py`; `backend/agent/tooling.py` translates those errors into caller-safe tool responses and records tool timing. This keeps business logic testable without a LiveKit room.

| Error type | Agent behavior |
| --- | --- |
| `UserFacingError` | Gives the caller the specific expected reason. |
| `IntegrationError` | Gives a generic recovery message and logs the provider failure. |
| Unexpected exception | Returns a generic apology and records the error. |

## Data and company isolation

PostgreSQL stores company profiles, inventory, orders, appointments, conversations, calls, notifications, and audit events. Business queries use company identifiers to scope data. Database constraints protect concurrent operations such as stock reservations and appointment bookings; related multi-statement updates use transactions.

Email sign-up verifies a short-lived code before creating a company and its
first manager account in one transaction. The new company starts without sample
calls or business records. Demo seeders use the separate `default` company;
company-scoped API queries keep those records out of signup workspaces. The
bootstrap owner account is a global administrator, separate from customer
workspaces.

HubSpot is an optional adapter. When a company has no HubSpot token, the worker
skips CRM requests and continues with local call and ERP data. When a token is
configured, provider errors are handled as integration failures and do not
invalidate locally stored call history.

Schema creation and additive updates currently live in `backend/app/db.py`. The approach supports the current schema but does not provide a versioned migration history. For destructive schema changes, backfills, renames, or rollback requirements, adopt a migration tool before making the change.

## Agent modes and observability

`AGENT_MODE` selects the unified agent or the specialist router. The unified mode is the default; both modes share tool definitions and have automated tests. Evals measure model tool selection and are not a substitute for deterministic tests.

Structured logs can include a call identifier across agent and tool events. `SENTRY_DSN` enables optional error reporting. User-facing business errors are handled separately from provider and unexpected failures.

## External system limits

Google Calendar availability is checked before creating an event, but a third-party calendar can change between those requests. HubSpot contains CRM records; inventory and order state are maintained by this application's PostgreSQL database. Phone routing, WhatsApp delivery, and email/SMS delivery require their provider configuration and a live smoke test.
