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

A `Dockerfile` and `.dockerignore` are provided for container builds. See the
repository root for compose usage.
