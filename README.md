# OnTrack v2

OnTrack v2 (v2.4 architecture) is an off-road route planning, trail network, and track-sharing platform built as a **FastAPI + PostgreSQL (PostGIS & pgRouting) + Procrastinate 3** modular monolith with an **Angular 19** standalone SPA served behind unprivileged **Nginx**.

## Architecture Overview

- **Backend (`backend/app/`):** FastAPI modular monolith exposing 23 versioned HTTP operations across 12 routers (`health`, `auth`, `users`, `eligibility`, `tracks`, `routing`, `search`, `ingestion`, `network`, `ratings`, `configuration`, `admin`), backed by SQLAlchemy 2 (`psycopg` v3), Alembic migrations, Argon2id session cookies (`HttpOnly`, `SameSite=Lax`), CSRF protection, and dual-layer rate limiting.
- **Database (`postgres`):** PostgreSQL 16 with **PostGIS** and **pgRouting** (`pgrouting/pgrouting:16-3.5-3.7`) storing the trail graph (`nodes`, `edges`, `graph_metadata`), tracks/uploads, ratings, batch imports, entitlements, and Procrastinate job tables.
- **Background Worker (`backend/app/workers/`):** PostgreSQL-backed **Procrastinate 3** worker supporting prioritized queues (`user_uploads` > `batch_files` > `emails` > `maintenance`), lease heartbeats, `active_attempt_id` stale-worker fencing, stalled-job reconciliation, and a dedicated maintenance CLI (`python -m app.workers.maintenance`).
  > **Pre-cutover status:** `docker-compose.yml` launches `python -m app.workers.app`, and `app.workers.app.main()` wires `resolve_default_worker_handlers()` (`build_ingestion_worker_handlers()`). Production cutover (`T-029`) now awaits only external human-gate inputs (real dataset benchmark/policy sign-off in `T-028`, counsel-approved bilingual legal copy in `frontend/src/app/features/legal/legal-content.ts`, production VPS/TLS/secrets, legacy data migration, and real-device/live smoke checks). See [docs/RUNBOOK.md](docs/RUNBOOK.md#2-deployment--pre-production-gates-t-028--t-029).
- **Frontend (`frontend/`):** Angular 19 standalone SPA with **Leaflet** canvas map rendering (`IsraelHiking` tiles), scoped JSON i18n (`I18nService` with **Hebrew `he` RTL default** and **English `en` LTR** toggle), and a generated TypeScript API client (`frontend/src/app/api-client/`).
- **Edge Proxy (`nginx/`):** Unprivileged Nginx (`nginxinc/nginx-unprivileged:1.27-alpine`) serving the static SPA, proxying `/api/*` to FastAPI, enforcing strict CSP and security headers, and applying per-IP rate-limiting zones.

## Project Documentation

- [Operational Runbook (Env Vars, Worker/Batch Recovery, Migration, Backup/Restore)](docs/RUNBOOK.md)
- [QA Verification Report](docs/QA_REPORT.md)
- [Product Requirements (PRD)](docs/PRD.md)
- [Functional & API Specification](docs/SPEC.md)
- [System Architecture](docs/ARCHITECTURE.md)
- [Execution Plan & Task Tracker](docs/TASKS.md)

## Repository Structure

```text
.
├── backend/
│   ├── alembic/                 # Alembic migration config & revisions (0001_poc_foundation, 0002_production_schema)
│   ├── app/
│   │   ├── admin/               # Admin directory & cached GeoJSON network snapshot endpoints
│   │   ├── auth/                # Cookie sessions, Argon2id hashing, CSRF middleware
│   │   ├── configuration/       # Runtime app_config (5 admin-managed parameters)
│   │   ├── contracts/           # Frozen schemas, error codes, OpenAPI/Angular codegen CLI
│   │   ├── core/                # Settings, DB engine/session, ORM models, errors, rate limiting
│   │   ├── domain/geo/          # GPX/KML parser, geodesic simplification, snapping & benchmark CLI
│   │   ├── eligibility/         # Free route quota, contribution credits, reservation/replay ledger
│   │   ├── health/              # GET /api/health
│   │   ├── ingestion/           # Upload & admin batch ingestion pipeline + track sources
│   │   ├── integrations/        # Storage (local/S3), SMTP mail, routing (ORS/GH), geocoding providers
│   │   ├── migration/           # Legacy user inspection, migration & verification CLI (T-019)
│   │   ├── network/             # Public bbox trail network GeoJSON endpoint
│   │   ├── ops/                 # Production/staging AC-95 smoke-test CLI (`python -m app.ops.smoke_test`)
│   │   ├── ratings/             # Unweighted per-edge difficulty/quality ratings
│   │   ├── routing/             # pgRouting pgr_dijkstra + external fallback hybrid router
│   │   ├── search/              # Authenticated map geocoding search endpoint
│   │   ├── tracks/              # Upload draft validation, confirmation, deletion & My Tracks
│   │   ├── users/               # User preferences (language sync)
│   │   ├── workers/             # Procrastinate worker app, lease/fencing, reconciler, cleanup & maintenance CLI
│   │   └── main.py              # FastAPI app factory & middleware stack
│   ├── openapi.json             # Frozen OpenAPI specification
│   └── tests/                   # Unit, POC, and Testcontainers PostGIS/pgRouting integration tests
├── frontend/
│   ├── e2e/                     # Playwright E2E suite (Desktop Chrome, Android Chrome, iOS Safari)
│   ├── src/app/
│   │   ├── api-client/          # Generated Angular 19 typed API client
│   │   ├── core/                # Auth, i18n (he RTL / en LTR), HTTP interceptors, config
│   │   ├── features/            # admin, auth, legal (incl. AC-98 guard), map, my-tracks, not-found, upload
│   │   └── shared/              # Shared UI primitives & contracts
│   └── playwright.config.ts
├── nginx/                       # Unprivileged Nginx Dockerfile & reverse-proxy/CSP config
├── docs/                        # PRD, SPEC, ARCHITECTURE, TASKS, QA_REPORT, RUNBOOK
├── docker-compose.yml           # Local full-stack container topology (postgres, api, worker, nginx)
├── docker-compose.prod.yml      # Production Compose override (APP_ENV=production, fail-fast secrets, maintenance profile)
└── .env.example                 # Local & production environment variable template
```

## Prerequisites

- **Docker** and **Docker Compose** (v2) — required for local stack and backend integration tests (Testcontainers)
- **Python 3.11** (`>=3.11,<3.12`)
- **Node.js 22** and **npm**

## Local Development Quickstart

### 1. Full Stack with Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
```

Verify the stack on `http://localhost:8080`:

```bash
curl -i http://localhost:8080/
curl -i http://localhost:8080/api/health
curl -i http://localhost:8080/api/config/public
```

Expected responses:
- `GET /` -> `200 OK` serving the Angular SPA (`index.html`).
- `GET /api/health` -> `200 OK` `{"status":"ok","database":"ok"}`.
- `GET /api/config/public` -> `200 OK` `{"support_email":"support@ontrack.local","network_layer_min_zoom":12,"max_upload_mb":10}`.

Stop and remove containers/volumes when finished:

```bash
docker compose down -v
```

### 2. Backend Local Setup (Python 3.11 + Alembic)

```bash
python3.11 -m venv backend/.venv
source backend/.venv/bin/activate
cd backend
pip install -e ".[dev]"

# Start PostgreSQL (PostGIS + pgRouting) via Docker if not already running:
# docker compose up -d postgres

# Apply database migrations (uses DATABASE_URL from .env or environment)
alembic upgrade head

# Start FastAPI dev server on http://127.0.0.1:8000
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 3. Frontend Local Setup (Angular 19)

```bash
cd frontend
npm ci
npm start
```

The Angular dev server runs on `http://localhost:4200`.

## Testing & Verification Commands

### Backend (`backend/`)

Run with `backend/.venv` activated:

```bash
# Lint & strict static typecheck
ruff check .
mypy app

# Fast unit & non-integration tests (no Docker required)
pytest -m "not integration"

# PostGIS/pgRouting integration tests via Testcontainers (requires Docker)
pytest -m integration

# Privacy, PII redaction, and role authorization suite (AC-13, AC-42, AC-47, AC-70, AC-73, AC-93, AC-103)
pytest tests/integration/test_privacy_authz.py

# Full backend test suite (unit + integration, requires Docker)
pytest -v
```

### Frontend (`frontend/`)

```bash
# Lint, TypeScript typecheck, Vitest unit suite, and production bundle build
npm run lint
npm run typecheck
npm test
npm run build

# Bilingual (he / en) i18n catalog parity & RTL/LTR specs
npx vitest run \
  src/app/core/i18n/i18n.spec.ts \
  src/app/features/auth/auth-i18n.spec.ts \
  src/app/features/admin/admin-i18n.spec.ts \
  src/app/features/map/map-i18n.spec.ts \
  src/app/features/upload/upload-i18n.spec.ts

# Playwright E2E across all 3 profiles:
#   - desktop-chrome (1280x800)
#   - mobile-android-chrome (Pixel 7, 360x740 touch)
#   - mobile-ios-safari (iPhone 13 WebKit, touch)
npx playwright install --with-deps chromium webkit
npm run e2e
```

### Legal Copy Production Guard (`AC-98`)

Run before any production release to verify that `LEGAL_CONTENT_IS_PLACEHOLDER` is `false`, zero placeholder sentinels remain, and both `he` and `en` define all 9 non-empty legal sections:

```bash
cd frontend
npm run verify:legal    # Standalone AC-98 legal copy verification
npm run build:release   # Runs verify:legal && ng build (blocks release if placeholder copy remains)
```

*(Note: `verify:legal` and `build:release` exit `1` during development until counsel-approved bilingual copy replaces the development placeholders in `frontend/src/app/features/legal/legal-content.ts` as part of `T-029`.)*

## OpenAPI & Angular Client Regeneration

Whenever backend request/response schemas or routes change, regenerate `backend/openapi.json` and the Angular 19 client (`frontend/src/app/api-client/`) from `backend/`:

```bash
# Regenerate frozen OpenAPI JSON and TypeScript API client
python -m app.contracts.codegen

# Verify committed artifacts match current backend schemas (CI drift check)
python -m app.contracts.codegen --check
```

## Operational CLIs & Runbook

Quick production operations commands (run with `backend/.venv` activated inside `backend/`, or via Docker Compose):

```bash
# Production Compose deployment (enforces APP_ENV=production, COOKIE_SECURE=true, and required secrets)
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

# Run Procrastinate background worker (wired via resolve_default_worker_handlers())
python -m app.workers.app

# Run stalled-job reconciliation & DB/storage cleanup sweeps (or via Compose maintenance profile)
python -m app.workers.maintenance --all --json
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm maintenance

# Run non-destructive AC-95 production smoke tests (credentials via env vars only)
SMOKE_USERNAME="smoke_user" SMOKE_PASSWORD="<password>" \
  python -m app.ops.smoke_test --base-url https://ontrack.example.com --strict-prod --timeout-s 10 --output-json /tmp/smoke-report.json
```

For complete environment variable tables, pre-production gates (`T-028`/`T-029`), Procrastinate worker & `TECHNICAL_FAILED` recovery, admin batch import crash recovery, legacy user migration (`python -m app.migration`), POC evaluation benchmarks (`geo`, `routing`, `geocoding`), and PostgreSQL/PostGIS backup & restore drills, see **[docs/RUNBOOK.md](docs/RUNBOOK.md)**.
