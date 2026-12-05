# Deployment

The repository includes a Render Blueprint for a temporary public demo. It creates a static dashboard, a FastAPI service, and a PostgreSQL database on free plans. The dashboard and API use separate public URLs. The Blueprint generates its bootstrap password in Render; it does not copy values from the local `.env` file.

## Deploy the demo

1. Sign in to Render and choose **New > Blueprint**.
2. Select `rajkunal6200/ai-voice-agents-crm-erp` on the `main` branch.
3. Review the Blueprint resources. The API and database plans must remain **Free**.
4. Create the Blueprint and wait for the API and dashboard builds to finish. Render generates the bootstrap password; no local `.env` credentials are copied to Render.
5. In the API service's Environment page, reveal `DASHBOARD_BOOTSTRAP_PASSWORD`. Sign in at `https://ai-voice-agents-crm-erp-dashboard.onrender.com` with `owner@example.com` and that generated password.

The Blueprint initializes the schema and adds the sample ERP catalogue when the API starts. It does not configure LiveKit, telephony, HubSpot, calendar, WhatsApp, email, or SMS credentials.

## Free-plan limits

Render's free web services can sleep after inactivity. The free PostgreSQL database expires 30 days after creation and has no backups. Render also bills outbound bandwidth or build-pipeline usage above the included amounts if a payment method is attached; without one, it suspends the affected services instead. Keep the deployment on free plans, do not add a payment method, and do not store important data in this demo database.

The voice agent is not part of this deployment. LiveKit Inference and telephony can incur provider charges.
