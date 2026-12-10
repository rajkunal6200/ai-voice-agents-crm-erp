# Frontend

The frontend is the React and TypeScript dashboard. In development, Vite proxies
`/api` requests to the FastAPI service at `http://127.0.0.1:8000`. Provider
credentials belong in the backend environment, not in browser code.

## Requirements

- Node.js 22 or newer
- npm
- The backend API running at `http://localhost:8000`

## Install and start

From `frontend/`:

```bash
npm ci
npm run dev
```

Open `http://localhost:5175`. Sign in with the bootstrap owner account or open
`http://localhost:5175/signup` to create a private workspace. Sign-up emails
require an OTP secret and a working email delivery option on the API. See
[Dashboard sign-up](../backend/README.md#dashboard-sign-up) for the complete
setup.

The Vite proxy target is `http://127.0.0.1:8000`. To connect directly to an API
on another port, set `VITE_API_BASE_URL` before starting Vite, for example:

```bash
VITE_API_BASE_URL=http://127.0.0.1:8001 npm run dev
```

The API must allow the dashboard origin in `DASHBOARD_ALLOWED_ORIGINS`. The
default local origins include `http://localhost:5175` and
`http://127.0.0.1:5175`.

The Overview shows eight business metrics, recent calls, a call transcript with
actions, and recent customer feedback. It does not show raw developer error
logs. **Test Your Agent** uses a browser microphone and an isolated test copy
of workspace data; each workspace has a shared five-minute test-call allowance.

## Validate a production build

```bash
npm run lint
npm run build
npm run preview
```

`npm run build` runs TypeScript checks and creates the static production bundle
in `frontend/dist/`. For production, set `VITE_API_BASE_URL` to the public API
URL at build time. Do not commit `node_modules/` or `dist/`; Git ignores both.
