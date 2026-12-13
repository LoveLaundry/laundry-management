# laundry-management

FastAPI service for the Love Laundry business-management and historical-records
side of the platform: tenant/organisation registry, business records,
reports and admin tooling. Talks to MongoDB (main / secondary / local roles)
or SQL (PostgreSQL / SQLite) via `DB_TYPE`.

## What it provides

- Organisation (laundry) registry and tenant-scoped queries.
- Business records (invoices, deliveries, adjustments, ...).
- Historical reports and dashboards.
- Admin database and sync-queue inspection endpoints.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# tests
pip install -r requirements-dev.txt
pytest
```

## Environment

Copy `.env.example` to `.env` and fill in the database URL and JWT secret.
See `.env.example` for all supported variables.

## Docker

A `Dockerfile` and `.dockerignore` are provided for container builds. The
container joins the shared `lovelaundry` Docker network as `mgmt-backend`,
the hostname the front-end nginx configs proxy to.

```bash
cp .env.example .env   # set real values (DATABASE_URL, JWT_SECRET, ...)
docker compose up -d --build
```

The service binds `127.0.0.1:${PORT:-8005}` → `8000`; front it with a host
reverse proxy for TLS. GitHub Actions deploys on push to `main`:

- **Vercel** — when `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID`
  secrets are configured.
- **Any VPS** (Hostinger, AWS EC2, ...) — when `VPS_HOST`, `VPS_USER` and
  `VPS_SSH_KEY` secrets are set (`VPS_PORT` optional, default 22). The
  workflow rsyncs the repository to `VPS_DEPLOY_PATH` (variable, default
  `/opt/<repo>`) and runs `docker compose up -d --build --wait`. The server
  needs Docker Engine + the Compose plugin, and a `.env` file in the deploy
  directory — deploys never overwrite it.

---
BEYOND Software Creation by T.D Rasindu Dulshan Siriwardhana
