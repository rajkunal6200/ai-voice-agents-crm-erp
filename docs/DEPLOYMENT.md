# Deployment

The repository includes a Render Blueprint for a temporary public demo. It creates a static dashboard, a FastAPI service, and a PostgreSQL database on free plans. The dashboard and API use separate public URLs; database and bootstrap credentials are entered in Render and are not stored in this repository.

## Deploy the demo

1. Sign in to Render and choose **New > Blueprint**.
2. Select `rajkunal6200/ai-voice-agents-crm-erp` on the `main` branch.
3. Review the Blueprint resources. The API and database plans must remain **Free**.
4. Enter a dashboard bootstrap email and a long, unique password when Render prompts for them.
5. Create the Blueprint and wait for the API and dashboard builds to finish.
6. Open `https://ai-voice-agents-crm-erp-dashboard.onrender.com` and sign in with the bootstrap credentials.

The Blueprint initializes the schema and adds the sample ERP catalogue when the API starts. It does not configure LiveKit, telephony, HubSpot, calendar, WhatsApp, email, or SMS credentials.

## Free-plan limits

Render's free web services can sleep after inactivity. The free PostgreSQL database expires 30 days after creation and has no backups. Render also bills outbound bandwidth or build-pipeline usage above the included amounts if a payment method is attached; without one, it suspends the affected services instead. Keep the deployment on free plans, do not add a payment method, and do not store important data in this demo database.

The voice agent is not part of this deployment. LiveKit Inference and telephony can incur provider charges.
