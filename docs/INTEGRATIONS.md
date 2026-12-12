# Setup and integrations

This guide covers local seed data, provider configuration, company setup, and
the external services supported by the application. Start Docker Compose from
the repository root. Run all Python commands from `backend/`, where `uv` reads
the project and `.env` file. Keep credentials in `backend/.env` or your
deployment secret store.

## Demo data

`scripts/demo_data.py` is the single source for the demo dataset, and both
seeders read it. That is deliberate: caller identification looks a number up in
HubSpot while order lookup matches the same number in Postgres, so seeding them
from separate lists produces a caller the agent greets by name but whose order
it cannot find — which reads as an agent bug rather than a fixture mismatch.

The ERP seeder writes sample products and orders to the `default` company only.
The separate `seed_demo_call` command also writes to `default` and creates
synthetic successful and failed call history; one error entry is deliberately
simulated for demonstration. Neither seeder runs during signup. New workspaces
begin empty and do not inherit the default company's sample data.

`seed_hubspot` matches on phone before creating, so it is safe to re-run
against a real portal. `--dry-run` prints what it would write.

## Dashboard email sign-up

The public `/signup` page verifies an email address before creating a workspace.
Set `DASHBOARD_OTP_SECRET` in `backend/.env` to a unique random value; use 64
hexadecimal characters, generated with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

For Render Free, use the Resend HTTPS API with a sender on a domain verified
with Resend, or use the [Google Apps Script HTTPS bridge](GOOGLE_APPS_SCRIPT_EMAIL_BRIDGE.md)
if you do not own a domain. Configure `NOTIFICATION_EMAIL_API_URL` and
`NOTIFICATION_EMAIL_API_TOKEN` for the Apps Script bridge. Render Free blocks
outbound SMTP ports 25, 465, and 587. Generic HTTPS email bridges can also use
`NOTIFICATION_EMAIL_API_URL`; when the token is set they must validate
`bridge_token` and return JSON `{ "accepted": true }`. The bridge takes
priority over Resend; Resend takes priority over Gmail SMTP. Gmail SMTP uses
`GMAIL_SMTP_USER` and `GMAIL_APP_PASSWORD` (a Google App Password, not the
account password) and is suitable for local development or paid Render
services. Enable 2-Step Verification; its default host and port are
`smtp.gmail.com:587`. Restart the API after changing environment settings.

The verification code expires after ten minutes. Requests are rate-limited,
and responses are generic so the endpoint does not reveal whether an email is
already registered. The `/api/health` endpoint checks only API liveness; use the
signup page with an inbox you can access to verify delivery.

## HubSpot

**Getting the HubSpot token:** it is under **Development**, not Settings >
Integrations — either `Development > Keys > Service Keys` (simplest, meant for
API-only access) or `Development > Legacy Apps` (the older private app flow,
still supported). An OAuth access token will not work: those look like `CiRl…`,
last about 30 minutes, and fail with a misleading "expired 20677 days ago".

The default company's token goes in `HUBSPOT_ACCESS_TOKEN`. For other companies,
set `HUBSPOT_COMPANY_TOKENS_JSON` to a JSON object keyed by company ID, for
example `{"clinic-one":"pat-…","retail-co":"pat-…"}`. Use a separate
HubSpot portal token for each company to keep contacts and deals isolated. The
dashboard reports whether a token is configured but never accepts or shows the
secret. HubSpot is optional: with no token, CRM calls are skipped and local call
history and ERP data remain available. A 503 can come only from a configured
CRM request that fails. Restart the API and agent after changing deployment
secrets.

## Local audio testing

On Linux, console mode requires PortAudio. Install the system library before
starting the agent:

```bash
sudo apt install -y libportaudio2      # Debian/Ubuntu
```

Let it pick the default audio device. Naming a USB microphone directly
(`--input-device "RODE"`) selects the raw ALSA device, which does not resample
— and many USB mics are 48 kHz only while the agent opens the stream at 24 kHz,
so PortAudio fails with `Invalid sample rate [PaErrorCode -9997]`. The default
device goes through PipeWire or PulseAudio, which converts transparently.

## Voice and phone setup

Use a number supported by your LiveKit project or connect a carrier through a SIP trunk. The carrier must route calls to the LiveKit project before the agent can answer them. Inbound trunks and dispatch rules can now be configured from **Company setup → Phone numbers** after the API has LiveKit credentials. The CLI remains available for administrators:

```bash
uv run python -m scripts.setup_telephony --show
uv run python -m scripts.setup_telephony --inbound +919876543210
uv run python -m agent.main start
```

Inbound numbers use E.164 format (`+91...`, `+1...`, etc.); run setup once per
number. To place outbound calls through different providers by destination
country, create one outbound SIP trunk per route and set
`SIP_OUTBOUND_TRUNKS_JSON`, for example:

```dotenv
SIP_OUTBOUND_TRUNKS_JSON={"IN":"ST_india","US":"ST_us"}
```

The keys are destination countries. `SIP_OUTBOUND_TRUNK_ID` can remain set as
a fallback for any country without an explicit route. `setup_telephony` prints
the JSON entry after creating a trunk; merge entries when adding more
countries. Your SIP provider must separately enable the destination and
caller ID.

The dispatch rule's `agent_name` must match the name the worker registers
under. `setup_telephony` imports `AGENT_NAME` from the worker to keep the
dispatch rule and worker configuration aligned.

## Company setup and channels

The API and dashboard support separate company profiles. Each verified signup
creates an empty company and a manager account scoped to it. The bootstrap
owner can add more companies with **Add company**. Set each company's ID,
greeting, instructions, timezone, supported language codes, staff calendars,
appointment address or meeting link, WhatsApp sender ID, and escalation
contacts. Add verified company facts in that company's Knowledge base tab.
Each company's documents, conversations, calls, appointments, and phone routes
are scoped to its company ID. Add an inbound number in E.164 format from the
company's **Phone numbers** panel; the dashboard creates the LiveKit SIP trunk
and dispatch rule and prevents a number already claimed by another workspace
from being assigned again. This does not buy a phone number or configure the
carrier's side: buy or port the number with Twilio or another carrier, then
route that number's SIP traffic to the LiveKit project.

Administrators can still set up a route from the command line:

```bash
uv run python -m scripts.setup_telephony --inbound +14155550123 --company-id clinic-one
```

The dispatch rule stores the company ID when it is created. The dashboard
refuses to adopt a LiveKit rule assigned to a different or unknown workspace.

Use **Inventory & orders** in the dashboard to add each company's products,
prices, and stock. A sale reserves stock and records its order in one database
transaction. Catalogue and order queries are filtered by company ID; the demo
seeder only populates the `default` company's sample data.

WhatsApp is separate from the phone carrier. For a first test, use the Meta
Cloud API test number; when ready, connect the business's WhatsApp Business
number and enter its Meta phone number ID in Company setup. Each company can
have its own sender ID, while the server uses the configured Meta access token.
Configure a Meta webhook with callback URL
`https://<your-api-host>/api/whatsapp/webhook`, the verify token, and the app
secret. Subscribe to message events, then set `WHATSAPP_VERIFY_TOKEN`,
`WHATSAPP_APP_SECRET`, and `WHATSAPP_ACCESS_TOKEN`. Enter each company's Meta
phone number ID in Company setup. The default company may use
`WHATSAPP_PHONE_NUMBER_ID`. Webhook signatures are validated before processing.
Text messages can receive company-scoped knowledge answers, offer and book
appointments, and create escalations. Phone and WhatsApp messages for the same
company/customer share one dashboard conversation. The owner can take over a
WhatsApp thread, reply, and resume AI handling.

For development without buying a phone number or sending a real WhatsApp
message, run the local channel tests: `uv run pytest tests/test_channels.py -q`.
These mock Meta's Graph API and verify the request format, sender selection,
and unconfigured behavior without network delivery. A live Meta test-number
exchange is a separate check and needs a Meta developer app, test-number ID,
access token, webhook reachable by Meta, and an allowlisted recipient. Keep
those credentials in `.env`; do not put them in source control or chat.

Email and SMS can use provider-neutral HTTP bridges configured with
`NOTIFICATION_EMAIL_API_URL` and `NOTIFICATION_SMS_API_URL`. The API posts JSON
containing `company_id`, `to`, `subject`, and `body`. If
`NOTIFICATION_EMAIL_API_TOKEN` is configured, it also posts `bridge_token` and
requires the email endpoint to return JSON `{ "accepted": true }`; otherwise
any HTTP 2xx response is treated as accepted. Queued notifications are retried from the queue when a
provider is configured. Failed sends remain visible in the dashboard, where
an operator can retry them.
Signup OTP can also use Resend directly through its HTTPS API with
`RESEND_API_KEY` and `RESEND_FROM_EMAIL`. For other notification email, when no
HTTP bridge is configured, email can use Gmail SMTP with `GMAIL_SMTP_USER` and
`GMAIL_APP_PASSWORD`. Render Free blocks outbound SMTP ports 25, 465, and 587;
use an HTTPS API or bridge on that plan. Keep credentials in the server
environment, not the dashboard or source control.

WhatsApp messages can receive company-scoped knowledge answers, appointment
slot options, booking confirmations, and follow-up handoffs. Set the company's
escalation email to receive appointment bookings and appointment, order fulfilment, order payment, and escalation
status-change alerts; these emails use the configured email bridge or Gmail
SMTP. Order fulfilment statuses can be updated from Inventory & orders.
Repeating the current status does not send a duplicate alert.

The dashboard's Overview presents eight business metrics: calls in the last
24 hours and 30 days, bookings, upcoming appointments, orders, sales, open
follow-ups, and satisfaction with the live-call count. It also shows recent
calls, transcripts and actions, and customer feedback. Developer latency and
raw error logs are not part of the Overview. Owners and managers can mark past
confirmed bookings as no-shows; customer follow-up uses the configured
notification channels.
The Audit log records dashboard write actions that reach an API route and the
route result, without storing request bodies, credentials, or message content.
Completed call summaries are also emailed to the company's escalation email
when configured; delivery uses the same email bridge or Gmail SMTP and queue
described above.
When the policy search cannot find an answer, the question is added to the
company's Knowledge base tab for review. The caller is told that the answer
could not be verified and is offered support follow-up. Routine callers may
volunteer a 1-to-5 rating at the end of a call; ratings appear on the Overview.

Use **Staff availability** to keep a company handoff roster. Owners and managers
add authorized staff and their E.164 phone numbers; support staff can mark
people available, busy, or offline. A warm transfer targets an available
person first and falls back to the company's escalation number when nobody is
available. The roster is manually maintained, so staff should update their
status as shifts change.

Company setup includes generic workflow starters for clinic, real estate,
education, e-commerce, car service, travel, legal, and IT support. They add
guardrails to the agent instructions; they do not supply company policies,
medical/legal advice, prices, or other verified facts.

Order rows show fulfilment and payment status separately. Owners and managers
can record `unpaid`, `pending`, `paid`, or `refunded`, and attach an externally
hosted invoice URL. This is manual tracking: it does not create invoices,
collect payments, or verify provider transactions.

## Dashboard accounts and security

The dashboard creates the first owner account on API startup from
`DASHBOARD_BOOTSTRAP_EMAIL` and `DASHBOARD_BOOTSTRAP_PASSWORD`. Set both in
`backend/.env` (the password must have at least 12 characters) before starting
the API.
The owner can add company-scoped managers, support staff, and auditors. Managers
can configure their company and manage its team; support staff can take over
WhatsApp threads and update escalations; auditors have read-only access. Set
`DASHBOARD_ALLOWED_ORIGINS` to the dashboard's exact origin when deploying,
and set `ENVIRONMENT=production` so the session cookie is marked Secure.
Sessions use an HttpOnly cookie and expire after `DASHBOARD_SESSION_HOURS`.
Users can change their password from the account controls; doing so signs out
the account's other sessions.

## Calendar and booking setup

For Google Calendar, create OAuth credentials with [offline access enabled](https://developers.google.com/identity/protocols/oauth2/web-server#offline)
and grant `calendar.freebusy` and `calendar.events` access. Put the client ID, client
secret, and refresh token in `GOOGLE_CALENDAR_CLIENT_ID`,
`GOOGLE_CALENDAR_CLIENT_SECRET`, and `GOOGLE_CALENDAR_REFRESH_TOKEN`. In
Company setup, add one line per person or team using
`Name | Calendar ID | days=Mon,Tue,Wed,Thu,Fri | hours=09:00-17:00`.
Calendar IDs must be unique within that company, and the same OAuth grant must
have access to every configured calendar. Staff hours use the company's
timezone. The service
checks [Google FreeBusy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query)
when offering slots, [creates events](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert)
for confirmed appointments, [updates](https://developers.google.com/workspace/calendar/api/v3/reference/events/patch)
or deletes events on reschedule/cancellation, and then sends customer
notifications through configured channels.

To include customer cancellation and rescheduling links in confirmations and
reminders, set `APPOINTMENT_LINK_SECRET` to at least 32 random characters and
`PUBLIC_API_BASE_URL` to the externally reachable HTTPS base URL of the API.
These links grant access only to the matching appointment and stop working
after it is cancelled or passes. Rotating the secret invalidates existing links.

Each staff calendar has its own working days and hours in the company's
timezone. The agent offers slots only inside that person's schedule, checks
their Google Calendar, assigns an available person to each offered time, and
spreads offers across the available team. Without staff calendars, the default
schedule is weekdays from 09:00 to 16:30.
The Postgres exclusion constraint prevents overlapping bookings on the same
company calendar, including concurrent bookings, while allowing two staff
members to take appointments at the same time. Google Calendar FreeBusy is an
external availability check; an event created by another system can still race
with a booking. Customers can cancel or reschedule using the capability link in
their confirmation or reminder; managers and owners can also manage bookings
from the dashboard.
Rescheduling updates the calendar assignment and restarts the 24-hour and
1-hour reminder schedule. Configure an email/SMS bridge or WhatsApp sender to
deliver confirmations and reminders.

The phone agent uses LiveKit's streaming voice pipeline and adaptive
barge-in handling. When the caller interrupts, the agent yields, listens, and
then responds with the new point and any unfinished request in context. Zero
latency is not technically achievable. A company with multiple configured
languages selects multilingual speech recognition, which can add latency and
does not guarantee recognition of every language or mixed-language utterance.
WhatsApp voice notes are downloaded and transcribed asynchronously. Text-based
PDFs, DOCX, XLSX, PPTX, CSV, JSON, HTML, Markdown, and text files are extracted
and summarized or answered against the customer's request; uploaded content is
kept with its conversation and is not added to the company knowledge base.
Scanned PDFs and image attachments are sent to support because OCR is not
configured. Media processing accepts files up to 25 MB and retries transient
failures before creating an escalation. Meta's webhook media IDs are available
for seven days and its download URLs for five minutes, so the worker requests a
fresh URL when it processes a queued attachment ([Meta media API](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-phone-numbers/media)). Phone handoff attempts a LiveKit warm transfer when an authorized number and outbound SIP trunk are configured. If that cannot connect, it records a callback escalation and sends the configured alerts.

The dashboard requires a signed-in account. Company-scoped roles are enforced
by the API as well as the UI. Configure the allowed origin before hosting the
dashboard on a new domain. Keep the bootstrap credentials private and use a
unique long password.

### Current product boundaries

- Payment state and invoice URL are operator-entered; payment collection,
  provider verification, and invoice generation are not connected.
- A failed warm transfer creates a callback escalation, but a provider webhook
  for automatic callbacks on every unanswered or missed call is not configured.
- Handoff availability is a manually maintained roster; it does not sync with
  an employee calendar or contact-center presence system.
- Images and scanned PDFs need OCR, and OCR is not configured.
- Automated sentiment or spam/fraud scoring, multi-question satisfaction
  surveys, call recording consent workflows, and industry-specific legal or
  medical policy content are not included. The optional call rating and generic
  workflow starters are described above.
- Language support depends on the selected speech and language models; the
  multilingual mode does not guarantee every language, accent, or code-switch.
