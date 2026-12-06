# OnTrack v2 Operational Runbook

This runbook documents production configuration, pre-production release gates (`T-028` / `T-029`), Procrastinate worker operations, `TECHNICAL_FAILED` recovery, admin batch import crash recovery, legacy user migration (`T-019`), POC evaluation CLIs, and PostgreSQL + PostGIS backup/restore procedures for OnTrack v2.

All commands assume execution from `backend/` with `backend/.venv` activated unless noted otherwise.

---

## 1. Complete Environment Variables Reference

All runtime settings are loaded from environment variables (and optional `.env` file via Pydantic `BaseSettings` with `extra="ignore"`). Variables marked **Required (Prod)** must be explicitly set to non-default production values before deploying.

### 1.1 Core, Database, Geometry & Routing Defaults (`app.core.config.Settings`)

| Variable | Default | Type / Constraints | Prod Requirement / Notes |
| --- | --- | --- | --- |
| `APP_ENV` | `development` | `development \| test \| production` | **Required (Prod):** Set to `production`. Enables strict startup guards and disables `/docs`, `/redoc`, `/openapi.json`. |
| `DATABASE_URL` | `postgresql+psycopg://ontrack:ontrack@localhost:5432/ontrack` | SQLAlchemy URL (`psycopg` v3) | **Required (Prod Secret):** Must not match default URL or use passwords `ontrack`, `postgres`, `password`, `changeme`. |
| `DB_POOL_SIZE` | `5` | `int` (`1..100`) | Base SQLAlchemy connection pool size per process. |
| `DB_MAX_OVERFLOW` | `10` | `int` (`0..100`) | Burst connections above `DB_POOL_SIZE`. |
| `DB_STATEMENT_TIMEOUT_MS` | `15000` | `int` (`100..300000`) | Default PostgreSQL statement timeout (ms). |
| `UPLOAD_STORAGE_DIR` | `/data/uploads` | `str` (directory path) | Shared persistent volume path when `STORAGE_BACKEND=local` (must be mounted identically on `api` and `worker`). |
| `SUPPORT_EMAIL` | `support@ontrack.local` | `str` (email) | **Required (Prod):** Must be a valid non-`.local` email; exposed publicly via `GET /api/config/public`. |
| `NETWORK_LAYER_MIN_ZOOM` | `12` | `int` (`1..22`) | Minimum map zoom level to fetch public network edges. |
| `MAX_UPLOAD_MB` | `10` | `int` (`1..100`) | Max track upload file size (MB). Keep `nginx/nginx.conf` `client_max_body_size` at least `MAX_UPLOAD_MB + 2m`. |
| `COOKIE_SECURE` | `false` | `bool` | **Required (Prod):** Must be `true` (HTTPS only); startup fails in `APP_ENV=production` if `false`. |
| `LOG_LEVEL` | `INFO` | `str` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `MAX_UPLOAD_POINTS` | `50000` | `int` (`>=1`) | Hard cap on parsed track points per file. |
| `DEFAULT_POINT_SIMPLIFICATION_DISTANCE_M` | `20.0` | `float` (`>0`) | Default geodesic simplification distance (m) unless overridden in `app_config`. |
| `DEFAULT_NODE_SNAP_RADIUS_M` | `20.0` | `float` (`>0`) | Default node snapping radius (m) unless overridden in `app_config`. |
| `ROUTING_ALGORITHM` | `pgr_dijkstra` | `Literal["pgr_dijkstra"]` | Locked to exact shortest-path `pgr_dijkstra`. |
| `ROUTING_COST_MODE` | `distance` | `distance \| hops` | Cost weight for pgRouting pathfinding. |
| `ROUTING_CLOSE_RADIUS_M` | `2000.0` | `float` (`>0`) | Radius (m) for direct graph snapping before external access routing. |
| `ROUTING_FAR_RADIUS_M` | `10000.0` | `float` (`>= ROUTING_CLOSE_RADIUS_M`) | Max distance (m) to connect to graph via external access leg before full external fallback. |
| `ROUTING_FALLBACK_PROFILE` | `cycling-mountain` | `^[a-z0-9][a-z0-9_-]{0,63}$` | External routing profile for fallback legs. |
| `ROUTING_CONTINUITY_TOLERANCE_M` | `150.0` | `float` (`>0`) | Max allowable snap gap (m) between stitched external and graph legs. |
| `ROUTING_PROVIDER_TIMEOUT_S` | `10.0` | `float` (`>0`) | HTTP timeout (s) for external routing provider requests. |
| `ROUTING_PROVIDER_MAX_RETRIES` | `2` | `int` (`0..10`) | Retry count on transient external routing errors. |
| `QUEUE_BACKEND` | `procrastinate` | `Literal["procrastinate"]` | Locked to PostgreSQL-backed Procrastinate 3. |
| `WORKER_LEASE_DURATION_S` | `120` | `int` (`>=1`) | Active job lease TTL (s). Must satisfy `WORKER_HEARTBEAT_INTERVAL_S * 2 <= WORKER_LEASE_DURATION_S`. |
| `WORKER_HEARTBEAT_INTERVAL_S` | `30` | `int` (`>=1`) | Heartbeat lease-renewal interval (s). |
| `WORKER_RECONCILE_INTERVAL_S` | `60` | `int` (`>=1`) | Target cadence (s) for running `reconcile_stalled_jobs`. |
| `WORKER_MAX_ATTEMPTS` | `5` | `int` (`>=1`) | Max technical retry attempts before marking `TECHNICAL_FAILED` / `FAILED`. |
| `WORKER_JOB_RETENTION_DAYS` | `14` | `int` (`>=1`) | Retention target (days) for finished Procrastinate jobs. |

### 1.2 Authentication & CSRF (`app.auth.config.AuthSettings`)

| Variable | Default | Type / Notes |
| --- | --- | --- |
| `SESSION_TTL_DAYS` | `7` | `int` — Server-side session lifetime in days. |
| `SESSION_COOKIE_NAME` | `ontrack_session` | `str` — Session cookie name (`HttpOnly`, `SameSite=Lax`, `Secure` when `COOKIE_SECURE=true`). |
| `CSRF_ALLOWED_ORIGINS` | `()` (empty tuple) | **Required (Prod):** Allowed `Origin` values (e.g., `["https://ontrack.example.com"]`) for state-changing requests (`POST`/`PUT`/`PATCH`/`DELETE`). |

### 1.3 Rate Limiting & Draft Quotas (`app.core.rate_limit.RateLimitSettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `RATE_LIMIT_ENABLED` | `true` | Keep `true` in production (supplements Nginx edge zones). |
| `RATE_LIMIT_TRUSTED_PROXIES` | `""` | Comma-separated proxy IPs/CIDRs trusted for `X-Forwarded-For` (e.g., Docker Nginx bridge IP/subnet). |
| `RATE_LIMIT_MAX_BUCKETS` | `10000` | Max in-memory rate-limit bucket entries. |
| `RATE_LIMIT_PRUNE_INTERVAL_SECONDS` | `60` | Bucket pruning interval (s). |
| `MAX_ACTIVE_DRAFTS_PER_USER` | `5` | Max concurrent `DRAFT` uploads per user (also read by `StorageSettings`). |

Per-endpoint quotas (each endpoint has `_MAX_REQUESTS`, `_WINDOW_SECONDS`, `_MAX_CONCURRENT`):

| Prefix | `_MAX_REQUESTS` | `_WINDOW_SECONDS` | `_MAX_CONCURRENT` |
| --- | --- | --- | --- |
| `RATE_LIMIT_AUTH_LOGIN` | `10` | `60` | `5` |
| `RATE_LIMIT_AUTH_REGISTER` | `5` | `60` | `3` |
| `RATE_LIMIT_ROUTES` | `30` | `60` | `4` |
| `RATE_LIMIT_NETWORK_EDGES` | `60` | `60` | `6` |
| `RATE_LIMIT_UPLOADS_VALIDATE` | `15` | `60` | `2` |
| `RATE_LIMIT_UPLOADS_CONFIRM` | `15` | `60` | `2` |
| `RATE_LIMIT_EDGE_RATING` | `30` | `60` | `4` |
| `RATE_LIMIT_MAP_SEARCH` | `30` | `60` | `4` |

### 1.4 Eligibility & Route Replay (`app.eligibility.config.EligibilitySettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `ROUTE_RESERVATION_TTL_S` | `60` | `int` — Seconds before an unsettled `RESERVED` route slot expires. |
| `ROUTE_REPLAY_WINDOW_S` | `600` | `int` — Seconds an idempotent route response replay payload is cached. |

### 1.5 Durable Upload Storage (`app.integrations.storage.config.StorageSettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `STORAGE_BACKEND` | `local` | `local \| s3` — Local filesystem (`UPLOAD_STORAGE_DIR`) or S3-compatible bucket. |
| `S3_BUCKET` | `None` | Required if `STORAGE_BACKEND=s3`. |
| `S3_ENDPOINT_URL` | `None` | Optional custom S3-compatible endpoint URL. |
| `S3_REGION` | `us-east-1` | AWS/S3 region. |
| `S3_PREFIX` | `""` | Optional key prefix inside `S3_BUCKET`. |
| `ORPHAN_FILE_GRACE_MINUTES` | `30` | Minimum file age (minutes) before `cleanup_orphan_files` may remove an unreferenced file. |
| `MAX_ACTIVE_DRAFTS_PER_USER` | `5` | Shared with `RateLimitSettings`. |

*(Standard AWS credentials `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` or IAM role are resolved by `boto3` when using `s3`.)*

### 1.6 Ingestion & Admin Batch Sources (`app.ingestion.config.IngestionSettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `LOCAL_TRACKS_DIR` | `/data/tracks` | Server directory scanned by `POST /api/admin/imports` when `source="server"`. |
| `LOCAL_TRACKS_RECURSIVE` | `false` | Whether to scan subdirectories under `LOCAL_TRACKS_DIR`. |
| `BATCH_S3_BUCKET` | `None` | Required when running `POST /api/admin/imports` with `source="cloud"`. |
| `BATCH_S3_ENDPOINT_URL` | `None` | Optional custom S3 endpoint for cloud batch imports. |
| `BATCH_S3_REGION` | `us-east-1` | Region for `BATCH_S3_BUCKET`. |
| `BATCH_S3_PREFIX` | `""` | Key prefix inside `BATCH_S3_BUCKET`. |
| `INGESTION_DB_RETRY_MAX_ATTEMPTS` | `3` | Retry attempts on transient DB serialization/deadlock errors inside ingestion. |
| `INGESTION_DB_RETRY_BACKOFF_MS` | `50.0` | Initial backoff (ms) between DB retries. |

### 1.7 SMTP Mail (`app.integrations.mail.config.MailSettings`)

| Variable | Default | Prod Requirement / Notes |
| --- | --- | --- |
| `SMTP_HOST` | `localhost` | **Required (Prod):** Production SMTP relay host for admin batch summary emails. |
| `SMTP_PORT` | `587` | SMTP port (`587` for STARTTLS, `465` for implicit SSL). |
| `SMTP_USERNAME` | `None` | **Prod Secret (if authenticated):** SMTP username. |
| `SMTP_PASSWORD` | `None` | **Prod Secret (if authenticated):** SMTP password. |
| `SMTP_FROM_EMAIL` | `noreply@ontrack.local` | **Required (Prod):** Valid sender address matching SPF/DKIM domain. |
| `SMTP_USE_TLS` | `true` | Enable STARTTLS. |
| `SMTP_USE_SSL` | `false` | Enable implicit TLS/SSL (mutually exclusive with STARTTLS). |
| `SMTP_TIMEOUT_S` | `15.0` | SMTP socket timeout (s). |

### 1.8 External Routing Providers (`app.routing.config.RoutingSettings`)

| Variable | Default | Prod Requirement / Notes |
| --- | --- | --- |
| `ROUTING_PROVIDER` | `fake` | `fake \| ors \| graphhopper` — **Required (Prod):** Select `ors` or `graphhopper` after `T-028` benchmark sign-off. |
| `ROUTING_ACCESS_PROFILE` | `driving-car` | Profile used for access legs connecting start/finish to the off-road graph. |
| `ROUTING_PROVIDER_RETRY_BACKOFF_S` | `0.25` | `float` (`0.0..10.0`) — Retry backoff (s) between transient provider failures. |
| `ROUTING_PROVIDER_ALLOW_INSECURE_HTTP` | `false` | Must remain `false` in production (`https` enforced; `true` only allows `localhost`/`127.0.0.1`/`::1`). |
| `ORS_API_KEY` | `None` | **Prod Secret:** Required when `ROUTING_PROVIDER=ors` (or `GEOCODING_PROVIDER=ors_pelias`). |
| `ORS_BASE_URL` | `https://api.openrouteservice.org` | OpenRouteService API base URL. |
| `GRAPHHOPPER_API_KEY` | `None` | **Prod Secret:** Required when `ROUTING_PROVIDER=graphhopper`. |
| `GRAPHHOPPER_BASE_URL` | `https://graphhopper.com/api/1` | GraphHopper API base URL. |

### 1.9 Geocoding Providers (`app.integrations.geocoding.config.GeocodingSettings`)

| Variable | Default | Prod Requirement / Notes |
| --- | --- | --- |
| `GEOCODING_PROVIDER` | `fake` | `fake \| nominatim \| photon \| ors_pelias` — **Required (Prod):** Select live provider after `T-028` evaluation. |
| `GEOCODING_TIMEOUT_S` | `5.0` | Per-request HTTP timeout (s). |
| `GEOCODING_MAX_RETRIES` | `1` | Max retries on transient errors. |
| `GEOCODING_CACHE_ENABLED` | `false` | Optional in-process TTL cache for geocoding queries. |
| `GEOCODING_CACHE_TTL_S` | `300` | Cache TTL (s) when enabled. |
| `GEOCODING_CACHE_MAX_ENTRIES` | `512` | Max cached query entries. |
| `NOMINATIM_BASE_URL` | `https://nominatim.openstreetmap.org` | Nominatim base URL. |
| `NOMINATIM_USER_AGENT` | `OnTrackV2-GeocodingEval/1.0` | **Required if `nominatim`:** Set to an identifiable production User-Agent per OSM policy. |
| `NOMINATIM_EMAIL` | `None` | Optional contact email sent with Nominatim requests. |
| `PHOTON_BASE_URL` | `https://photon.komoot.io` | Photon base URL. |
| `ORS_PELIAS_BASE_URL` | `https://api.openrouteservice.org/geocode/search` | ORS Pelias endpoint (uses `ORS_API_KEY`). |
| `ORS_API_KEY` | `None` | **Prod Secret:** Required when `GEOCODING_PROVIDER=ors_pelias`. |

### 1.10 Network Layer (`app.network.config.NetworkSettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `NETWORK_LAYER_MAX_BBOX_SPAN_DEG` | `0.5` | Max bounding-box latitude/longitude span (degrees) for `GET /api/network/edges`. |
| `NETWORK_LAYER_MAX_BBOX_AREA_DEG2` | `0.25` | Max bounding-box area (deg^2). |
| `NETWORK_LAYER_MAX_EDGES` | `2000` | Max edges returned per viewport query. |
| `NETWORK_QUERY_STATEMENT_TIMEOUT_MS` | `5000` | PostgreSQL statement timeout (ms) for viewport edge queries. |

### 1.11 Tracks & Uploads (`app.tracks.config.TracksSettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `DRAFT_TTL_MINUTES` | `60` | Expiration window (minutes) for unconfirmed `DRAFT` uploads. |
| `IDEMPOTENCY_TTL_HOURS` | `24` | Retention window (hours) for `idempotency_records`. |
| `MULTIPART_OVERHEAD_BYTES` | `262144` | Allowed multipart framing overhead (256 KiB) above `MAX_UPLOAD_MB`. |
| `MULTIPART_MAX_PARTS` | `16` | Max multipart form parts accepted on upload validation. |

### 1.12 Worker Process (`app.workers.app.WorkerSettings`)

| Variable | Default | Notes |
| --- | --- | --- |
| `WORKER_CONCURRENCY` | `1` | `int` (`1..32`) — Concurrent jobs per Procrastinate worker process. |
| `WORKER_RETRY_BACKOFF_BASE_S` | `5.0` | `float` (`0..3600`) — Exponential backoff base delay (s); capped at `3600.0`s. |
| `WORKER_RECONCILE_PENDING_GRACE_S` | `30.0` | `float` (`0..86400`) — Minimum age (s) before a `PENDING`/`RETRY` row lacking a `todo` job is re-enqueued. |
| `WORKER_RECONCILE_BATCH_LIMIT` | `100` | `int` (`1..1000`) — Max rows reclaimed/re-enqueued per reconciliation pass. |
| `WORKER_SHUTDOWN_TIMEOUT_S` | `30.0` | `float` (`1..300`) — Graceful shutdown timeout (s). |

### 1.13 Docker Compose Host Overrides (`.env.example` / `docker-compose.yml`)

| Variable | Default | Notes |
| --- | --- | --- |
| `POSTGRES_USER` | `ontrack` | PostgreSQL role name. |
| `POSTGRES_PASSWORD` | `ontrack` | **Required (Prod Secret):** Replace with strong random password. |
| `POSTGRES_DB` | `ontrack` | PostgreSQL database name. |
| `POSTGRES_PORT` | `5432` | Bound to `127.0.0.1` on the host in `docker-compose.yml`. |
| `NGINX_PORT` | `8080` | External HTTP port mapped to container `:8080` (terminate TLS upstream or at edge LB). |

---

## 2. Deployment & Pre-Production Gates (`T-028` / `T-029`)

Do not cut over to production until all gates below are verified:

### 2.1 HTTPS/TLS, Cookies, CSRF & Edge Proxy

1. **TLS Termination:** Serve OnTrack exclusively over HTTPS (reverse proxy / load balancer forwarding to Nginx `:8080` with `X-Forwarded-Proto: https`).
2. **Production Env Guards (`APP_ENV=production`):**
   - `COOKIE_SECURE=true` (enforced on startup; refuses to boot if `false`).
   - `CSRF_ALLOWED_ORIGINS='["https://<your-domain>"]'` matching the canonical public origin.
   - Strong, non-default password in `DATABASE_URL`.
   - Real, non-`.local` `SUPPORT_EMAIL`.
   - `RATE_LIMIT_TRUSTED_PROXIES` set to the internal proxy CIDR so `X-Forwarded-For` (`$remote_addr` set by `nginx/nginx.conf`) resolves real client IPs accurately without allowing client spoofing.
3. **Production API Docs Disabled Automatically:** When `APP_ENV=production`, `backend/app/main.py` sets `docs_url=None`, `redoc_url=None`, and `openapi_url=None` — verify `/docs`, `/redoc`, and `/openapi.json` return `404`.
4. **Nginx CSP & Angular Production Build:** `nginx/nginx.conf` enforces `script-src 'self'` (blocking inline scripts/event handlers) and `img-src` allowlisting `https://israelhiking.osm.org.il` and `https://*.tile.openstreetmap.org`. Keep `optimization.styles.inlineCritical: false` in `frontend/angular.json` so Leaflet CSS is loaded via clean `<link rel="stylesheet">` tags without CSP-blocked inline `onload` handlers.

### 2.2 `AC-98` Bilingual Legal Copy Gate

Replace the development placeholder copy in `frontend/src/app/features/legal/legal-content.ts` with counsel-approved Hebrew (`he`) and English (`en`) Privacy & Terms text (9 non-empty sections each) and set `LEGAL_CONTENT_IS_PLACEHOLDER = false`. Verify before building the production frontend bundle:

```bash
cd frontend
npm run verify:legal
# Or from repository root:
node frontend/src/app/features/legal/verify-legal-content.mjs
```

Expected exit code `0` (`[AC-98 PASS] Approved bilingual 9-section legal content verified...`). Exit code `1` blocks production release. Use the guarded release build script (which gates `ng build` on `verify:legal` and runs automatically on `v*` tag pushes in `.github/workflows/ci.yml`):

```bash
cd frontend && npm run build:release
```

### 2.3 Worker Handler, Compose Prod Override & Maintenance Wiring

> **Batch 11 Resolution (`T-029` Engineering Prep Complete):**
> 1. `docker-compose.yml` runs `["python", "-m", "app.workers.app"]` on the `worker` service (`worker` mounts `uploads_data:/data/uploads` with `UPLOAD_STORAGE_DIR=/data/uploads` and `depends_on: postgres: condition: service_healthy`).
> 2. `backend/app/workers/app.py:main()` calls `resolve_default_worker_handlers()`, which lazily imports and returns `build_ingestion_worker_handlers()` from `app.workers.ingestion_jobs` (avoiding circular imports while keeping `create_worker_app(..., handlers=None)` isolated for unit tests).
> 3. Periodic reconciliation and cleanup sweeps are packaged in `python -m app.workers.maintenance` and exposed via the `maintenance` Compose profile service in `docker-compose.prod.yml`.

**Production Compose Deployment (`docker-compose.prod.yml`):**
`docker-compose.prod.yml` layers on top of `docker-compose.yml` to enforce `APP_ENV=production`, `COOKIE_SECURE="true"`, and fail-fast `${VAR:?...}` required production environment variables (`POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `DATABASE_URL`, `SUPPORT_EMAIL`, `CSRF_ALLOWED_ORIGINS`, `RATE_LIMIT_TRUSTED_PROXIES`) across `postgres`, `api`, and `worker`:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

Schedule periodic maintenance execution (cron / systemd timer / Kubernetes CronJob) against the `maintenance` profile service (or `python -m app.workers.maintenance --all --json` directly inside the backend container/venv):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm maintenance
```

---

## 3. Worker Operations & `TECHNICAL_FAILED` Recovery

### 3.1 Priority Queues & Worker CLI

Procrastinate 3 fetches jobs ordered by `priority DESC, id ASC`. OnTrack defines four queues with explicit numeric priorities (`backend/app/workers/app.py`):

| Queue Name | Task Name | Numeric Priority | Purpose |
| --- | --- | --- | --- |
| `user_uploads` | `app.workers.tasks.ingest_upload` | `100` (highest) | Interactive user track ingestion |
| `batch_files` | `app.workers.tasks.ingest_batch_file` | `10` | Admin batch import files |
| `emails` | `app.workers.tasks.send_batch_email` | `5` | Decoupled localized batch summary emails |
| `maintenance` | `app.workers.tasks.reconcile_stalled_jobs` | `0` (lowest) | Stalled lease reclamation & orphan re-enqueue |

CLI usage (reads `DATABASE_URL` strictly from settings/env; `main()` wires `resolve_default_worker_handlers()` automatically):

```bash
# Consume all queues using WORKER_CONCURRENCY
python -m app.workers.app

# Dedicated high-priority user-upload worker
python -m app.workers.app --queues user_uploads --concurrency 2

# Drain currently queued jobs and exit cleanly
python -m app.workers.app --queues user_uploads,batch_files,emails,maintenance --one-shot
```

### 3.2 Lease Heartbeats, Stale-Worker Fencing & Alerts

- **Claim & Heartbeat:** Claiming an upload (`claim_upload_attempt`) or batch file (`claim_batch_file_attempt`) generates a fresh UUID `active_attempt_id`, increments `attempt_count`, sets `status='PROCESSING'`, and sets `lease_expires_at = now() + WORKER_LEASE_DURATION_S`. While processing, `LeaseHeartbeatThread` renews `lease_expires_at` every `WORKER_HEARTBEAT_INTERVAL_S`.
- **Universal Fencing (`AC-80`):** Every state transition executes inside a savepoint matching `WHERE id = :id AND status = 'PROCESSING' AND active_attempt_id = :attempt_id`. If a paused worker's lease expired and another worker reclaimed the row, the stale worker matches `0` rows, rolls back its savepoint, and exits cleanly via `StaleAttemptError` without corrupting state or duplicating graph edges.
- **Retry Backoff & Exhaustion:** Technical errors schedule `RETRY` with capped exponential backoff (`WORKER_RETRY_BACKOFF_BASE_S * 2^(attempt-1)`, capped at `3600s`). When `attempt_count >= WORKER_MAX_ATTEMPTS`:
  - User uploads transition to `TECHNICAL_FAILED` (**provisional contribution credit is preserved**).
  - Batch files transition to `FAILED`.
  - Post-commit, `StructuredLogAlertHook` emits an `ERROR` log line tagged `operational_alert.technical_failure` containing `entity_type`, `entity_id`, `attempt_count`, `error_category`, `credit_preserved`, `occurred_at`, and `safe_message` (strictly zero PII or stack traces). Configure log-based alerting on `operational_alert.technical_failure`.

### 3.3 Running Stalled-Job Reconciliation & Cleanup Routines

Use the standalone maintenance CLI `python -m app.workers.maintenance` (reads `DATABASE_URL` strictly from `Settings`/env, exposes no `--database-url` flag, disposes the SQLAlchemy engine in `finally:`, and scrubs DB credentials from stderr):

```bash
# Reconcile stalled PROCESSING leases and orphaned PENDING/RETRY rows
python -m app.workers.maintenance --reconcile --json

# Run all 5 cleanup sweeps (drafts, orphan files, sessions, route_usage, idempotency)
python -m app.workers.maintenance --cleanup --json

# Run both reconciliation and all cleanup sweeps
python -m app.workers.maintenance --all --json
```

When deploying with Docker Compose, invoke the `maintenance` profile service defined in `docker-compose.prod.yml` (`command: ["python", "-m", "app.workers.maintenance", "--all", "--json"]`):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm maintenance
```

> **Safety invariant:** `cleanup_route_usage` expires overdue `RESERVED` rows and nulls expired `response_json` replay payloads, and **never deletes `CONSUMED` rows** (preserving lifetime `FREE_ROUTE_CREATIONS` enforcement). `cleanup_expired_sessions` deletes only `expires_at <= now()` (preserving unexpired revoked sessions for multi-tab logout safety).

### 3.4 Diagnosing & Safely Re-Queueing `TECHNICAL_FAILED` Uploads

1. **Inspect failed uploads and recent ingestion runs:**
   ```sql
   SELECT id, user_id, status, attempt_count, error_category, safe_error_message,
          original_ref, created_at, processed_at
   FROM uploads
   WHERE status = 'TECHNICAL_FAILED'
   ORDER BY processed_at DESC NULLS LAST;
   ```
2. **Verify root cause is resolved** before re-queueing:
   - `STORAGE_ERROR`: Verify the object/file at `uploads.original_ref` exists and is readable in `UPLOAD_STORAGE_DIR` (or `S3_BUCKET`).
   - `LEASE_EXPIRED_EXHAUSTED` / `TRANSIENT_ERROR`: Verify DB/worker health, memory limits, and statement timeouts.
3. **Check whether ingestion already committed graph edges** (defensive check):
   ```sql
   SELECT COUNT(*) AS seg_count FROM upload_segments WHERE upload_id = '<UPLOAD_UUID>';
   SELECT COUNT(*) AS contrib_count
   FROM edge_contributions AS ec
   JOIN ingestion_runs AS ir ON ir.id = ec.ingestion_run_id
   WHERE ir.upload_id = '<UPLOAD_UUID>';
   ```
   *(Note: `upload_segments` is populated during `POST /api/uploads/validate` and is normally `>= 1` on a `TECHNICAL_FAILED` upload, whereas `ingestion_runs` and `edge_contributions` will be `0` because the failed ingestion transaction rolled back. On retry, `IngestionPipelineService` runs per-upload graph updates atomically and enforces unique ingestion-run and contribution constraints.)*
4. **Re-queue safely in a single PostgreSQL transaction** (preserves provisional contribution credit, preserves immutable `config_snapshot` and `original_ref`, resets `attempt_count = 0`, sets `status = 'RETRY'`, and transactionally defers the Procrastinate job via `enqueue_upload_ingestion`):

```bash
UPLOAD_ID="<UPLOAD_UUID>" python -c "
import os
from uuid import UUID
from sqlalchemy import text
from app.core.config import get_settings
from app.core.db import create_db_engine, create_session_factory
from app.workers.app import enqueue_upload_ingestion

upload_id = UUID(os.environ['UPLOAD_ID'])
engine = create_db_engine(get_settings())
sf = create_session_factory(engine)
try:
    with sf() as session, session.begin():
        row = session.execute(
            text('''
                UPDATE uploads
                SET status = 'RETRY',
                    attempt_count = 0,
                    active_attempt_id = NULL,
                    lease_expires_at = NULL,
                    error_category = NULL,
                    safe_error_message = NULL,
                    processed_at = NULL
                WHERE id = :uid AND status = 'TECHNICAL_FAILED'
                RETURNING id
            '''),
            {'uid': upload_id},
        ).first()
        if row is None:
            raise SystemExit(f'Upload {upload_id} is not in TECHNICAL_FAILED state.')
        job_id = enqueue_upload_ingestion(session, upload_id)
        print(f'Re-queued upload {upload_id} as Procrastinate job {job_id}')
finally:
    engine.dispose()
"
```

---

## 4. Batch Import Operations & Crash Recovery

### 4.1 Triggering an Admin Batch Import (`POST /api/admin/imports`)

- Requires an authenticated `system` administrator session cookie plus same-origin CSRF headers (`Origin` and `X-Requested-With: XMLHttpRequest`).
- Request payload: `{"source": "cloud"}` (reads from `BATCH_S3_BUCKET` / `BATCH_S3_PREFIX`) or `{"source": "server"}` (reads from `LOCAL_TRACKS_DIR`).
- Returns `202 Accepted` with the created `batch_imports` summary (`batch_id`, `status`, `total_files`, counters).
- **Single-Flight Duplicate Lock:** Only one active batch import (`QUEUED` or `RUNNING`) may execute at a time (protected by a PostgreSQL advisory lock + active-row check). Concurrent calls fail fast with `409 Conflict` (`code: "BATCH_IMPORT_ALREADY_RUNNING"`).

### 4.2 Inspecting Batch Progress

```sql
SELECT id, source, status, total_files, imported_count, skipped_count, failed_count,
       started_at, finished_at, email_sent_at
FROM batch_imports
ORDER BY started_at DESC
LIMIT 10;

SELECT status, COUNT(*) AS files
FROM batch_files
WHERE batch_id = '<BATCH_UUID>'
GROUP BY status;
```

### 4.3 Crash Recovery Without Re-Ingesting Completed Files

If the worker crashes mid-batch:
- Files already in `COMPLETED`, `SKIPPED`, or `FAILED` are terminal and will **never** be re-claimed (`claim_batch_file_attempt` only claims `PENDING` or `RETRY`).
- Files stuck in `PROCESSING` with an expired `lease_expires_at`, or `PENDING`/`RETRY` rows whose Procrastinate job was lost, are recovered by running `handle_reconcile_stalled_jobs` (see §3.3). That call reclaims expired leases, re-enqueues only unfinished files, and runs `finalize_ready_batch_imports` to close out any batch whose files are all terminal.
- To retry specific `FAILED` files after fixing an external source/storage issue (without re-running `COMPLETED` files), reset the failed `batch_files` rows and — if the parent `batch_imports` row already reached a terminal state (`COMPLETED_WITH_ERRORS` or `FAILED`) — reset `batch_imports` back to `RUNNING` (`finished_at = NULL`) in the same transaction so `try_finalize_batch_import()` recomputes counts and final status once the retried files finish:

```bash
BATCH_ID="<BATCH_UUID>" python -c "
import os
from uuid import UUID
from sqlalchemy import text
from app.core.config import get_settings
from app.core.db import create_db_engine, create_session_factory
from app.workers.app import enqueue_batch_file_ingestion

batch_id = UUID(os.environ['BATCH_ID'])
engine = create_db_engine(get_settings())
sf = create_session_factory(engine)
try:
    with sf() as session, session.begin():
        ids = session.scalars(
            text('''
                UPDATE batch_files
                SET status = 'RETRY',
                    attempt_count = 0,
                    active_attempt_id = NULL,
                    lease_expires_at = NULL,
                    error_category = NULL,
                    safe_reason = NULL,
                    finished_at = NULL
                WHERE batch_id = :bid AND status = 'FAILED'
                RETURNING id
            '''),
            {'bid': batch_id},
        ).all()
        if ids:
            session.execute(
                text('''
                    UPDATE batch_imports
                    SET status = 'RUNNING',
                        finished_at = NULL
                    WHERE id = :bid
                      AND status IN ('COMPLETED_WITH_ERRORS', 'FAILED')
                '''),
                {'bid': batch_id},
            )
            for bf_id in ids:
                enqueue_batch_file_ingestion(session, int(bf_id))
        print(f'Re-queued {len(ids)} FAILED batch files for batch {batch_id}')
finally:
    engine.dispose()
"
```

### 4.4 Decoupled Localized SMTP Summary Email Retries

Batch completion/failure emails are decoupled onto the `emails` queue (`priority=5`, `app.workers.tasks.send_batch_email`) and localized to the initiating admin's `preferred_language` (`he` / `en`).

- `deliver_batch_import_email` reads batch metadata in a short transaction, sends via SMTP outside any DB transaction, and stamps `batch_imports.email_sent_at` only after SMTP succeeds.
- On SMTP failure, `email_sent_at` remains `NULL` and `handle_send_batch_email` schedules exponential retries up to `WORKER_MAX_ATTEMPTS`.
- If retries were exhausted during an SMTP outage, locate unsent terminal batches (`SELECT id FROM batch_imports WHERE finished_at IS NOT NULL AND email_sent_at IS NULL;`) and re-enqueue or send directly once SMTP recovers:

```bash
BATCH_ID="<BATCH_UUID>" python -c "
import os
from uuid import UUID
from app.core.config import get_settings
from app.core.db import create_db_engine, create_session_factory
from app.workers.ingestion_jobs import handle_send_batch_email

engine = create_db_engine(get_settings())
try:
    print(handle_send_batch_email(create_session_factory(engine), UUID(os.environ['BATCH_ID'])))
finally:
    engine.dispose()
"
```

---

## 5. Legacy User Migration (`T-019`)

CLI entrypoint: `python -m app.migration {inspect,migrate,verify}` (supports `.json`, `.csv`, or a legacy PostgreSQL URL as `--input`; error output automatically scrubs database credentials).

### 5.1 Step 1 — Inspect Legacy Source (Read-Only)

Reports total/valid/invalid rows, role counts (`regular`, `system`, `inactive`), hash categories, how many passwords are Argon2id-compatible or auto-rehashed on login, and how many require support-assisted reset:

```bash
python -m app.migration inspect \
  --input /path/to/legacy_users.csv \
  --json
```

For a legacy PostgreSQL source, pass `--input "postgresql+psycopg://..."` and optionally `--table users`. Exits `1` if validation issues are found.

### 5.2 Step 2 — Dry-Run & Transactional Migration

> **Credential hygiene note:** `python -m app.migration migrate` and `verify` currently require `--database-url` as an explicit CLI flag (they do not automatically read `DATABASE_URL` from the environment). Because CLI arguments are visible in host `ps` output during execution, run migrations from an isolated single-tenant admin container/host and prefer a passwordless URL backed by `~/.pgpass` (or `PGPASSFILE` / IAM auth) instead of an inline password. On shared multi-tenant hosts, invoke `migrate_users_to_database()` / `verify_migrated_database()` directly from Python reading `os.environ["DATABASE_URL"]`. CLI error output automatically scrubs database credentials.

1. Run a non-destructive `--dry-run` first and inspect the reset manifest:
   ```bash
   python -m app.migration migrate \
     --input /path/to/legacy_users.csv \
     --database-url "postgresql+psycopg://ontrack@db.internal:5432/ontrack" \
     --dry-run \
     --reset-report /tmp/reset-manifest.csv \
     --on-conflict error
   ```
2. Execute the transactional migration (omit `--dry-run`):
   ```bash
   python -m app.migration migrate \
     --input /path/to/legacy_users.csv \
     --database-url "postgresql+psycopg://ontrack@db.internal:5432/ontrack" \
     --reset-report /tmp/reset-manifest.csv \
     --on-conflict error
   ```

**Password Hash Handling & Role Preservation:**
- **Compatible Argon2id hashes:** Kept intact; users log in immediately.
- **Upgradeable Argon2 hashes:** Kept and transparently rehashed to current Argon2id parameters on next successful login.
- **Strong non-Argon2 KDFs (PBKDF2-SHA256, scrypt, bcrypt):** Locked for support-assisted reset by default; pass `--preserve-non-argon2` if you intend to preserve them instead of locking.
- **Weak/unknown/plaintext/missing hashes:** Replaced with a cryptographically unmatchable locked sentinel so login is strictly blocked, and exported to `--reset-report` (`.csv` or `.json`, strictly free of raw hashes or passwords) for support-assisted resets.
- **Roles & Active State:** Preserves `regular`, `system`, and `inactive` values in `users.user_type` (there is no separate `is_active` column). Login attempts for `inactive` accounts return generic `401 INVALID_CREDENTIALS` (`AC-8` anti-enumeration), while existing live sessions for deactivated accounts are rejected with `403 ACCOUNT_INACTIVE` (`AC-70`). Advances PostgreSQL `users_id_seq` past the maximum imported user ID.
- **Conflicts:** `--on-conflict error` (default) aborts the entire transaction on any existing ID/username/email conflict; `--on-conflict skip` skips conflicting rows.

### 5.3 Step 3 — Verify Migrated Database

Verifies user/role counts, `users_id_seq` alignment, zero unsafe non-sentinel hashes, that locked sentinels and inactive accounts are blocked from login, and optionally runs synthetic `authenticate_user()` probes from `--credentials`:

```bash
python -m app.migration verify \
  --database-url "postgresql+psycopg://ontrack@db.internal:5432/ontrack" \
  --credentials /path/to/synthetic_probes.json
```

Exits `0` only when all checks pass (`PASSED`).

---

## 6. POC & Evaluation CLIs (`T-028`)

### 6.1 Node Snapping & Geometry Quality Benchmark (`app.domain.geo.cli`)

Evaluates GPX/KML parsing, geodesic point reduction, and node snapping across `reduction_m:snap_m` pairs:

```bash
# In-memory benchmark against built-in Israel fixtures
python -m app.domain.geo.cli \
  --input tests/fixtures/geo \
  --in-memory \
  --labels-json tests/fixtures/geo/labels.json \
  --pairs "5:5,10:10,20:20,20:10,30:20"

# Against PostGIS (prefer DATABASE_URL env var over --database-url)
DATABASE_URL="$DATABASE_URL" python -m app.domain.geo.cli \
  --input /path/to/tracks \
  --reset-db \
  --recursive \
  --output-json /tmp/snapping-report.json
```

### 6.2 External Routing Provider Comparison (`app.integrations.routing.cli`)

Compares `ors`, `graphhopper`, and/or `fake` over a JSON file of origin/destination coordinate pairs (reads `ORS_API_KEY` and `GRAPHHOPPER_API_KEY` from environment):

```bash
ORS_API_KEY="<key>" GRAPHHOPPER_API_KEY="<key>" \
  python -m app.integrations.routing.cli \
  --input /path/to/pairs.json \
  --providers ors,graphhopper \
  --profiles driving-car,cycling-mountain \
  --timeout-s 10 \
  --max-retries 2 \
  --output-json /tmp/routing-comparison.json
```

### 6.3 Geocoding Provider Evaluation (`app.integrations.geocoding.cli`)

Evaluates `fake`, `nominatim`, `photon`, and/or `ors_pelias` against the curated Israel Hebrew/English/POI benchmark suite (or a custom `--queries` JSON file):

```bash
ORS_API_KEY="<key>" NOMINATIM_USER_AGENT="OnTrackV2-ProdEval/1.0 (ops@example.com)" \
  python -m app.integrations.geocoding.cli \
  --providers nominatim,photon,ors_pelias \
  --limit 5 \
  --timeout 5 \
  --output /tmp/geocoding-eval.json
```

---

## 7. PostgreSQL + PostGIS Backup & Restore Drill

OnTrack state spans **two durable stores** that must be backed up consistently:
1. **PostgreSQL database** (PostGIS + pgRouting graph, users, sessions, uploads metadata, ratings, `app_config`, `procrastinate_jobs`).
2. **Uploaded track files** (`uploads_data` volume at `UPLOAD_STORAGE_DIR`, or `S3_BUCKET` when `STORAGE_BACKEND=s3`).

### 7.1 Backup Procedure

> **Security hygiene:** Database dumps contain `users.password_hash`, `sessions.token_hash`, and user PII. Always create backup directories with restrictive permissions (`umask 077` / `chmod 700`) and encrypt backup artifacts (e.g., `age`, GPG, or cloud KMS SSE) before transferring them off-host or storing them in archival object storage.

1. Take a logical custom-format PostgreSQL dump (`-Fc` preserves PostGIS geometries, schemas, sequences, and indexes cleanly):
   ```bash
   umask 077
   BACKUP_TS="$(date -u +%Y%m%dT%H%M%SZ)"
   mkdir -p "/backups/$BACKUP_TS"
   chmod 700 "/backups/$BACKUP_TS"

   # Using Docker Compose postgres container (or direct pg_dump with PGPASSFILE/~/.pgpass)
   docker compose exec -T postgres pg_dump \
     -U "${POSTGRES_USER:-ontrack}" \
     -d "${POSTGRES_DB:-ontrack}" \
     -Fc --no-owner --no-acl \
     > "/backups/$BACKUP_TS/ontrack.dump"
   ```
2. Snapshot the persistent upload storage volume (if `STORAGE_BACKEND=local`; for S3, enable bucket versioning and cross-region replication):
   ```bash
   docker run --rm \
     -v ontrackv2_uploads_data:/data/uploads:ro \
     -v "/backups/$BACKUP_TS:/backup" \
     alpine tar -czf /backup/uploads_data.tar.gz -C /data/uploads .
   ```
   *(Verify the exact Docker volume name via `docker volume ls | grep uploads_data`, and encrypt `ontrack.dump` and `uploads_data.tar.gz` prior to off-host transfer.)*

### 7.2 Restore Drill Procedure (Target/Staging Environment)

1. Stop `api` and `worker` so no writes occur during restore:
   ```bash
   docker compose stop api worker
   ```
2. Recreate the target database with PostGIS & pgRouting extensions enabled:
   ```bash
   docker compose exec -T postgres psql -U "${POSTGRES_USER:-ontrack}" -d postgres -c \
     "DROP DATABASE IF EXISTS ${POSTGRES_DB:-ontrack}; CREATE DATABASE ${POSTGRES_DB:-ontrack};"
   docker compose exec -T postgres psql -U "${POSTGRES_USER:-ontrack}" -d "${POSTGRES_DB:-ontrack}" -c \
     "CREATE EXTENSION IF NOT EXISTS postgis; CREATE EXTENSION IF NOT EXISTS pgrouting;"
   ```
3. Restore the database dump:
   ```bash
   docker compose exec -T postgres pg_restore \
     -U "${POSTGRES_USER:-ontrack}" \
     -d "${POSTGRES_DB:-ontrack}" \
     --no-owner --no-acl --exit-on-error \
     < "/backups/$BACKUP_TS/ontrack.dump"
   ```
4. Restore the upload storage volume (if `STORAGE_BACKEND=local`):
   ```bash
   docker run --rm \
     -v ontrackv2_uploads_data:/data/uploads \
     -v "/backups/$BACKUP_TS:/backup:ro" \
     alpine sh -c "rm -rf /data/uploads/* && tar -xzf /backup/uploads_data.tar.gz -C /data/uploads"
   ```
5. Start `api` and `worker`:
   ```bash
   docker compose up -d api worker nginx
   ```

### 7.3 Post-Restore Smoke Verification Checklist

Run all checks below after every restore drill and record results in your drill log:

- [ ] **Extensions & Alembic head:**
  ```sql
  SELECT extname, extversion FROM pg_extension WHERE extname IN ('postgis', 'pgrouting');
  SELECT version_num FROM alembic_version;
  ```
- [ ] **Core table integrity & graph revision:**
  ```sql
  SELECT id, revision FROM graph_metadata;
  SELECT
    (SELECT COUNT(*) FROM users) AS users,
    (SELECT COUNT(*) FROM nodes) AS nodes,
    (SELECT COUNT(*) FROM edges) AS edges,
    (SELECT COUNT(*) FROM uploads) AS uploads,
    (SELECT COUNT(*) FROM edge_ratings) AS edge_ratings,
    (SELECT COUNT(*) FROM app_config) AS app_config;
  ```
- [ ] **Upload file consistency (`uploads.original_ref` <-> storage):**
  Verify every active/in-flight `uploads` row (`status IN ('PENDING','PROCESSING','RETRY','TECHNICAL_FAILED','ACTIVE')`) resolves to an existing file in `UPLOAD_STORAGE_DIR` (or `S3_BUCKET`):
  ```bash
  python -c "
  from sqlalchemy import select
  from app.core.config import get_settings
  from app.core.db import create_db_engine, create_session_factory
  from app.core.models import Upload
  from app.integrations.storage.factory import create_storage_adapter

  settings = get_settings()
  engine = create_db_engine(settings)
  storage = create_storage_adapter(core_settings=settings)
  active_statuses = ('PENDING', 'PROCESSING', 'RETRY', 'TECHNICAL_FAILED', 'ACTIVE')
  try:
      with create_session_factory(engine)() as session:
          refs = session.scalars(
              select(Upload.original_ref).where(
                  Upload.status.in_(active_statuses),
                  Upload.original_ref.is_not(None),
              )
          ).all()
      stored = {item.key for item in storage.list_keys()}
      missing = [r for r in refs if r not in stored]
      print(f'checked={len(refs)} missing={len(missing)}')
      if missing:
          raise SystemExit(f'Missing storage keys: {missing[:10]}')
  finally:
      engine.dispose()
  "
  ```
- [ ] **Automated `AC-95` HTTP, Security & Auth Smoke CLI (`app.ops.smoke_test`):**
  Run the non-destructive smoke-test runner against the target URL (`--strict-prod` enforces `https://`, non-`.local` `support_email`, `/docs` + `/redoc` + `/openapi.json` returning `404`, and `HttpOnly; Secure; SameSite=Lax` session cookies). Supply test credentials **strictly via environment variables** `SMOKE_USERNAME` and `SMOKE_PASSWORD` (no `--password` CLI flag exists; omitting both skips authenticated checks and runs public/SPA checks only):
  ```bash
  SMOKE_USERNAME="smoke_user" SMOKE_PASSWORD="<password>" \
    python -m app.ops.smoke_test \
    --base-url https://ontrack.example.com \
    --strict-prod \
    --timeout-s 10 \
    --output-json /tmp/smoke-report.json
  ```
  Checks executed: `GET /api/health` (`200`), `GET /api/config/public` (`200`, zero secret keys), `/docs` + `/redoc` + `/openapi.json` (`404` under `--strict-prod`), `GET /privacy-and-terms-of-use` (`200` SPA fallback), and when `SMOKE_USERNAME`/`SMOKE_PASSWORD` are set: CSRF `POST /api/auth/login`, `GET /api/auth/me`, `GET /api/map/search?q=Carmel&limit=1`, `GET /api/network/edges?bbox=34.9,32.5,35.1,32.7&zoom=12`, and CSRF `POST /api/auth/logout` (`revoked: true`).
- [ ] **Functional routing smoke:** Log in as a test user and execute one `POST /api/routes` query to confirm pgRouting pathfinding executes cleanly.
