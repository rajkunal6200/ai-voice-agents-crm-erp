# Deployment

The repository includes a Render Blueprint for a temporary public demo. It creates a static dashboard, a FastAPI service, and a PostgreSQL database on free plans. The dashboard and API use separate public URLs. The Blueprint generates its bootstrap password in Render; it does not copy values from the local `.env` file.

## Deploy the demo

1. Sign in to Render and choose **New > Blueprint**.
2. Select `rajkunal6200/ai-voice-agents-crm-erp` on the `main` branch.
3. Review the Blueprint resources. The API, agent worker, and database plans must remain **Free**.
4. Create the Blueprint and wait for the API and dashboard builds to finish. Render generates the bootstrap password; no local `.env` credentials are copied to Render.
5. In the API service's Environment page, reveal `DASHBOARD_BOOTSTRAP_PASSWORD`. Sign in at `https://ai-voice-agents-crm-erp-dashboard.onrender.com` with `owner@example.com` and that generated password.

The Blueprint initializes the schema and adds sample ERP records to the
`default` company when the API starts. It does not add demo calls or configure
LiveKit, telephony, HubSpot, calendar, WhatsApp, email, or SMS credentials.
New signups receive a new, private workspace with no demo activity. The
bootstrap owner remains the cross-company administrator.

The Blueprint generates `DASHBOARD_OTP_SECRET` automatically, but sign-up
email delivery must also be configured on the API service. Render Free blocks
outbound SMTP on ports 25, 465, and 587, so Gmail SMTP does not work on this
Blueprint. To keep the service on Free, create a Resend API key, verify a
sender domain, and set `RESEND_API_KEY` plus `RESEND_FROM_EMAIL` in the API
service's Environment page. The Blueprint lists these as dashboard-managed
values; add them manually to an existing service. Without a custom domain,
use the [Google Apps Script HTTPS bridge](GOOGLE_APPS_SCRIPT_EMAIL_BRIDGE.md)
and configure `NOTIFICATION_EMAIL_API_URL` plus `NOTIFICATION_EMAIL_API_TOKEN`.
Other HTTPS bridges can use the same settings; with a token configured, the
bridge must validate `bridge_token` and return JSON `{ "accepted": true }`.
On local development or
paid Render services, Gmail SMTP can use `GMAIL_SMTP_USER`,
`GMAIL_APP_PASSWORD`, and the default `GMAIL_SMTP_HOST=smtp.gmail.com`,
`GMAIL_SMTP_PORT=587`. After saving the
settings, redeploy or restart the API, then verify `/signup` using an inbox you
can access. Health checks do not test email delivery.

## Free-plan limits

Render's free web services can sleep after inactivity. The free PostgreSQL database expires 30 days after creation and has no backups. Render also bills outbound bandwidth or build-pipeline usage above the included amounts if a payment method is attached; without one, it suspends the affected services instead. Keep the deployment on free plans, do not add a payment method, and do not store important data in this demo database.

The Blueprint includes a separate Free web service for the voice agent. It can sleep while idle; the API wakes it when someone starts a browser test call, so the first connection may take longer. The API and worker share the LiveKit credentials configured on the API service. LiveKit inference can incur provider charges. Phone routes also need a configured SIP carrier.
