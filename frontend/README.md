# Frontend

The frontend is the React and TypeScript dashboard. It talks to the FastAPI backend through the Vite development proxy; provider credentials belong in the backend environment, not in browser code.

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

Open `http://localhost:5175`. The development server proxies `/api` requests to the backend. Start the API and create the dashboard owner account first; setup steps are in [backend/README.md](../backend/README.md).

## Validate a production build

```bash
npm run lint
npm run build
npm run preview
```

`npm run build` runs TypeScript checks and creates the static production bundle in `frontend/dist/`. Do not commit `node_modules/` or `dist/`; Git ignores both.
