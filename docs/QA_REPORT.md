# OnTrack v2.4 — QA Report

## Batch 1: Foundation (`T-001` & `T-002`)

**QA Engineer:** `qa-engineer`  
**Scope (Phase 1 — Backend & Infra):** `T-001` (Repo Bootstrap, Docker Compose, Nginx, CI, Backend Packaging) & `T-002` (PostGIS/pgRouting Extensions, Alembic `0001_poc_foundation`, `GET /api/health`, `GET /api/config/public`)  
**Scope (Phase 2 — Frontend & Full Stack):** `frontend/` contract/lint/typecheck/Vitest/build + `docker compose up -d --build` (4-service boot verified; external `localhost:8080` probe & `docker compose down -v` blocked on 60s user approval timeout).

### Summary

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint | `backend/.venv/bin/ruff check .` | **PASS** | `All checks passed!` (post-fix; covers `app/`, `alembic/`, and `tests/`) |
| Backend Typecheck | `backend/.venv/bin/mypy app` | **PASS** | `Success: no issues found in 11 source files` (post-fix) |
| Alembic CLI Check | `python -W error::DeprecationWarning -m alembic heads` | **PASS** | `0001_poc_foundation (head)` with **zero** Alembic `DeprecationWarning` |
| Backend Unit Tests | `backend/.venv/bin/pytest tests/unit -v` | **PASS** | `62 passed in 1.09s` (post-fix security & review regression suite) |
| Backend Integration Tests (Testcontainers) | `backend/.venv/bin/pytest -v` | **PASS** | `4/4 integration passed` against `pgrouting/pgrouting:16-3.5-3.7` (`0001_poc_foundation.py` & `db.py` unchanged since `#11`) |
| Frontend Lint | `npm run lint` (`eslint .`) | **PASS** | 0 errors (post-fix) |
| Frontend Typecheck | `npm run typecheck` (`tsc --noEmit`) | **PASS** | 0 errors (post-fix) |
| Frontend Unit Tests | `npm test` (`vitest run`) | **PASS** | `4 passed (4)` in `src/app/app.component.spec.ts` (post-fix) |
| Frontend Production Build | `CI=true NG_CLI_ANALYTICS=false npm run build` | **PASS** | Produced `dist/ontrack/browser/index.html` (Initial total `226.00 kB`, est. transfer `63.49 kB`, post-fix) |
| Docker Compose Build & Boot | `docker compose up -d --build && docker compose ps` | **PASS** | All 4 services built & booted cleanly: `postgres` (`healthy`), `api` (`healthy`, ran `alembic upgrade head` + passed `/api/health` check), `worker` (`Up`), `nginx` (`Up`, `:8080->80`) |
| Live Nginx HTTP Probe & Teardown | `localhost:8080` HTTP check + `docker compose down -v` | **BLOCKED (Approval Timeout)** | Unsandboxed command timed out waiting 60s for user approval; not retried per permission policy. Containers remain running on `:8080` until `docker compose down -v` is run. |

---

### Test Suites Created & Verified

#### 1. Unit Tests (`backend/tests/unit/`)

- **`test_config.py`** (25 cases — PASS):
  - `Settings` defaults (`app_env`, `database_url`, pool/timeout params, `upload_storage_dir`, `support_email`, `network_layer_min_zoom`, `max_upload_mb`, `cookie_secure`, `log_level`).
  - Environment variable overrides and `extra="ignore"` behavior.
  - Range bounds for `network_layer_min_zoom` (`1..22`) and `max_upload_mb` (`1..100`), plus `app_env` literal validation.
  - Production guardrails: rejects `cookie_secure=False`, empty/whitespace/malformed/`*.local` `support_email` in `production`; accepts valid production config.
  - `get_settings()` `@lru_cache` caching and `cache_clear()` reset behavior.
- **`test_errors.py`** (6 cases — PASS):
  - `AppError` JSON envelope `{code, message, details?}` omitting `details` when `None` and including it when present.
  - `RequestValidationError` mapped to HTTP `422` with `code="VALIDATION_ERROR"` and sanitized `{loc, msg, type}` error list.
  - `StarletteHTTPException` (`403`, `404`, `405`) mapped to canonical error codes; `500`/`503` strip internal details.
  - Unhandled `Exception` mapped to HTTP `500` `INTERNAL_ERROR` with zero traceback or credential/secret leakage.
- **`test_health_unit.py`** (5 cases — PASS):
  - `GET /api/health` returns `200 {"status": "ok", "database": "ok"}` when `ping_database` succeeds, and `503 {"code": "SERVICE_UNAVAILABLE", "message": "Service temporarily unavailable.", "details": {"database": "unreachable"}}` when `ping_database` returns `False`.
  - `GET /api/config/public` returns exact non-secret keys (`support_email`, `network_layer_min_zoom`, `max_upload_mb`) and never exposes `database_url`, credentials, `cookie_secure`, or internal paths.
  - `ping_database` executes `SET LOCAL statement_timeout = 2000` followed by `SELECT 1`, and catches `SQLAlchemyError` returning `False`.
- **`test_infra_config.py`** (4 cases — PASS):
  - `nginx/nginx.conf`: validates `try_files $uri $uri/ /index.html;` (SPA history fallback for `AC-50`), `/api/` proxy to `api:8000`, `client_max_body_size 12m;`, per-IP `limit_req_zone` (`api_general`, `api_auth`, `api_heavy`) + JSON `429`, security headers, and `/api/health` explicitly exempt from `limit_req`.
  - `docker-compose.yml`: validates `postgres` (`pgrouting/pgrouting:16-3.5-3.7`, `pg_isready`, `pg_data`), `api` (`alembic upgrade head` + `uvicorn`, `/api/health` check, `uploads_data:/data/uploads`), `worker` (`python -m app.workers.placeholder`, shared `uploads_data:/data/uploads`), and `nginx` (`${NGINX_PORT:-8080}:80`, depends on `api` healthy).
  - `.env.example`: verifies all 16 documented keys and `postgresql+psycopg://` driver prefix.
  - `.github/workflows/ci.yml`: verifies triggers, `permissions: contents: read`, and jobs `backend-lint-typecheck`, `backend-tests`, `frontend-checks`, `frontend-e2e`.

#### 2. Integration Tests (`backend/tests/integration/test_foundation.py`)

Executed via `testcontainers[postgres]` against `pgrouting/pgrouting:16-3.5-3.7` (native `linux/amd64`):

- **`test_alembic_0001_upgrade_schema_constraints_and_indexes`** — PASS:
  - Runs `alembic upgrade head`.
  - Confirms `postgis` and `pgrouting` extensions are installed and callable (`PostGIS_Version()`, `pgr_version()`).
  - Confirms `graph_metadata` seeded with `(1, 0)` and enforces singleton `CHECK (id = 1)`.
  - Confirms `nodes` (`geom`, nullable `ele`) and GiST indexes `ix_nodes_geom_geog` (geography) and `ix_nodes_geom`, plus live metric `ST_DWithin(geom::geography, ...)` query.
  - Confirms `edges` valid insert, indexes (`ix_edges_geom`, `uq_edges_unordered_endpoints`, `ix_edges_source`, `ix_edges_target`), and `IntegrityError` rejections for: self-loop (`source = target`), unordered duplicate (`(target, source)`), `length_m <= 0`, and `initial_difficulty` outside `1..3`.
  - Confirms `tracks` `MultiLineString` insert and `created_at` default.
  - Confirms `uploads` valid insert with `track_id` FK, `ix_uploads_status_lease` index, and `IntegrityError` rejections for invalid `status` and `overall_difficulty` outside `1..3`.
- **`test_alembic_0001_downgrade_base_and_clean_reupgrade`** — PASS:
  - Runs `alembic downgrade base`, confirms all 5 foundation tables and both `pgrouting` & `postgis` extensions are removed, then re-runs `alembic upgrade head` and confirms clean restoration of extensions, tables, and `graph_metadata (1, 0)`.
- **`test_live_fastapi_health_and_public_config_against_testcontainers`** — PASS:
  - Live `TestClient(create_app(...))` against migrated Testcontainers DB: `GET /api/health` -> `200 {"status": "ok", "database": "ok"}`, `GET /api/config/public` -> `200` with configured public fields and no DB URL leakage.
- **`test_live_fastapi_health_returns_503_against_unreachable_database`** — PASS:
  - Live `TestClient` against unreachable port returns `503 SERVICE_UNAVAILABLE` with `{"database": "unreachable"}`.

---

### Phase 2 Verification Details (Frontend & Docker Compose)

#### 1. Frontend Contract & Unit Tests (`frontend/`)
- **Contract checks — PASS:**
  - `frontend/package-lock.json` committed (`616,646` bytes).
  - `frontend/angular.json` uses `"outputPath": "dist/ontrack"` (emits `dist/ontrack/browser/index.html`).
  - `frontend/playwright.config.ts` defines all 3 required device profiles: `desktop-chrome` (`1280x800`), `mobile-android-chrome` (`Pixel 7` touch, `360x740`), and `mobile-ios-safari` (`iPhone 13` WebKit touch).
  - Verified none of the `T-013` directories (`app/core/`, `app/shared/map/`, `app/shared/ui/`, `assets/i18n/`) exist.
- **Expanded Unit Tests (`frontend/src/app/app.component.spec.ts`) — PASS (`4/4`):**
  - Creates root `AppComponent` shell.
  - Redirects `/` to `/login` and renders `OnTrack` heading + `/privacy-and-terms-of-use` link.
  - Renders `/privacy-and-terms-of-use` heading + `/login` back link.
  - Renders `Page not found!` on unknown wildcard route (`**`) + `/` return link.
- **Commands executed:**
  - `npm run lint` -> PASS (exit 0)
  - `npm run typecheck` -> PASS (exit 0)
  - `npm test` -> PASS (`Test Files 1 passed (1)`, `Tests 4 passed (4)`)
  - `CI=true NG_CLI_ANALYTICS=false npm run build` -> PASS (`dist/ontrack/browser/index.html` verified)

#### 2. Docker Compose Stack (`docker-compose.yml`)
- **`docker compose up -d --build && docker compose ps` — PASS (exit 0):**
  - `ontrackv2-postgres-1` (`pgrouting/pgrouting:16-3.5-3.7`): `Up (healthy)`
  - `ontrackv2-api-1`: `Up (healthy)` — executed `alembic upgrade head && exec uvicorn app.main:app` and passed built-in `/api/health` container healthcheck.
  - `ontrackv2-worker-1` (`python -m app.workers.placeholder`): `Up` (no crash loop).
  - `ontrackv2-nginx-1` (`nginx:1.27-alpine` with built Angular bundle): `Up`, listening on `0.0.0.0:8080->80/tcp`.
- **Live Nginx HTTP Probe (`http://localhost:8080`) & `docker compose down -v` — BLOCKED (Approval Timeout):**
  - Unsandboxed command timed out waiting 60s for user approval and was not retried per permission policy.
  - Exact manual/retry verification commands once approved:
    1. `curl -i http://localhost:8080/` (`200` Angular `index.html`)
    2. `curl -i http://localhost:8080/privacy-and-terms-of-use` (`200` Angular `index.html`, `AC-50`)
    3. `curl -i http://localhost:8080/api/health` (`200 {"status":"ok","database":"ok"}`, `AC-48`)
    4. `curl -i http://localhost:8080/api/config/public` (`200` non-secret public config JSON)
    5. `docker compose down -v`

---

### Acceptance Criteria Coverage (Batch 1)

| AC | Scope Verified | Status |
|---|---|---|
| `AC-48` | Backend `GET /api/health` (`200` healthy / `503` DB unreachable), Nginx `/api/health` rate-limit exemption, `GET /api/config/public`, and Docker Compose `api` container `/api/health` healthcheck | Backend & Container **PASS** (external Nginx HTTP probe pending user approval; frontend banner pending `T-013`+) |
| `AC-50` | Nginx `try_files $uri $uri/ /index.html;` verified in `nginx/nginx.conf`, Angular `/privacy-and-terms-of-use` route verified in Vitest, Playwright E2E smoke test authored | Config & Unit **PASS** (live Nginx reload check pending user approval) |
| `AC-52` | Playwright Desktop Chrome (`1280x800`), emulated Android Chrome (`360x740` touch), and emulated iOS Safari (`iPhone 13` WebKit touch) configured in `frontend/playwright.config.ts` and `.github/workflows/ci.yml` | Config & CI **PASS** |

### Post-Fix Security & Review Regression Verification (`#25`, `#26`, `#28`)

Added 22 new unit test assertions across `backend/tests/unit/` (bringing unit suite from 40 to **62 passed**):
- **`test_config.py`:** Verifies `app_env="production"` rejects default dev `DATABASE_URL`, invalid SQLAlchemy URLs, missing/empty passwords, known dev passwords (`ontrack`, `ONTRACK`, `postgres`, `password`, `changeme`), and malformed `support_email` values (`@`, `a@b`, `@ontrack.example`, `support@`, leading/trailing dot domains, embedded whitespace), and normalizes/strips whitespace on valid `support_email`.
- **`test_errors.py`:** Verifies HTTP `405 Method Not Allowed` preserves the `Allow` response header (`POST`).
- **`test_health_unit.py`:** Verifies `create_app` disables `/docs`, `/redoc`, and `/openapi.json` (`404 NOT_FOUND`) when `app_env == "production"`, while keeping them enabled in non-production environments.
- **`test_infra_config.py`:** Verifies unprivileged Nginx (`nginxinc/nginx-unprivileged:1.27-alpine`, `USER nginx`, `EXPOSE 8080`, `listen 8080;`, `pid /tmp/nginx.pid;`, Compose port `${NGINX_PORT:-8080}:8080`), edge `X-Forwarded-For $remote_addr` (no `$proxy_add_x_forwarded_for`), trailing-slash + `network/edges/[^/]+/rating` rate-limit regexes, root `.dockerignore` & `backend/.dockerignore`, CI `persist-credentials: false` on all 4 `actions/checkout@v4` steps, and removal of `overflow-x: clip` from `frontend/src/styles.scss`.
- **Alembic CLI:** `python -W error::DeprecationWarning -m alembic heads` exited 0 (`0001_poc_foundation (head)`) with zero deprecation warnings.

### Remaining Non-Blocking Notes

- `testcontainers.postgres` logs a deprecation warning recommending `testcontainers.community.postgres` in newer 4.x releases.
- Zero blocking bugs found; escalation strikes used: `0/2`.

---

## Batch 2: Core Geospatial & Routing POCs (`T-003` & `T-004`)

**QA Engineer:** `qa-engineer`  
**Final Verified Commit:** `11f1c1a` (`11f1c1a0ae6336f3a739b87edb2910bc2c6c8ac7`)  
**Sign-Offs:**
- **Security Audit (`security-auditor`, `#26`):** **SECURITY_APPROVED**
- **Code Review (`code-reviewer`, `#27`, `#33`):** **APPROVED**

### Summary

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint (`T-003` + `T-004`) | `PYTHONPATH=. backend/.venv/bin/ruff check app tests/poc/test_routing_poc.py tests/poc/test_snapping_poc.py` | **PASS** | `All checks passed!` |
| Backend Typecheck (`strict=true`) | `PYTHONPATH=. backend/.venv/bin/mypy app tests/poc/test_routing_poc.py tests/poc/test_snapping_poc.py` | **PASS** | `Success: no issues found in 29 source files` |
| Full Unit & Regression Suite | `PYTHONPATH=. backend/.venv/bin/pytest -v -m "not integration"` | **PASS** | **`117 passed, 16 deselected in 18.28s`** (`17` T-004 unit + `38` T-003 unit + `62` Batch 1 regression) |
| PostGIS/pgRouting Testcontainers Suite (`T-003` + `T-004`) | `PYTHONPATH=. backend/.venv/bin/pytest -v -m integration tests/poc/test_routing_poc.py tests/poc/test_snapping_poc.py` | **PASS** | **`12 passed, 55 deselected in 35.70s`** against live `pgrouting/pgrouting:16-3.5-3.7` (all `7` T-004 + all `5` T-003 integration tests passed) |
| T-003 Synthetic Benchmark CLI | `PYTHONPATH=. backend/.venv/bin/python -m app.domain.geo.cli --input tests/fixtures/geo --in-memory --labels-json tests/fixtures/geo/labels.json --pairs "5:5,10:10,20:20,20:10,30:20"` | **PASS** | All 15 Israel fixtures (incl. 5,000-pt stress track, 5,409 raw pts) across all 5 threshold pairs; p95 latency `9.62–34.66 ms` (`<< 30,000 ms` target) |
| Security Audit & Code Review | `security-auditor` (`#26`) & `code-reviewer` (`#27`, `#33`) | **PASS** | **SECURITY_APPROVED** & **APPROVED** after remediating all security findings (`#16`) and both `dev-routing` strikes (`#27`, `#29`) |

---

### Batch 2 — T-003 Verification (POC 1: Node Snapping, Point Reduction & Geometry Quality)

#### 1. Independent Audit, Security Hardening & QA Tests (`backend/tests/poc/test_snapping_poc.py`)
- Verified zero file overlap with `T-004` (`backend/app/domain/geo/`, `backend/tests/poc/test_snapping_poc.py`, `backend/tests/fixtures/geo/`, no `backend/tests/poc/__init__.py`) and zero edits to shared files (`pyproject.toml`, `0001_poc_foundation.py`, `conftest.py`).
- Audited `snapping.py` lock order (`pg_advisory_xact_lock(0x4F4E545241434B)` → `nodes` (`ST_DWithin(geom::geography, ...)` + `ORDER BY ST_Distance(...), id ASC`, seeing same-tx inserts) → `edges` (`ST_MakeLine` + `ST_Length(geom::geography)`, unordered reuse via `ON CONFLICT (LEAST(source,target), GREATEST(source,target)) DO NOTHING` preserving `geom`/`length_m`/`initial_difficulty`, no self-loops, no cross-segment bridging) → `tracks` (`ON CONFLICT (id) DO NOTHING`) → `graph_metadata(revision)` strictly last), savepoint rollback on `DEGENERATE_GEOMETRY`, and `defusedxml` XXE/billion-laughs protection.
- Hardened file ingestion and CLI error handling (`#26`): `parse_track_path()` rejects symlinks, enforces `is_relative_to(root_dir)`, validates file extensions, and checks `stat().st_size <= max_upload_mb` prior to `read_bytes()` (Medium #4); `app/domain/geo/cli.py` prefers the `DATABASE_URL` env var over CLI args and redacts embedded DSN credentials via `sanitize_error_message()` on `stderr` (Low #5).
- **Verified suite totals: `38` unit tests PASS + `5` live PostGIS integration tests PASS**, including QA additions:
  - `test_qa_ac64_exact_radius_boundary_and_nearest_beats_lower_id`: verifies exact radius boundary (`dist == radius` snaps, `dist == radius + 0.5m` does not) and that a closer higher-`id` node (5 m) beats a farther lower-`id` node (15 m) inside radius.
  - `test_qa_ac94_fingerprint_order_and_6dp_precision_boundaries`: verifies reversed point order changes `normalized_fingerprint` and 6-decimal rounding boundaries (`32.6000001` vs `32.6000004` equal; `32.6010010` distinct).
  - `test_qa_ac53_gpx_only_mode_kml_limits_and_mixed_degenerate_segment`: verifies `allowed_formats=frozenset({"gpx"})` rejects KML (`UNSUPPORTED_FORMAT`), KML point limit raises `TOO_MANY_POINTS`, and GPX with one 1-point degenerate `<trkseg>` alongside a valid `<trkseg>` retains the valid segment.
  - `test_integration_qa_ac64_nearest_vs_id_boundary_kml_and_duplicate_track` (`@pytest.mark.integration`): verified live against PostGIS — nearest-beats-lower-id, 19.5 m inside vs 21.0 m outside 20 m radius, KML Israel lat/lon bounds in PostGIS, and duplicate track `ON CONFLICT DO NOTHING` + 100% edge reuse.

#### 2. Synthetic Snapping Benchmark Metrics (`AC-65`, `AC-96`, 15 Israel Fixtures, 5,409 Raw Points)

Executed via `python -m app.domain.geo.cli --input tests/fixtures/geo --in-memory --labels-json tests/fixtures/geo/labels.json --pairs "5:5,10:10,20:20,20:10,30:20"` (and verified end-to-end against live PostGIS in `test_snapping_poc.py`):

| Pair (`red/snap` m) | Raw Pts | Reduced Pts | Final Nodes | Final Edges | Max Spacing (m) | P95 Spacing (m) | Max Dev (m) | P95 Dev (m) | False Joins | Missed Joins | Redundant Edges | Route Quality | P95 Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `5/5` | 5,409 | 5,277 | 5,253 | 5,247 | 100.1 | 8.1 | 5.0 | 0.0 | 1 | 0 | 0 | 1.000 | 34.66 |
| `10/10` | 5,409 | 2,732 | 2,705 | 2,699 | 100.1 | 16.1 | 8.0 | 0.1 | 1 | 0 | 0 | 0.999 | 13.51 |
| `20/20` | 5,409 | 1,850 | 1,806 | 1,799 | 100.1 | 25.1 | 18.7 | 0.1 | 14 | 0 | 0 | 1.000 | 10.37 |
| `20/10` | 5,409 | 1,850 | 1,825 | 1,817 | 100.1 | 25.1 | 14.2 | 0.1 | 1 | 0 | 0 | 0.999 | 12.56 |
| `30/20` | 5,409 | 1,393 | 1,362 | 1,353 | 100.1 | 39.9 | 18.8 | 0.2 | 8 | 0 | 0 | 0.998 | 9.62 |

*Key Trade-off Finding (`AC-65` / `AC-96`):* At `20/20 m`, parallel trails spaced 15 m apart merge (`FJ=14`), whereas decoupling reduction and snap radius (`20/10 m`) cuts node/edge count by ~66% while reducing false joins back down to `FJ=1` (overpass/underpass crossing only, which is expected without 3D/z-level snapping).

#### 3. Acceptance Criteria Coverage (`T-003`)

| AC | Scope Verified | Status |
|---|---|---|
| `AC-44` | GPX + KML (`LineString` & `gx:Track`) Israel axis order (`lat ~32.6, lon ~35.0`), endpoint preservation across `5/10/20/30 m`, `.twl` and corrupt files skipped in batch scan without aborting | **PASS** (Unit + Live PostGIS) |
| `AC-53` | Empty, malformed XML, XXE, billion-laughs, `.txt`, `.twl`, 1-pt, identical 2-pt, out-of-range lat/lon, pre-read symlink/size & point limits, `allowed_formats={'gpx'}`, stateless recovery | **PASS** (Unit) |
| `AC-54` | 2 km multi-segment `<trkseg>` gap & multi-`<trk>` separation preserved with 0 bridging edges | **PASS** (Unit + Live PostGIS) |
| `AC-64` | Inside/on/outside radius, nearest beats lower-id, equidistant `id ASC` tie-break, same-tx visibility, reverse edge reuse preserving `initial_difficulty`, self-loop skip, atomic rollback on degenerate geometry | **PASS** (Unit + Live PostGIS) |
| `AC-65` | `(5,5), (10,10), (20,20), (20,10), (30,20)` m across 15 labeled fixtures (sparse, dense, switchbacks, parallel, overpass, reverse, no-ele, multi-segment, 5,000-pt); metrics & trade-offs recorded | **PASS** (Synthetic In-Memory + Live PostGIS) |
| `AC-94` | Raw `file_sha256` vs canonical 6-decimal `normalized_fingerprint` (`-0.0 -> 0.0`, ignores metadata/ele/namespaces/whitespace, sensitive to order, 6dp boundary, and segment splits) | **PASS** (Unit) |
| `AC-96` | Full synthetic benchmark table + reusable `python -m app.domain.geo.cli` ready for `T-028` real legacy archive | **PASS** (Synthetic Phase 1 + Live PostGIS; real archive in `T-028`) |

---

### Batch 2 — T-004 Verification (POC 2: Exact Full-Graph pgRouting & RoutingProvider Benchmark)

#### 1. Independent Audit, Security Hardening & QA Tests (`backend/tests/poc/test_routing_poc.py`)
- Verified zero file overlap with `T-003` (`backend/app/integrations/routing/`, `backend/tests/poc/test_routing_poc.py`, no `backend/tests/poc/__init__.py`) and zero edits to shared files.
- Audited `graph_router.py`:
  - `NEAREST_NODE_SQL` uses explicit `CAST(... AS double precision)` on `:lng`, `:lat`, `:radius_m` with `ST_DWithin(n.geom::geography, ...)` and KNN `ORDER BY n.geom::geography <-> ... ASC, n.id ASC`. Live Testcontainers `EXPLAIN` verified `ix_nodes_geom_geog` index eligibility across `1x`/`5x`/`10x` scales plus unconstrained natural index selection on a spatially realistic `10x` grid (`40x40`, `step_deg=0.005`).
  - `build_shortest_path_sql` generates exact full-graph `pgr_dijkstra` / `pgr_bdDijkstra` with `directed := false`, `length_m::double precision` (`distance`) or `1.0::double precision` (`hops`), zero bounding-box predicates (`AC-78`), zero difficulty in inner cost/`WHERE` (`AC-30`), and `ST_Reverse(e.geom)` when `p.node = e.target`.
  - `calculate_leg` runs all DB reads in a single short `REPEATABLE READ READ ONLY` transaction and releases the DB connection **before** any external HTTP call (`AC-62`), handles all 5 hybrid branches (`connected`, `entry_equals_exit`, `disconnected`, `no_entry_fallback`, `entry_no_exit_fallback`), verifies section continuity, and returns zero partial route on provider or continuity error (`AC-29`).
- Audited `providers.py`, `models.py` & `cli.py`:
  - Bounded timeouts, exponential-backoff retries ONLY on transient `5xx` / `TimeoutException` / `TransportError`, non-retryable `429`/`401`/`403`/`400`, zero API key exposure in `__repr__`, logs, exception messages, or `__context__`.
  - Security remediations verified (`#26`): `_HttpxQuerySecretRedactingFilter` on `httpx`/`httpcore` loggers redacts query secrets (`key=`, `api_key=`, `token=`) at `INFO` and all log levels, and `_send_with_retries()` wraps `(httpx.HTTPError, httpx.InvalidURL)` into sanitized `RoutingProviderError` with `__context__ = None` / `from None` (High #1); strict `validate_routing_profile()` (`^[a-z0-9][a-z0-9_-]{0,63}$`) enforced across providers, config, and CLI (High #2); `validate_provider_base_url()` enforces `https` (localhost opt-in via `allow_insecure_http=True`), rejects embedded credentials/query/fragment/empty host, and explicitly sets `follow_redirects=False` (Medium #3).
  - GraphHopper profile mapping (`driving-car -> car`, `cycling-mountain -> mtb`) and CLI external snap-gap telemetry verified.
- **Verified suite totals: `17` unit tests PASS + `7` live PostGIS/pgRouting integration tests PASS**, including QA & cross-POC additions:
  - `test_qa_ors_and_graphhopper_error_classification_retry_exhaustion_and_redaction` & `test_security_httpx_info_logging_and_decoding_error_redaction`: verify error classification, retry exhaustion + backoff, `INFO`-level query-secret redaction, and `DecodingError`/`TooManyRedirects` wrapping with `exc.__context__ is None`.
  - `test_qa_calculate_leg_continuity_and_mid_faults_across_branches`: verifies `RouteContinuityError` rejection and `AC-29` mid-calculation provider failures with zero partial route.
  - `test_integration_qa_ac25_exit_far_hops_vs_distance_and_ac30_all_modes` (`@pytest.mark.integration`): verified live — asymmetric `CLOSE` entry + `FAR` exit (`AC-25`), `distance` vs `hops` divergence, and `AC-30` difficulty neutrality across all 4 `(algorithm, cost_mode)` combinations.
  - `test_integration_qa_cross_poc_snapping_to_routing_end_to_end` (`@pytest.mark.integration`): verified live — ingests forward + reverse Israel GPX tracks via `T-003` (`ingest_track_transaction`) and immediately routes in reverse via `T-004` (`calculate_leg`), verifying schema interoperability, `ST_Reverse` orientation, preserved `display_level=2`, and `0.0 m` continuity gaps.

#### 2. Key POC 2 Architecture Finding (`#29`, `ARCH §4.7` / `§9` — Exact Algorithm Selection)

During live Testcontainers execution against `pgrouting/pgrouting:16-3.5-3.7`, cross-checking `pgr_dijkstra` and `pgr_bdDijkstra` against an independent exact Python Dijkstra oracle (`compute_reference_shortest_path_costs()` / `compare_algorithm_parity()` over identical `edges` weights) uncovered a concrete upstream pgRouting 3.7 behavior:

- **`pgr_dijkstra` is strictly bit-exact:** **`suboptimal_pairs == 0`** (`rel=1e-9, abs=1e-9`) across all `30` benchmark pairs (`1x`/`5x`/`10x` × `distance`/`hops`) relative to the independent Python Dijkstra oracle.
- **`pgr_bdDijkstra` (pgRouting 3.7) early-termination suboptimality quirk:** On near-symmetric undirected grids (`1x` `10x10` Pair 1, `node 9 -> node 90`), `pgr_bdDijkstra` terminated early with a `+0.024 m` (`+0.023987 m`) suboptimal path (`3272.9829 m` vs. exact optimum `3272.9589 m` produced by both `pgr_dijkstra` and the independent reference solver).
- **Production Baseline Recommendation (`T-007` / `T-016`):** Retain **`pgr_dijkstra`** as the exact production baseline for full-graph routing; do **not** replace it with pgRouting 3.7 `pgr_bdDijkstra` where strict global optimality is required.

#### 3. Acceptance Criteria Coverage (`T-004`)

| AC | Scope Verified | Status |
|---|---|---|
| `AC-24` | Connected hybrid leg (access + network + exit), reversed edge orientation, segment difficulty & elevation propagation, continuity `<= tolerance` | **PASS** (Unit + Live PostGIS/pgRouting) |
| `AC-25` | `CLOSE` → `FAR` expansion on both entry and exit sides + deterministic `id ASC` tie-breaking + `ix_nodes_geom_geog` planner verification | **PASS** (Unit + Live PostGIS) |
| `AC-26` | No entry within `FAR` → full external `cycling-mountain` fallback Start→Finish | **PASS** (Unit + Live PostGIS) |
| `AC-27` | Entry found, no exit within `FAR` → continuous Start→Entry driving access + Entry→Finish fallback | **PASS** (Unit + Live PostGIS) |
| `AC-28` | Disconnected components → continuous Start→Entry + `driving-car` connector + Exit→Finish | **PASS** (Unit + Live PostGIS) |
| `AC-29` | Provider `429`/`503`/timeout/empty-geometry/continuity-gap raises structured error with zero partial route; `429` never retried; secrets never leaked (including `httpx` `INFO` logs) | **PASS** (Unit + Live PostGIS) |
| `AC-30` | Difficulty never in inner pgRouting SQL cost or `WHERE`; changing difficulty `1 -> 3` keeps identical path across `distance`/`hops` and `pgr_dijkstra`/`pgr_bdDijkstra` | **PASS** (Unit SQL Audit + Live PostGIS/pgRouting) |
| `AC-62` | Single `REPEATABLE READ READ ONLY` tx closed before external HTTP calls; live concurrent write/rollback snapshot-isolation + `EXPLAIN (ANALYZE, BUFFERS)` / p50 / p95 scaling benchmark (`1x`/`5x`/`10x`) | **PASS** (Unit + Live PostGIS/pgRouting) |
| `AC-78` | Zero bbox pruning in SQL; deterministic optimal-detour-outside-bbox fixture (`seed_outside_bbox_fixture`) tested under `distance` & `hops` and both algorithms | **PASS** (Unit SQL Audit + Live PostGIS/pgRouting) |

#### 4. Live PostGIS/pgRouting Integration Reproduction Command

```bash
cd backend && PYTHONPATH=. .venv/bin/pytest -v -m integration tests/poc/test_routing_poc.py tests/poc/test_snapping_poc.py
```

Verified result at commit `11f1c1a`: **`12 passed, 55 deselected in 35.70s`** against `pgrouting/pgrouting:16-3.5-3.7`.

---

### Batch 2 Security Review, Defect & Escalation Summary

- **Security Re-Audit (`security-auditor`, `#26`):** **SECURITY_APPROVED**. All 5 findings from `#16` remediated and regression-tested:
  - High #1: `httpx`/`httpcore` `INFO` query-secret redaction filter + uncaught `(httpx.HTTPError, httpx.InvalidURL)` wrapping with `__context__ = None`.
  - High #2: Strict `validate_routing_profile()` (`^[a-z0-9][a-z0-9_-]{0,63}$`) across providers, config, and CLI.
  - Medium #3: `validate_provider_base_url()` enforcing `https` (localhost opt-in only) + `follow_redirects=False`.
  - Medium #4: Pre-read symlink, root-containment, extension, and size checks in `parse_track_path()`.
  - Low #5: `DATABASE_URL` env fallback & DSN credential redaction in `app/domain/geo/cli.py`.
  - *Non-blocking future hardening notes (`#26`):* Commit a hash-pinned Python lockfile before production release, and keep `httpcore` logging at `>= WARNING` in production.
- **Code Review (`code-reviewer`, `#27`, `#33`):** **APPROVED** with zero blocking findings.
- **Escalation / Strikes Log:**
  - `dev-snapping`: **`0/2`** strikes.
  - `dev-routing`: **`2/2`** strikes resolved (Strike 1: `ix_nodes_geom_geog` planner verification via explicit `CAST` & realistic `10x` grid; Strike 2: mathematical proof of pgRouting 3.7 `pgr_bdDijkstra` early-termination quirk & independent Python Dijkstra reference oracle verifying `pgr_dijkstra` bit-exactness across all 30 pairs).
  - Debugger escalations required: **`0`**.

---

## Batch 3 / Phase 1 POC Review & Technical Lock (`T-005`, `T-006`, `T-007`)

**QA Engineer:** `qa-engineer`  
**Sign-Offs (`T-005` & `T-006`, merged at `df525d1`):**
- **Code Review (`code-reviewer`, `#18`):** **APPROVE** (zero blocking issues)
- **Security Audit (`security-auditor`, `#19`):** **SECURITY_PASS** (zero high/critical vulnerabilities)
**Config Lock Commit (`T-007`):** `fc656c7` (`backend/app/core/config.py`)

### 1. Measured Host Hardware, Software & Synthetic Database Environment (`ARCH §9` L694)

| Dimension | Measured Value |
|---|---|
| Host OS & Kernel | `macOS 13.7.8` (Build `22H730`), Darwin `22.6.0`, `x86_64` |
| Host CPU | `Intel(R) Core(TM) i5-7360U CPU @ 2.30GHz` (`4` logical cores) |
| Host RAM | `16 GiB` (`17,179,869,184` bytes) |
| Container Image | `pgrouting/pgrouting:16-3.5-3.7` (`x86_64-pc-linux-gnu`) |
| PostgreSQL | `PostgreSQL 16.9 (Debian 16.9-1.pgdg110+1)` |
| PostGIS | `3.5 USE_GEOS=1 USE_PROJ=1 USE_STATS=1` |
| pgRouting | `3.7.3` |
| Python Runtime | `3.11.4` (`Clang 13.0.0`) |
| Backend Packages | `SQLAlchemy 2.1.9`, `psycopg 3.3.9`, `psycopg_pool 3.3.3`, `procrastinate 3.12.0`, `pydantic 2.14.4`, `alembic 1.20.1`, `pytest 8.4.2`, `ruff 0.17.6`, `mypy 1.20.2` (`strict=true`) |
| Synthetic DB Sizes (`pg_database_size`) | `1x` (`20×20`, `400` nodes / `760` edges): `16.32 MB` (`nodes` `136.0 KB`, `edges` `296.0 KB`); `5x` (`45×45`, `2,025` nodes / `3,960` edges): `17.52 MB` (`nodes` `504.0 KB`, `edges` `1,064.0 KB`); `10x` (`64×64`, `4,096` nodes / `8,064` edges): `18.98 MB` (`nodes` `960.0 KB`, `edges` `1,984.0 KB`) |

---

### 2. Consolidated Phase 1 POC Review & Technical Decisions

#### 2.1 `T-003` — Snapping & Geometry Quality Synthesis (Synthetic Gate)
- **Measured Metrics:** Consolidated from the Batch 2 5-pair synthetic benchmark above (`15` Israel fixtures, `5,409` raw points; `5/5`, `10/10`, `20/20`, `20/10`, `30/20` m; p95 latency `9.62–34.66 ms`, well below the `30,000 ms` target).
- **Synthetic Lock Decision:** Retain `DEFAULT_POINT_SIMPLIFICATION_DISTANCE_M = 20.0` and `DEFAULT_NODE_SNAP_RADIUS_M = 20.0` (`MAX_UPLOAD_POINTS = 50_000`) as the synthetic Phase 1 baseline defaults in `backend/app/core/config.py`.
- **Action Flagged for `T-028` (Real Archive Gate):** Nominate decoupled **`20/10 m`** (`point_simplification_distance_m=20.0`, `node_snap_radius_m=10.0`) as the primary candidate for real legacy Israel GPX/KML calibration in `T-028`, since `20/10 m` achieved ~66% node/edge reduction while cutting synthetic false joins from `FJ = 14` (`20/20 m`) down to `FJ = 1` (overpass/underpass crossing only).

#### 2.2 `T-004` — Exact Full-Graph pgRouting Benchmark & Algorithm Lock
Executed live against `pgrouting/pgrouting:16-3.5-3.7` across `DEFAULT_SCALE_SPECS` (`1x`, `5x`, `10x`, `5` deterministic pairs × `3` iterations = `15` measured samples per `(scale, algorithm, cost_mode)` cell), audited against the independent exact Python Dijkstra reference oracle (`compute_reference_shortest_path_costs()`):

| Scale (`Grid`) | Nodes / Edges | Algorithm | Cost Mode | Min (ms) | P50 (ms) | P95 (ms) | Max (ms) | Exact vs. Oracle | Suboptimal Pairs | Max Abs Delta |
|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| `1x` (`20×20`) | `400 / 760` | **`pgr_dijkstra`** | `distance` | `2.36` | **`3.35`** | **`5.11`** | `6.59` | **`5 / 5`** | **`0`** | `0.000000` |
| `1x` (`20×20`) | `400 / 760` | `pgr_bdDijkstra` | `distance` | `2.56` | `3.48` | `5.61` | `7.16` | `3 / 5` | `2` | `16.756012 m` |
| `1x` (`20×20`) | `400 / 760` | **`pgr_dijkstra`** | `hops` | `2.50` | **`4.04`** | **`7.28`** | `8.51` | **`5 / 5`** | **`0`** | `0.000000` |
| `1x` (`20×20`) | `400 / 760` | `pgr_bdDijkstra` | `hops` | `2.40` | `3.34` | `4.38` | `5.17` | `5 / 5` | `0` | `0.000000` |
| `5x` (`45×45`) | `2,025 / 3,960` | **`pgr_dijkstra`** | `distance` | `7.49` | **`11.58`** | **`14.87`** | `15.87` | **`5 / 5`** | **`0`** | `0.000000` |
| `5x` (`45×45`) | `2,025 / 3,960` | `pgr_bdDijkstra` | `distance` | `8.82` | `12.21` | `57.72` | `157.46` | `4 / 5` | `1` | `0.342865 m` |
| `5x` (`45×45`) | `2,025 / 3,960` | **`pgr_dijkstra`** | `hops` | `7.63` | **`11.02`** | **`16.13`** | `22.15` | **`5 / 5`** | **`0`** | `0.000000` |
| `5x` (`45×45`) | `2,025 / 3,960` | `pgr_bdDijkstra` | `hops` | `6.77` | `10.23` | `13.00` | `13.43` | `5 / 5` | `0` | `0.000000` |
| `10x` (`64×64`) | `4,096 / 8,064` | **`pgr_dijkstra`** | `distance` | `11.86` | **`13.93`** | **`19.83`** | `26.05` | **`5 / 5`** | **`0`** | `0.000000` |
| `10x` (`64×64`) | `4,096 / 8,064` | `pgr_bdDijkstra` | `distance` | `11.08` | `13.15` | `16.15` | `17.29` | `3 / 5` | `2` | `0.263885 m` |
| `10x` (`64×64`) | `4,096 / 8,064` | **`pgr_dijkstra`** | `hops` | `10.41` | **`12.13`** | **`13.07`** | `13.15` | **`5 / 5`** | **`0`** | `0.000000` |
| `10x` (`64×64`) | `4,096 / 8,064` | `pgr_bdDijkstra` | `hops` | `10.26` | `12.64` | `16.23` | `18.70` | `5 / 5` | `0` | `0.000000` |

- **Concurrent Reads During Active Writes (`AC-62`, `10x` scale, `pgr_dijkstra` / `distance`):**
  - `19` `REPEATABLE READ READ ONLY` reads executed concurrently against `5` committed multi-statement batches + `5` rolled-back batches (`10` nodes / `9` edges per batch, `40 ms` mid-tx hold).
  - **`reader_errors = 0`**, **`partial_snapshot_violations = 0`**, observed consistent graph revisions `[1, 3, 5, 7, 9]`.
  - Measured concurrent read latency: **min `17.60 ms`**, **p50 `22.86 ms`**, **p95 `34.86 ms`**, **max `60.67 ms`** (`<< 2,000 ms` target).
- **Outside-BBox Exact Detour (`AC-78`):**
  - `seed_outside_bbox_fixture` verified exact optimal detour outside the Start/Finish bounding box under `pgr_dijkstra`: `distance` returned edges `[1, 2]` (`3257.02 m`, `matches_detour=True`); `hops` returned edges `[1, 2]` (`2.0` hops, `matches_detour=True`).
- **`EXPLAIN (ANALYZE, BUFFERS)` Planner Evidence:**
  - **Nearest-node lookup (`NEAREST_NODE_SQL`, `radius_m = 2000.0`, unconstrained planner after `ANALYZE`):**
    - `1x`: `Index Scan using ix_nodes_geom_geog on nodes n` (`Buffers: shared hit=15`, Planning `0.401 ms`, Execution **`0.738 ms`**).
    - `5x`: `Bitmap Heap Scan on nodes n` -> `Bitmap Index Scan on ix_nodes_geom_geog` (`Buffers: shared hit=14`, Planning `0.375 ms`, Execution **`2.800 ms`**).
    - `10x`: `Bitmap Heap Scan on nodes n` -> `Bitmap Index Scan on ix_nodes_geom_geog` (`Buffers: shared hit=15`, Planning `0.418 ms`, Execution **`0.664 ms`**).
  - **Exact full-graph `10x` `pgr_dijkstra` (`64×64`, `8,064` edges, `127`-edge path):**
    - `distance`: `Function Scan on pgr_dijkstra` (`actual time=7.068..7.074 ms`, `shared hit=108`) + `Hash Left/Right Join` onto `edges`/`nodes` -> total `Buffers: shared hit=294`, Planning `0.405 ms`, Execution **`11.727 ms`**.
    - `hops`: `Function Scan on pgr_dijkstra` (`actual time=4.872..4.880 ms`, `shared hit=108`) -> total `Buffers: shared hit=294`, Planning `0.460 ms`, Execution **`9.209 ms`**.
- **Algorithm & Provider Lock Decision:**
  - **Locked:** `ROUTING_ALGORITHM = "pgr_dijkstra"` (strictly bit-exact across all `30/30` `(scale, cost_mode, pair)` checks, while pgRouting `3.7.3` `pgr_bdDijkstra` exhibited suboptimal distance paths at `1x` `+16.756 m`, `5x` `+0.343 m`, `10x` `+0.264 m`, plus the Batch 2 `10×10` `+0.024 m` quirk).
  - **Locked Defaults:** `ROUTING_COST_MODE = "distance"` (with `"hops"` supported for comparison), `ROUTING_CLOSE_RADIUS_M = 2000.0`, `ROUTING_FAR_RADIUS_M = 10_000.0`, `ROUTING_FALLBACK_PROFILE = "cycling-mountain"`, `ROUTING_CONTINUITY_TOLERANCE_M = 150.0`, `ROUTING_PROVIDER_TIMEOUT_S = 10.0`, `ROUTING_PROVIDER_MAX_RETRIES = 2`.
  - **Deferred to `T-028`:** Live OpenRouteService vs. GraphHopper comparison on real Israeli routes (requires human-supplied API keys).

#### 2.3 `T-005` — Queue POC (`Procrastinate 3.12.0` + Universal Fencing)
- **Verification Suite (`backend/tests/poc/test_queue_poc.py`, merged at `df525d1`):**
  - Unit tests (`pytest -m "not integration" tests/poc/test_queue_poc.py`): **`37 passed in 0.99s`** (`QueuePocConfig`, `to_psycopg_dsn`, `evaluate_queue_poc`, `LeaseHeartbeatRunner`, `CREDIT_BEARING_STATUSES`).
  - Testcontainers integration (`pytest -m integration tests/poc/test_queue_poc.py -s` on `pgrouting/pgrouting:16-3.5-3.7`): **`9 passed in 25.55s`**:
    - `AC-58`: Same-connection SQLAlchemy 2 + `psycopg` v3 deferral into Procrastinate 3 (`pg_current_xact_id()` parity, concurrent-session uncommitted isolation, immediate provisional credit on commit).
    - `AC-59`: Post-enqueue fault rolls back `uploads` (`DRAFT` preserved), `procrastinate_jobs`, and `poc_idempotency_records` atomically, followed by clean retry.
    - `AC-60(a)`: Idempotent confirm replay returns original job ID with zero duplicates; mismatched difficulty or upload ID raises `IdempotencyConflictError`.
    - `AC-60(b)`: Double delivery (both post-`ACTIVE` and mid-`PROCESSING`) creates zero duplicate `tracks` rows and bumps `graph_metadata.revision` at most once.
    - `AC-63` & `AC-79(a)`: Real subprocess worker (`python -m app.workers.queue_poc`) killed via `SIGKILL` mid-`PROCESSING` -> zero partial graph writes, Procrastinate `get_stalled_jobs(seconds_since_heartbeat=...)` & `retry_stalled_procrastinate_jobs` detect/retry dead job, reconciler moves `PROCESSING -> RETRY` + re-enqueues, recovery worker completes `ACTIVE` on attempt 2 with zero duplicates; technical exhaustion moves to `TECHNICAL_FAILED` retaining provisional credit.
    - `AC-79(b)`: Healthy long-running subprocess job (`hold=3.2s > lease=1.6s`, `heartbeat=0.35s`) renews `last_heartbeat_at`/`lease_expires_at` and is NOT reclaimed by reconciler (`skipped_healthy_processing=1`) or Procrastinate `get_stalled_jobs` (`[]`), completing `ACTIVE` on attempt 1.
    - `AC-80`: Stale `active_attempt_id` is fenced out (`rowcount == 0`, clean rollback) across all 4 transitions (`ACTIVE`, `REJECTED`, `RETRY`, `TECHNICAL_FAILED`) plus `renew_attempt_lease`, both during active takeover and post-`ACTIVE`.
    - Orphan recovery & retention: Reconciler recovers aged `PENDING`/`RETRY` orphans (respecting `pending_grace_s`, idempotent on re-run); `purge_old_procrastinate_jobs(retention_days=14)` deletes finished jobs older than 14 days while preserving recent ones.
  - Lint & Typecheck: `ruff check app/workers/queue_poc.py tests/poc/test_queue_poc.py` -> `All checks passed!`; `mypy app/workers/queue_poc.py tests/poc/test_queue_poc.py` -> `Success: no issues found in 2 source files`.
- **Measured Timings & Architectural Go/No-Go Verdict:**
  - **Verdict:** **`GO_PROCRASTINATE`** (all 9 POC rubric criteria verified).
  - **Same-tx confirm + enqueue latency (`5` samples):** `[10.11, 10.71, 8.58, 8.67, 10.38] ms` -> **p50 = `10.11 ms`**, **max = `10.71 ms`**.
- **Defect Caught & Resolved During QA (`1/2` Strikes):**
  - Strike 1 (`#13`): `mark_upload_retry(..., enqueue_retry_job=True)` raised unhandled `procrastinate.exceptions.AlreadyEnqueued` when a `todo` job already existed for `queueing_lock = 'upload:<id>'`, aborting the `PROCESSING -> RETRY` transaction. Fixed by `dev-queue` in `a31f84d` (`#14`) using `contextlib.suppress(AlreadyEnqueued)` around `session.begin_nested()`, verified green on full Testcontainers re-run.
- **Locked Queue/Worker Defaults (`backend/app/core/config.py`) & `T-008` Schema Contract:**
  - Locked defaults: `QUEUE_BACKEND = "procrastinate"`, `WORKER_LEASE_DURATION_S = 120`, `WORKER_HEARTBEAT_INTERVAL_S = 30` (enforced `heartbeat * 2 <= lease`), `WORKER_RECONCILE_INTERVAL_S = 60`, `WORKER_MAX_ATTEMPTS = 5`, `WORKER_JOB_RETENTION_DAYS = 14`.
  - Locked `T-008` migration requirements: keep Procrastinate's native tables (`procrastinate_jobs`, `procrastinate_events`, `procrastinate_workers`, `procrastinate_periodic_defers`) alongside lease/fencing columns (`active_attempt_id`, `attempt_count`, `processing_started_at`, `last_heartbeat_at`, `lease_expires_at`, indexed `(status, lease_expires_at)`) on both `uploads` and `batch_files`, plus `uploads.rejection_code` and user-scoped `idempotency_records`.

#### 2.4 `T-006` — Provisional Service Protocols & Draft API Schemas
- **Verification Suite (`backend/tests/unit/test_provisional_contracts.py`, `78a54b2`):**
  - **`110 passed in 0.62s`**, `ruff check app/contracts tests/unit/test_provisional_contracts.py` -> `All checks passed!`, `mypy app/contracts tests/unit/test_provisional_contracts.py` -> `Success: no issues found in 7 source files`.
  - Verified zero-drift identity re-exports (`ErrorResponse`, `HealthResponse`, `PublicConfigResponse`, `RoutingProvider`), empty `app.contracts.__all__` ahead of `T-009` freeze, `@runtime_checkable` + strict-mypy protocol conformance (`FakeRoutingProvider`, `OpenRouteServiceProvider`, `GraphHopperProvider`, `EligibilityService`, `IngestionService`, `RatingService`, `TrackSource`, `FileStorageAdapter`, strictly separated `GeocodingProvider`), `derive_contribution_level` `AC-101` boundaries, `ConfigDict(extra="forbid")` + bool/NaN/Inf rejection across all 9 mutation request models (`AC-2`, `AC-47`, `AC-55`, `AC-56`, `AC-77`), `AdminUserSchema` redaction (`AC-42`), and immutable `GATE_1_POLICY_ANNOTATIONS` (13) / `GATE_2_OPEN_FIELDS` (8).

#### 2.5 `T-007` — Locked Config Verification (`backend/app/core/config.py` & `backend/tests/unit/test_config.py`)
- All 11 existing `Settings` fields, defaults, production guardrails, and `/api/config/public` response preserved unchanged (zero secrets exposed).
- All 17 new POC-locked defaults, env overrides, literal locks (`pgr_dijkstra`, `procrastinate`), positive/finite/bool/regex validators, and cross-field validators (`routing_far_radius_m >= routing_close_radius_m`, `worker_heartbeat_interval_s * 2 <= worker_lease_duration_s`) verified in `backend/tests/unit/test_config.py`.

---

### 3. Batch 3 / Phase 1 Verification Stage AC Traceability

| AC | Scope Verified | Status |
|---|---|---|
| `AC-58` | Same-tx `pg_current_xact_id()` upload confirmation + Procrastinate deferral; immediate provisional credit while worker paused | **PASS** (Unit + Live Testcontainers) |
| `AC-59` | Post-enqueue fault atomic rollback of `uploads` (`DRAFT`), `procrastinate_jobs`, and `poc_idempotency_records`, plus clean retry | **PASS** (Live Testcontainers) |
| `AC-60` | (a) Idempotent confirm replay & payload-mismatch `IdempotencyConflictError`; (b) idempotent double delivery with 0 duplicate tracks & 1 revision bump | **PASS** (Live Testcontainers) |
| `AC-62` | `10x` concurrent `REPEATABLE READ READ ONLY` reads (`19` reads, `0` errors, `0` partial snapshots, p50 `22.86 ms` / p95 `34.86 ms`) + `1x`/`5x`/`10x` `EXPLAIN (ANALYZE, BUFFERS)` plans | **PASS** (Live Testcontainers) |
| `AC-63` | Real subprocess `SIGKILL` recovery (`attempt 2 -> ACTIVE`, 0 duplicates) + technical exhaustion -> `TECHNICAL_FAILED` retaining provisional credit | **PASS** (Live Testcontainers) |
| `AC-64`, `AC-65`, `AC-96` | Synthetic snapping correctness & 5-pair benchmark table consolidated (`20/20 m` synthetic default; `20/10 m` nominated for `T-028`) | **PASS** (Synthetic Phase 1; real archive in `T-028`) |
| `AC-78` | Zero bbox pruning in SQL; outside-bbox optimal detour verified on `pgr_dijkstra` (`distance` `3257.02 m`, `hops` `2.0`) | **PASS** (Live Testcontainers) |
| `AC-79` | (a) Abandoned `PROCESSING` lease recovery after `SIGKILL`; (b) healthy long-running job (`3.2s > 1.6s` lease) preserved by heartbeats & not reclaimed | **PASS** (Live Testcontainers) |
| `AC-80` | Universal `active_attempt_id` fencing blocks all 4 transitions (`ACTIVE`, `REJECTED`, `RETRY`, `TECHNICAL_FAILED`) + lease renewal with clean rollback | **PASS** (Live Testcontainers) |

---

### 4. Non-Blocking Hardening & Follow-Up Notes Carried Forward (`#18`, `#19`)

- **`T-008` / `T-015` (Idempotency Scoping):** Scope production `idempotency_records` PK and advisory lock by `(user_id, operation, key)` with `uploads.user_id` ownership check, key length limit (`<= 255`), and TTL cleanup.
- **`T-009` / `T-016` (Contract Hardening):** Reject NUL (`\x00`) and control characters in auth request strings, add finite upper bounds on `AdminConfigUpdateRequest` (e.g., preventing `timedelta` overflow on `rejected_track_grace_period_hours`), and enforce `system`-role RBAC server-side before honoring `RouteCreateRequest.include_diagnostics=True`.
- **`T-012` (Production Worker & Reconciler):**
  - Read `DATABASE_URL` strictly from env/config (drop POC `--database-url` CLI flag and `--ready-file` test hook) and inject an app-managed `session_factory` with explicit `engine.dispose()` instead of closure-scoped engine creation (`queue_poc.py:1497-1525`).
  - Drop unused `SqlAlchemySessionConnector` helper (`queue_poc.py:332-462`) now that Procrastinate 3's native `SyncPsycopgConnector(connection=...)` is verified.
  - Add batch `LIMIT` to `reconcile_stalled_and_orphaned`, query indexed `queueing_lock` instead of `args->>'upload_id'`, cap `retry_delay_s` exponent, mirror `bool` rejection on duration helper args, and catch `Exception` (not `BaseException`) with sanitized error logging in `LeaseHeartbeatRunner._run`.
  - Optionally wrap `--one-shot` test worker subprocesses in `try/finally` kill guards on timeout.
- **Batch 3 Escalation / Strikes Log:** `dev-contracts`: `0/2`; `dev-queue`: `1/2` (resolved in `a31f84d`); `dev-config`: `0/2`; debugger escalations: `0`.

---

## Batch 4: Production Schema & API Contracts (`T-008` & `T-009`)

### `T-008` Verification (Final Production Database Schema & Alembic `0002_production_schema`)

**QA Engineer:** `qa-engineer`  
**Verified Dev Commit:** `9915c82` (`swarm-dev-schema-b1eb3513`)

#### 1. Audit & Ownership Compliance
- Audited `0002_production_schema.py`, `app/core/models.py`, `app/configuration/models.py`, `app/configuration/__init__.py`, and `tests/unit/test_models.py` against `docs/ARCHITECTURE.md` §7, `docs/PRD.md` §10.1, `docs/TASKS.md` (`T-008`), and the Batch 4 Blueprint (`#3`).
- Verified **zero edits** to unowned files (`backend/alembic/env.py`, `backend/app/core/db.py`, `backend/alembic/versions/0001_poc_foundation.py`, `backend/app/workers/queue_poc.py`).
- Verified minimal authorized test coordination pinning `0001`-only tests in `tests/integration/test_foundation.py` and `tests/poc/test_queue_poc.py` to `"0001_poc_foundation"`.

#### 2. Verification Results

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint | `backend/.venv/bin/ruff check .` | **PASS** | `All checks passed!` (0 errors) |
| Backend Typecheck (`strict=true`) | `backend/.venv/bin/mypy app alembic/versions/0002_production_schema.py tests/unit/test_models.py tests/integration/test_production_schema.py` | **PASS** | `Success: no issues found in 40 source files` |
| Alembic CLI Heads Check | `backend/.venv/bin/python -W error::DeprecationWarning -m alembic heads` | **PASS** | `0002_production_schema (head)` (0 deprecation warnings) |
| Backend Unit Tests | `backend/.venv/bin/pytest tests/unit -v` | **PASS** | **`256 passed in 1.43s`** |
| Live PostGIS/pgRouting Testcontainers Suite | `PYTHONPATH=. backend/.venv/bin/pytest -v -m integration tests/integration/test_production_schema.py tests/integration/test_foundation.py tests/poc/test_queue_poc.py tests/poc/test_snapping_poc.py tests/poc/test_routing_poc.py` | **PASS** | **`33 passed, 92 deselected in 43.88s`** against `pgrouting/pgrouting:16-3.5-3.7` (`8` `test_production_schema.py` + `4` `test_foundation.py` + `9` `test_queue_poc.py` + `5` `test_snapping_poc.py` + `7` `test_routing_poc.py`) |

#### 3. Live Testcontainers Coverage (`backend/tests/integration/test_production_schema.py`, 8/8 PASS)
- **Full Alembic Lifecycle:** `upgrade head` → `downgrade 0001_poc_foundation` → `downgrade base` → `upgrade head`; verified zero leftover 0002 tables, `edge_difficulty` view, 18 Procrastinate functions, or 4 Procrastinate types after downgrade to `0001`, exact restoration of `uploads` columns/indexes, and clean re-upgrade restoring PostGIS, pgRouting, `graph_metadata(1, 0)`, and all 5 `app_config` defaults.
- **Constraints, FKs & Partial Unique Indexes:** Verified `users` (`preferred_language` default `'he'`, case-insensitive `uq_users_email_lower`, `user_type` checks), `sessions` (`expires_at > created_at`, unique `session_id`, user `CASCADE`), `app_config` (all 5 Gate 1 / T-007 defaults: `MIN_REQUIRED_TRACKS=1`, `FREE_ROUTE_CREATIONS=0`, `REJECTED_TRACK_GRACE_PERIOD_HOURS=24`, `POINT_SIMPLIFICATION_DISTANCE_M=20.0`, `NODE_SNAP_RADIUS_M=20.0`; `updated_by ON DELETE SET NULL`), `uploads` (`user_id NOT NULL`, `uq_uploads_user_credit_fingerprint` blocking duplicate credit-bearing statuses while allowing same-user `DRAFT`/`REJECTED` and cross-user duplicates), `upload_segments` (`CASCADE`, unique index), `batch_imports`, `batch_files`, `ingestion_runs` (`ck_ingestion_runs_source_ref` XOR + partial uniques `upload_id`/`batch_file_id`), `edge_contributions` (multi-run provenance + cascade), `route_usage`, and `idempotency_records` (`key` length `1..255` + cascade).
- **`edge_ratings` & `edge_difficulty` View (`AC-33`/`AC-34`):** Verified 0-rating `report_count = 0` with `initial_difficulty` fallback, exclusion of `initial_difficulty` once explicit ratings exist, exact display rounding boundaries (`1.333 -> 1`, `1.5 -> 2`, `2.0 -> 2`, `2.333 -> 2`, `2.5 -> 3`, `3.0 -> 3`), and live re-rating updates.
- **Procrastinate 3 Native Schema:** Verified live same-connection transactional deferral (commit visibility atomicity + post-deferral rollback atomicity) directly on the Alembic `0002`-migrated database.
- **ORM CRUD Round-Trip:** Verified live SQLAlchemy 2.0 + GeoAlchemy2 create/read/update round-trip across all 16 domain models (`app.core.models` + `app.configuration.models`) plus `edge_difficulty_view`.
- **POC Head Compatibility:** Confirmed `test_snapping_poc.py` (5/5) and `test_routing_poc.py` (7/7) pass cleanly against Alembic `head` (`0002_production_schema`).

#### 4. Defect & Strike Log (`T-008`)
- **Strike 1/2 (`#7`, resolved in `9915c82` `#8`):** `alembic upgrade head` failed on live PostgreSQL + `psycopg` v3 at `0002_production_schema.py:439` (`psycopg.ProgrammingError: only '%s', '%b', '%t' are allowed as placeholders, got '%)'`) because `bind.exec_driver_sql()` passed an empty param dict triggering `%` placeholder parsing on Procrastinate's PL/pgSQL DDL. Fixed by escaping `%` -> `%%` prior to `exec_driver_sql(...)` with a unit regression test; verified green across all 33 live Testcontainers tests.
- **Strikes Used:** `dev-schema`: `1/2`; debugger escalations: `0`.

---

### `T-009` Verification (Contract Checkpoint, Frozen OpenAPI 3.1 Spec & Offline Angular Client)

**QA Engineer:** `qa-engineer`  
**Verified Dev Commit:** `722ced8` (`swarm-dev-contracts-f208e339`)

#### 1. Audit & Ownership Compliance
- Audited all 23 files in `722ced8` against `#3`, `docs/ARCHITECTURE.md` §8, `docs/SPEC.md`, and `docs/TASKS.md` (`T-009`).
- Verified **strict file ownership**: every changed/added file lives inside `backend/app/contracts/`, `backend/openapi.json`, `frontend/src/app/api-client/`, `frontend/src/app/shared/contracts/`, `backend/tests/unit/test_contracts.py`, and the authorized single root `__all__` assertion update in `backend/tests/unit/test_provisional_contracts.py`. Zero edits to `backend/app/main.py`, `frontend/src/app/app.config.ts`, `frontend/src/app/app.routes.ts`, `frontend/src/app/core/`, `frontend/package.json`, or any `T-008` files.

#### 2. Verification Results (100% Offline)

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint | `backend/.venv/bin/ruff check .` | **PASS** | `All checks passed!` (0 errors) |
| Backend Typecheck (`strict=true`) | `backend/.venv/bin/mypy app tests/unit/test_contracts.py tests/unit/test_provisional_contracts.py` | **PASS** | `Success: no issues found in 45 source files` |
| Codegen Drift Check | `backend/.venv/bin/python -m app.contracts.codegen --check` | **PASS** | Exit 0 — zero drift across `backend/openapi.json` and `frontend/src/app/api-client/{models.ts,api-client.service.ts,index.ts}` |
| Backend Non-Integration Suite | `backend/.venv/bin/pytest -m "not integration" -v` | **PASS** | **`413 passed, 33 deselected in 12.20s`** (includes 65 frozen contract/OpenAPI/codegen tests in `test_contracts.py` + 110 provisional compatibility tests) |
| Frontend Lint | `npm run lint` (`eslint .`) | **PASS** | 0 errors |
| Frontend Typecheck | `npm run typecheck` (`tsc --noEmit`) | **PASS** | 0 errors |
| Frontend Unit Tests | `npm test` (`vitest run`) | **PASS** | **`35 passed (35)`** across 3 files (`24` `api-client.service.spec.ts`, `7` `contracts.spec.ts`, `4` `app.component.spec.ts`) |
| Frontend Production Build | `CI=true NG_CLI_ANALYTICS=false npm run build` | **PASS** | `dist/ontrack/browser/index.html` generated cleanly (Initial total `226.00 kB`, est. transfer `63.49 kB` in `5.736s`) |

#### 3. Independent QA Edge-Case Coverage Added
- **Backend (`backend/tests/unit/test_contracts.py`, +10 tests):**
  - OpenAPI `3.1.*` version check, exhaustive `$ref` resolution across the entire document (zero dangling schema references), and `Idempotency-Key` header schema alignment (`minLength: 1`, `maxLength: 255`, matching `T-008` `idempotency_records.key` constraint).
  - Negative drift detection for `python -m app.contracts.codegen --check` (verifying non-zero exit `1` when a generated file is mutated or deleted).
  - Full frozen `derive_contribution_level` boundary matrix (`0, 5, 6, 9, 10, 19, 20, 50`) plus invalid `-1`/`bool` rejection.
  - Auth/config hardening edge cases: `LoginRequest` whitespace-only username & extra-field rejection, `RegisterRequest` extra-field (`user_type`) privilege-escalation rejection, `AdminConfigUpdateRequest` exact lower bounds (`free_route_creations=0`, `rejected_track_grace_period_hours=0.0`) & invalid `0`/negative/`bool`/`NaN`/`Inf` rejections, and frozen `AdminUserSchema` `AC-42` redaction of `password_hash`/`created_at`.
- **Frontend (`api-client.service.spec.ts` & `contracts.spec.ts`):**
  - `OnTrackApiClient` edge cases: omitting `undefined`/`null` optional search params (`lang`, `limit`), `validateUpload(blob)` without explicit filename, `If-None-Match` in body mode, `observe: 'response'` without `If-None-Match`, and `encodeURIComponent` encoding of special characters in path parameters.
  - `shared/contracts` edge cases: `difficultyToDisplayLevel(-Infinity)` rejection, `errorCodeToI18nKey` whitespace trimming and lowercase fallback, `QUALITY_RULE_FAILED` + all 4 contribution level keys, `MOCK_ADMIN_USERS_RESPONSE` `AC-42` redaction (`password_hash`/`created_at` absent), and Gate 1 `MOCK_ENTITLEMENT_DENIED_RESPONSE` (`free_allowance_limit === 0`).

#### 4. Defect & Strike Log (`T-009`)
- Zero blocking bugs found; `dev-contracts` strikes used: `0/2`; debugger escalations: `0`.

---

## Batch 5: Auth, Durable Storage & Worker Infrastructure (`T-010`, `T-011`, `T-012`)

**QA Engineer:** `qa-engineer`  
**Verified Combined Merge Commit:** `7aaf516` (`batch-5-auth-storage-and-worker-infra`)  
**Scope:** `T-010` (Auth, Multi-Tab Sessions, Password Policy & RBAC), `T-011` (Durable File Storage, Safe Cleanup & Abuse Protection), `T-012` (Worker Infrastructure, Lease Heartbeat, Reconciler & Operational Alerts)

### 1. Combined Post-Merge Verification Results

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint | `backend/.venv/bin/ruff check .` | **PASS** | `All checks passed!` (0 errors) |
| Backend Typecheck (`strict=true`) | `backend/.venv/bin/mypy app tests/unit/test_auth_unit.py tests/unit/test_storage_limits_unit.py tests/unit/test_worker_recovery_unit.py tests/integration/test_auth.py tests/integration/test_storage_limits.py tests/integration/test_worker_recovery.py` | **PASS** | `Success: no issues found in 71 source files` |
| Full Backend Unit / Non-Integration Suite | `PYTHONPATH=. backend/.venv/bin/pytest -m "not integration" -v` | **PASS** | **`529 passed, 59 deselected in 63.13s`** (includes `68` `test_auth_unit.py` + `36` `test_storage_limits_unit.py` + `12` `test_worker_recovery_unit.py` + `37` `test_queue_poc.py` unit tests) |
| Combined Batch 5 Live PostGIS/pgRouting Testcontainers Suite | `PYTHONPATH=. backend/.venv/bin/pytest -v -m integration tests/integration/test_auth.py tests/integration/test_storage_limits.py tests/integration/test_worker_recovery.py` | **PASS** | **`26 passed in 60.46s`** against `pgrouting/pgrouting:16-3.5-3.7` + Alembic `upgrade head` (`11` `test_auth.py` + `9` `test_storage_limits.py` + `6` `test_worker_recovery.py`) |
| Queue POC Regression (`T-005` Compatibility) | `PYTHONPATH=. backend/.venv/bin/pytest -v tests/poc/test_queue_poc.py` | **PASS** | **`46 passed`** (`37` unit + `9` live Testcontainers integration in `30.59s`; `queue_poc.py` untouched) |

### 2. Per-Task Live Testcontainers Coverage & AC Traceability

#### 2.1 `T-010` — Auth, Multi-Tab Sessions, Password Policy & RBAC (`tests/integration/test_auth.py`, 11/11 PASS; `tests/unit/test_auth_unit.py`, 68/68 PASS)
- **`AC-2` & `AC-3`:** Strict FR-001 validation (17-char names, digits/short usernames, 3/17-char & missing-class passwords, disallowed `#`, NUL bytes, extra `user_type` mass-assignment rejection -> `422 VALIDATION_ERROR`); valid registration returns `201 succeed`, forces `user_type = 'regular'`, defaults `preferred_language = 'he'`, supports `'en'`, and signs in immediately.
- **`AC-4`:** Distinct `409 USERNAME_TAKEN` vs case-insensitive `409 EMAIL_TAKEN` verified sequentially and under true concurrent `ThreadPoolExecutor` + `Barrier(2)` duplicate-registration races.
- **`AC-5`:** Real salted Argon2id (`$argon2id$v=19$m=65536,t=3,p=4$`) persisted with unique salts per user; SHA-256 `token_hash` stored in `sessions`; zero secret/hash leakage across `/api/auth/register`, `/api/auth/login`, `/api/auth/me`, and `/api/me/preferences`.
- **`AC-8`:** Constant-time anti-enumeration login returns identical `401 INVALID_CREDENTIALS` (and zero cookies) for unknown username, wrong password, AND `inactive` account with correct password; live DB deactivation immediately blocks active sessions (`403 ACCOUNT_INACTIVE`) on `GET /api/auth/me` and `PATCH /api/me/preferences`.
- **`AC-9` & `AC-10`:** Configurable `SESSION_TTL_DAYS` persisted in PostgreSQL, expired sessions rejected with `401 SESSION_EXPIRED`, and server-side logout revocation (`revoked_at`, cookie cleared) persists across engine disposal / fresh FastAPI app restart (`401 SESSION_REVOKED`).
- **`AC-11`:** Multi-tab `expected_session_id` safety verified across `revoked`, `superseded` (stale Tab A retry preserves Tab B's fresh session & cookie), and `already_revoked`; strict cookie flags (`HttpOnly; SameSite=Lax; Path=/` + `Secure` when `cookie_secure=True`).
- **`AC-13` & `AC-70`:** Live per-request `require_admin` RBAC (`401 UNAUTHORIZED`/`SESSION_REVOKED`/`SESSION_EXPIRED`, `403 FORBIDDEN` for `regular`, `403 ACCOUNT_INACTIVE` for `inactive`, `200` for `system`), with immediate DB role downgrade/deactivation enforcement.
- **`AC-100`–`AC-103`:** `contribution_level` on `/api/auth/login` and `/api/auth/me` counts strictly `ACTIVE` uploads (excluding `DRAFT`/`PENDING`/`PROCESSING`/`RETRY`/`TECHNICAL_FAILED`/`REJECTED`), verified across exact boundaries (`0, 5, 6, 9, 10, 19, 20, 25`), automatic promotion on `PENDING -> ACTIVE`, terminal `Trail Master` (`next_level=None, tracks_to_next=None`), and `Trail Master` RBAC isolation (`403 FORBIDDEN`).
- **`AC-111` & CSRF Middleware:** `PATCH /api/me/preferences` persists `he <-> en` across logout/fresh login and rejects invalid locales/extra keys (`422`); `CSRFMiddleware` enforces `X-Requested-With` + strict `Origin` across `POST`/`PATCH`/`DELETE` (blocking `null`, missing, mismatched, spoofed-prefix/userinfo/path, malformed bracketed IPv6, trailing IPv6 junk, and direct-HTTPS `X-Forwarded-Proto` downgrade with `403 CSRF_VALIDATION_FAILED`) while leaving `GET` unaffected.

#### 2.2 `T-011` — Durable File Storage, Safe Cleanup & Abuse Protection (`tests/integration/test_storage_limits.py`, 9/9 PASS; `tests/unit/test_storage_limits_unit.py`, 36/36 PASS)
- **`AC-91`:** Verified real syscall sequence (`tmp -> os.fsync(fd) -> os.replace -> os.fsync(dir_fd)`), zero `.tmp-*` leftovers, `.tmp-*` exclusion from `list_keys`, strict traversal/NUL/abs/escaping-symlink rejections, and local (`os.fsync`/`os.replace`) + `FakeS3Client` (non-200 HTTP status, missing `ETag`, exception) fault injection leaving zero partial files and zero DB references.
- **`AC-92`:** Verified true 2-connection PostgreSQL concurrency (`SELECT ... FOR UPDATE` confirm vs `FOR UPDATE SKIP LOCKED` draft cleanup never deleting confirming rows/files), strict post-commit file unlinking (verified via fresh DB session inside storage delete observer), shared-ref retention against `uploads.original_ref` and `batch_files.source_ref`, non-draft & `batch_files` immunity, local + paginated S3 orphan sweeps honoring `ORPHAN_FILE_GRACE_MINUTES` and fail-closed DB-error safety, expired session cleanup retaining unexpired revoked rows (`AC-11`), `route_usage` cleanup expiring overdue `RESERVED` & clearing expired replays while **never deleting `CONSUMED` rows** (`AC-71`), and expired `idempotency_records` cleanup.
- **`AC-88`:** Verified `RateLimitMiddleware` across all 8 auth/core endpoints returning `429 RATE_LIMITED` + `Retry-After`, untrusted `X-Forwarded-For` spoof resistance, `rate_limit` & concurrent `concurrency_limit` FastAPI `Depends` factories, real-PostgreSQL `enforce_active_draft_limit` with concurrent `User` row-lock serialization (`429 DRAFT_LIMIT_EXCEEDED`), and real-PostgreSQL `set_local_statement_timeout` cancelling `pg_sleep` (SQLSTATE `57014`) while rejecting `bool`/out-of-range inputs.

#### 2.3 `T-012` — Worker Infrastructure, Lease Heartbeat, Reconciler & Operational Alerts (`tests/integration/test_worker_recovery.py`, 6/6 PASS; `tests/unit/test_worker_recovery_unit.py`, 12/12 PASS)
- **Transactional Queue Infra (`AC-58`–`AC-60`):** Verified native `procrastinate.SyncPsycopgConnector` same-connection SQLAlchemy commit/rollback atomicity (zero phantom jobs on rollback) across `user_uploads`, `batch_files`, `emails`, and `maintenance`, plus duplicate `queueing_lock` rejection (`AlreadyEnqueued`).
- **`AC-90`:** Verified live Procrastinate 3 worker dequeues `user_uploads` (`priority=100`) strictly ahead of queued `batch_files` (`priority=10`) without preempting an in-flight `batch_files` job.
- **`AC-63` & `AC-79`:** Verified mid-`PROCESSING` crash recovery for both `uploads` and `batch_files` (`RETRY` reclamation + clean recovery to `ACTIVE`/`COMPLETED` with zero duplicate graph writes), healthy long-running `LeaseHeartbeatThread` preventing false reclamation even when `processing_started_at` exceeds lease + lease-loss auto-stop, aged orphaned `PENDING`/`RETRY` re-enqueue via indexed `procrastinate_jobs.queueing_lock`, and attempt exhaustion (`TECHNICAL_FAILED` preserving credit / `FAILED`) with verified post-commit `OperationalAlertHook` dispatch and zero PII/filenames/stack traces.
- **`AC-80`:** Verified universal stale-worker fencing (`StaleAttemptError` + savepoint rollback of `pre_commit_work`) across all 4 `uploads` transitions (`ACTIVE`/`REJECTED`/`RETRY`/`TECHNICAL_FAILED`), all 4 `batch_files` transitions (`COMPLETED`/`SKIPPED`/`RETRY`/`FAILED`), and both lease renewals.

### 3. Batch 5 Architectural Resolutions, Security Audits & Code Reviews

- **Pragmatic Batch 5 Architecture Resolutions (`#3`):** Added `argon2-cffi>=23.1.0,<26.0` to `backend/pyproject.toml`; implemented `S3FileStorageAdapter` against typed `S3ClientProtocol` + `FakeS3Client` (lazy `boto3` import, zero unused dependency); kept `app/core/config.py`, `app/main.py`, `app/core/models.py`, and `app/workers/__init__.py` untouched via module-scoped `BaseSettings`; enforced both distinct queues AND explicit numeric Procrastinate 3 priorities (`100 > 10 > 5 > 0`).
- **Early Security Audit Verdicts (`security-auditor`):**
  - `T-010`: **APPROVED** (`#15`, delta `#28` — **0 Critical / 0 High / 0 Medium / 0 Low remaining** after `f59b9e8` hardened `normalize_origin` against malformed/trailing-junk bracketed IPv6 and failed closed on direct-HTTPS `X-Forwarded-Proto: http` downgrade).
  - `T-011`: **APPROVED** (`#22` — 0 Critical / 0 High; 1 Medium + 1 Low non-blocking notes carried forward to `T-020`: join multi-header `X-Forwarded-For` values with `", "` in `rate_limit.py`, and optionally reject in-root symlinks / use `O_NOFOLLOW` in `local.py:read_bytes`).
  - `T-012`: **APPROVED** (`#17` — 0 Critical / 0 High / 0 Medium; 2 Low defense-in-depth notes: strip `\r`/`\n` in `StructuredLogAlertHook.emit` and mirror `<= 32` concurrency cap in `run_worker`).
- **Code Review Verdicts (`code-reviewer`):**
  - `T-010`: Initial `CHANGES_REQUESTED` (`#19`, `normalize_origin` IPv6 `ValueError` & netloc check) -> resolved in `f59b9e8` -> **APPROVED** (`#30`).
  - `T-011`: **APPROVED** (`#26`, noting same multi-header `X-Forwarded-For` follow-up + minor `max_buckets` existing-key eviction guard for `T-020`).
  - `T-012`: **APPROVED** (`#33`, 0 Critical / 0 High / 0 Medium).
- **Batch 5 Defect & Strike Log:** `dev-auth`: `0/2` QA strikes (1 code-review fix resolved in 1 cycle); `dev-storage` (`T-011` & `T-012`): `0/2` QA strikes; debugger escalations: `0`.

---

## Batch 6: Shared Frontend Foundation, Legacy User Migration & Map Location Search (`T-013`, `T-019`, `T-030`)

**QA Engineer:** `qa-engineer`  
**Scope:** `T-013` (Shared Frontend Foundation: i18n/RTL, Auth/Multi-Tab State, Interceptors, Health Monitor, Loading Overlay, Map & UI Primitives), `T-019` (Legacy User Account Migration Tooling & Verification), `T-030` (POC 4 & Backend Map Location Search: `GeocodingProvider` Evaluation & `GET /api/map/search`)

### 1. Combined Batch 6 Verification Results

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint (Full) | `cd backend && .venv/bin/ruff check app tests` | **PASS** | `All checks passed!` (0 errors) |
| Backend Typecheck (`strict=true`, Full) | `cd backend && .venv/bin/mypy app` | **PASS** | `Success: no issues found in 82 source files` (`7` `app/migration` + `10` `app/integrations/geocoding` & `app/search` clean) |
| Full Backend Non-Integration Regression Suite | `cd backend && .venv/bin/pytest -m "not integration" -q` | **PASS** | **`587 passed, 72 deselected`** (includes `35` `test_user_migration_unit.py` + `10` `test_geocoding_poc.py` + `13` `test_geocoding_search.py`) |
| `T-019` Live PostGIS Testcontainers Suite | `cd backend && .venv/bin/pytest -m integration tests/integration/test_user_migration.py -q` | **PASS** | **`7 passed`** against `pgrouting/pgrouting:16-3.5-3.7` + Alembic `upgrade head` |
| `T-030` Live PostGIS Testcontainers Suite | `cd backend && .venv/bin/pytest -m integration tests/integration/test_search.py -q` | **PASS** | **`6 passed`** against `pgrouting/pgrouting:16-3.5-3.7` + Alembic `upgrade head` |
| `T-030` Evaluation CLI Smoke Test | `cd backend && .venv/bin/python -m app.integrations.geocoding.cli --providers fake [--json]` | **PASS** | Exit 0 — `12/12` curated Israel Hebrew/English/POI/ambiguous/empty queries (`100%` hit/accuracy) |
| Frontend Typecheck (`strict=true`) | `cd frontend && npm run typecheck` (`tsc --noEmit`) | **PASS** | 0 errors |
| Frontend Lint | `cd frontend && npm run lint` (`eslint .`) | **PASS** | 0 errors, 0 warnings |
| Frontend Unit & Component Suite | `cd frontend && npm run test` (`vitest run`) | **PASS** | **`76 passed (76)`** across `11` test files (`35` baseline + `31` `T-013` dev + `4` QA + `6` post-review remediation tests) |
| Frontend Production Build | `cd frontend && CI=true HOME=/tmp npm run build` (`ng build`) | **PASS** | Succeeded cleanly (`226.00 kB` initial bundle, `63.49 kB` est. transfer, 0 errors/warnings) |
| Frontend Logical CSS Audit | `grep -rnE "(margin\|padding\|border)-(left\|right)\|text-align:\s*(left\|right)" frontend/src/app/{core,shared/map,shared/ui}` | **PASS** | Zero physical `left`/`right` CSS properties across all `T-013` components/styles |

### 2. Per-Task Coverage, AC Traceability & QA Edge-Case Additions

#### 2.1 `T-013` — Shared Frontend Foundation (`frontend/src/app/{core,shared/map,shared/ui}/`, `frontend/src/assets/i18n/shared/`, 76/76 Vitest PASS)
- **`AC-109`–`AC-112` (i18n & Runtime RTL/LTR):** Verified 100% key and placeholder parity between `he.json` and `en.json` covering all `41` `ErrorCode`s, all `3` `RejectionCode`s, all `4` contribution levels, difficulty `1..3` + external connector unverified 4x4 note, and all `4` Coming Soon items (including `Multi-Stop AI Planning` in both `he` and `en`). Verified Hebrew RTL default, zero-reload `<html lang dir>` switching without state loss via `I18nService`, `OtDirectionality`, `[otDir]`, and `OtTranslatePipe`, plus dynamic `registerScope(...)` and `PATCH /api/me/preferences` sync for authenticated users only.
- **`AC-11`, `AC-14`, `AC-15` (Auth State, Multi-Tab Sync & Guards):** Verified `AuthStateService` persisting `logout_pending` on logout failure, blocking `restoreSession()` (`GET /api/auth/me`) while pending, retrying `POST /api/auth/logout` with `expected_session_id` on recovery (including `superseded` 200 handling), clearing stale `logout_pending` on cross-tab `LOGIN` via `BroadcastChannel` + `storage` fallback, and enforcing `authGuard`/`guestGuard`/`adminGuard`.
- **HTTP Interceptors (`core/http/`):** Verified `csrfInterceptor` attaching `X-Requested-With: XMLHttpRequest` strictly on unsafe methods (`POST`/`PUT`/`PATCH`/`DELETE`), `authErrorInterceptor` clearing state and redirecting to `/login` on `401` for protected `/api/*` routes while excluding `/api/auth/{login,register,logout,me}`, and `ApiErrorService`/`errorMappingInterceptor` translating `ErrorResponse` codes and HTTP `429` (`Retry-After` header & `details.retry_after_seconds`).
- **`AC-48`, `AC-49`, `AC-32`, `AC-52`, `AC-101`, `AC-102`, `AC-108` (Shell, Map & UI Primitives):** Verified `HealthMonitorService` (`timer(0, 60_000)` + `/api/config/public` `support_email` fallback + auto-triggering `retryPendingLogout()`), manual FR-015-scoped `LoadingOverlayService` (never auto-triggered by HTTP interceptors), `<ot-app-shell>` & `<ot-navbar>` (verbatim user names linking to `/my-tracks`, `<ot-contribution-badge>`, `My Routes` coming-soon placeholder, `Admin` link iff `user_type === 'system'`), `<ot-map>` (`ISRAEL_DEFAULT_CENTER`, zoom `13` clamped `7..16`, `ISRAEL_HIKING_TILE_URL`, `preferCanvas`, `OT_LEAFLET_FACTORY` + headless fallback, `Plan Route`/`Rate Trails` mode gating), `<ot-contribution-badge>` (distinct SVG/styles per level; `Trail Master` hides next target), `<ot-coming-soon>` (zero HTTP calls), and `<ot-dialog>` / `OtDialogService` (`role="dialog"`, `aria-modal="true"`, Escape/backdrop controls, `@media (max-width: 640px)` full-screen breakpoint).
- **Independent QA Edge-Case Tests Added (+4 Vitest tests):**
  - `auth-state.service.spec.ts`: guest language toggle invokes zero `PATCH /api/me/preferences`; `401` logout cleans up without setting `logout_pending`; failed `retryPendingLogout()` increments `attempts` and prevents duplicate concurrent retries.
  - `interceptors.spec.ts`: non-`/api/*` `401` and `/api/auth/login?next=...` query URLs do not clear auth/redirect; plain-text Nginx `429` maps to `RATE_LIMITED` + `Retry-After`; `429 GEOCODING_PROVIDER_QUOTA` retains its specific i18n key; unknown backend codes fall back safely to `shared.errors.INTERNAL_ERROR`.
  - `health-monitor.service.spec.ts`: HTTP `200` with `{ status: 'degraded', database: 'error' }` marks unhealthy; duplicate `start()` calls are idempotent.
  - `ui-primitives.spec.ts`: `OtDialogComponent` honors `closeOnEscape=false` and `closeOnBackdrop=false`; `OtComingSoonComponent` closes tooltip on `Escape` with zero HTTP calls.

#### 2.2 `T-019` — Legacy User Account Migration Tooling & Verification (`backend/app/migration/`, 35/35 unit + 7/7 live PostGIS integration PASS)
- **Requirements & ARCH §4.17:** Verified exact preservation of `id`, `username`, `email` (original case), `first_name`/`last_name` (including Hebrew UTF-8), `user_type` (`regular`/`system`/`inactive`), `preferred_language` (default `'he'` / explicit `'en'`), and `created_at` (UTC/offset/naive).
- **Sequence & Auth Continuity:** Verified transactional `users_id_seq` `setval` inside the migration transaction so subsequent `register_user()` inserts succeed without PK collision, real `authenticate_user()` automatic on-login Argon2id rehash (`m=65536,t=3,p=4`) for weaker `$argon2id$`, `$argon2i$`, and `$argon2d$`, and constant-time `401 INVALID_CREDENTIALS` rejection for locked `!RESET_REQUIRED!<32-hex>` sentinels and `inactive` accounts.
- **Validation, Idempotency & Secret Safety:** Verified case-insensitive `LOWER(email)` duplicate detection, invalid role/language/ID/SQL-identifier rejection, `--dry-run` non-mutation, idempotent `--on-conflict skip`, atomic rollback on `error`, `--preserve-non-argon2`, CSV/JSON/legacy-Postgres readers, and zero hash/password/DB-credential leakage across JSON/CSV reset manifests, CLI stdout/stderr, and `repr`.
- **Independent QA Edge-Case Tests Added (+4 unit, +1 live PostGIS integration):**
  - `test_user_migration_unit.py`: RFC 9106 Argon2 `memory_cost < 8 * parallelism` rejection & short `hash_len` upgradeable classification; Werkzeug default-iteration PBKDF2, SHA-1 PBKDF2 rejection, bcrypt `$2a$`/`$2y$` cost boundaries, and standard-base64 MCF scrypt; SQL-injection table-name rejection, `INVALID_PASSWORD_HASH_TYPE` non-leakage, Hebrew names & timezone normalization; CLI normalized PostgreSQL URL credential scrubbing on error.
  - `test_user_migration.py`: empty dataset migration & verification, invalid-input `MigrationValidationError` DB non-mutation & CLI JSON zero-leakage, Hebrew UTF-8 & email casing preservation, `inactive` user with upgradeable `$argon2i$` hash rejected without rehash or session creation, `dry_run=True` + `on_conflict='error'` conflict detection, and manually desynced `users_id_seq` detection in `verify_migrated_users` & text CLI (`exit 1`).

#### 2.3 `T-030` — POC 4 & Backend Map Location Search (`backend/app/integrations/geocoding/`, `backend/app/search/`, 10/10 POC + 13/13 unit + 6/6 live PostGIS integration PASS)
- **Requirements & ARCH §4.20 (`AC-88`, `AC-104`, `AC-106`, `AC-107`, `AC-112`):** Verified strict AST-enforced separation from `app/integrations/routing/`, default `geocoding_provider="fake"` (no hardcoded live provider prior to `T-028`), `GeocodingProvider` protocol compliance across `FakeGeocodingProvider`, `NominatimGeocodingProvider`, `PhotonGeocodingProvider`, and `OrsPeliasGeocodingProvider`, bounded timeouts, transient-only retries (never retrying `429` or `400`), secret scrubbing across adapters/errors/CLI, caching strictly gated on BOTH `geocoding_cache_enabled` AND `provider.capabilities.allows_caching`, `GET /api/map/search` guest `401` / inactive `403` / 0-upload regular & admin `200`, Hebrew & English cross-language search regardless of `lang`, `422` validation on blank/control-char/oversized queries, `503 GEOCODING_PROVIDER_ERROR` & `429 GEOCODING_PROVIDER_QUOTA`, per-user sliding-window & concurrency `429 RATE_LIMITED` + `Retry-After`, and `provider_place_id -> place_id` mapping omitting `bbox`.
- **Independent QA Edge-Case Tests Added (+1 POC, +2 unit, +1 live PostGIS integration):**
  - `test_geocoding_search.py`: bare duck-typed provider without `capabilities` and `OrsPeliasGeocodingProvider` (`allows_caching=False`) are never cached even with `geocoding_cache_enabled=True`; provider errors (`503`) are never cached so recovery succeeds immediately; invalid `limit` (`0`, `-1`, `21`, `True`) -> `422` and bool `GeocodingSettings` rejection.
  - `test_geocoding_poc.py`: CLI text mode coverage/terms output & `ors_api_key` redaction, invalid CLI args (`--providers`, `--limit`, missing `ors_api_key`) exiting `1`, and `NominatimGeocodingProvider` non-retry on HTTP `400`.
  - `test_search.py`: `system` admin user access, whitespace-padded Hebrew query trimming, and guaranteed concurrency-slot release + non-caching when provider returns `503` under `max_concurrent=1`.

### 3. Batch 6 Code Review, Security Audit & Defect/Strike Log
- **Code Review Verdict (`code-reviewer`, `#27`):** **APPROVED** across `T-013`, `T-019`, and `T-030` after verifying all `#21` remediations in `#25` & `#26` (zero out-of-scope files modified; zero blocking issues remaining):
  - `T-013` (`#25`): `HeadlessCanvasMapAdapter.setView()` no-op guard & split `OtMapComponent` `center`/`zoom` effects (`#21-1`), monotonic `authEpoch` + `logout_pending` re-check in `AuthStateService.restoreSession()` (`#21-2`/`#20-4`), `{ id, messageKey }` out-of-order release in `LoadingOverlayService` (`#21-3`), and no-op `syncHandler` guard in `I18nService.setLanguage()` (`#21-4`).
  - `T-019` & `T-030` (`#26`): verified all security remediations plus `retry_after_seconds` forwarding in `GEOCODING_PROVIDER_QUOTA` `details`.
- **Security Audit Verdict (`security-auditor`, `#28`):** **APPROVED** across `T-013`, `T-019`, and `T-030` after verifying all 5 remediations from `#20` in `#25` & `#26`:
  - `T-019` (`#20-1`, `#20-2`): `hide_parameters=True` on all `create_engine(...)` calls, dedicated `StatementError` driver-only scrubbed CLI handler + `[parameters: ...]` regex stripping + `unquote()` password scrubbing, `\x00` NUL byte rejection in `readers.py`, CSV CWE-1236 formula neutralization (`=`, `+`, `-`, `@`, `\t`, `\r`, and leading-whitespace formulas), `0o600` permissions on JSON/CSV reset manifests, and `_MAX_SCRYPT_P = 16` cap in `legacy_hashes.py`.
  - `T-013` (`#20-3`, `#20-4`, `#20-5`): strict `sanitizeSupportEmail()` in `HealthMonitorService` & `OtHealthBannerComponent`, monotonic `authEpoch` + `logout_pending` guard against late `/api/auth/me` restoration, and shared same-origin `/api/*` scoping (`extractSameOriginApiPath()` / `isSameOriginApiRequest()`) across `csrfInterceptor` & `authErrorInterceptor` (blocking protocol-relative `//*` and cross-origin URLs).
  - `T-030`: approved in `#20` + verified `retry_after_seconds` forwarding in `#28` (non-blocking future note: consider `SecretStr` for `GeocodingSettings.ors_api_key`).
- **`T-019` QA Strike 1/2 (`#12`, resolved in `#13` by `dev-backend`):**
  1. `backend/app/migration/formats.py`: RFC 9106 `memory_cost < 8 * parallelism` (e.g., `m=8,t=1,p=4`) was misclassified as `ARGON2_UPGRADEABLE` despite failing `argon2-cffi` verification with `VerificationError: Memory cost is too small`. Fixed to check `params.memory_cost < 8 * params.parallelism` -> `HashCategory.INCOMPATIBLE` (`malformed_argon2`).
  2. `backend/app/migration/cli.py`: `_scrub_error_text` only scrubbed the raw CLI `--database-url` string and missed normalized `postgresql+psycopg://` URLs/passwords in exception messages. Fixed to scrub raw URLs, normalized URLs, parsed passwords, and regex `postgres(ql)://user:pw@` patterns.
  - Re-verified green across `ruff`, strict `mypy`, `35/35` unit tests, and `7/7` real PostGIS integration tests.
- **Batch 6 Strike Summary:** `dev-frontend` (`T-013`): `0/2` QA strikes (1 review/security remediation cycle `#25`, approved); `dev-backend` (`T-019` & `T-030`): `1/2` QA strikes (1 review/security remediation cycle `#26`, approved); debugger escalations: `0`.

---

## Batch 7: Ingestion Pipeline, User Uploads/Entitlement & Hybrid Routing (`T-014`, `T-015`, `T-016`)

**QA Engineer:** `qa-engineer`  
**Branch:** `batch-7-ingestion-uploads-and-hybrid-routing`  
**Landed Atomic Checkpoint Commits:**
- `T-014`: `afc7b9d` (Ingestion Pipeline, Separated Provenance `ingestion_runs`, Durable Batch Imports & Localized SMTP Mail)
- `T-015`: `933cf78` (User Uploads, Canonical Duplicate Policy, Eligibility, Rejection Grace & Owned Free-Allowance Replay)
- `T-016`: `e56aa23` (Exact Full-Graph Hybrid Routing Service & `POST /api/routes` Endpoint)

### 1. Combined Batch 7 Verification Results

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint (Full) | `cd backend && .venv/bin/ruff check app tests` | **PASS** | `All checks passed!` (exit 0) |
| Backend Typecheck (`strict=true`, Full) | `cd backend && .venv/bin/mypy app` | **PASS** | `Success: no issues found in 107 source files` (exit 0) |
| `T-014` Unit + Live PostGIS/pgRouting Suite (`afc7b9d`) | `cd backend && .venv/bin/pytest -v tests/unit/test_ingestion_unit.py tests/integration/test_ingestion_batch.py` | **PASS** | **`31 passed`** (`21` unit + `10` PostGIS/pgRouting Testcontainers integration, `0` failed, `0` skipped, `96.31s`) |
| `T-015` Unit + Live PostGIS/pgRouting + Real `T-014` Suite (`933cf78`) | `cd backend && .venv/bin/pytest -v tests/unit/test_uploads_entitlement_unit.py tests/integration/test_uploads_entitlement.py` | **PASS** | **`24 passed`** (`15` unit + `9` PostGIS/pgRouting + real `T-014` integration, `0` failed, `0` skipped, `110.33s`) |
| `T-016` Unit + Live PostGIS/pgRouting + Real `T-014`/`T-015` Suite (`e56aa23`) | `cd backend && .venv/bin/pytest -v tests/unit/test_routing_unit.py tests/integration/test_routing.py` | **PASS** | **`8 passed`** (`4` unit + `4` PostGIS/pgRouting + real `T-014`/`T-015` integration, `0` failed, `0` skipped, `152.46s`) |

### 2. Per-Task Coverage & AC Traceability

#### 2.1 `T-014` — Ingestion Pipeline, Separated Provenance & Durable Batch Imports (`afc7b9d`, 31/31 PASS)
- **`AC-43`–`AC-45`, `AC-111` (Admin Batch Imports & Localized Emails):** Verified `POST /api/admin/imports` `202` async start, `require_admin` `401`/`403` RBAC, `422` invalid source, `409 BATCH_IMPORT_ALREADY_RUNNING` (`QUEUED`/`RUNNING` + concurrent race lock), GPX + KML (`lon,lat` normalized to Israel bounds), `.twl`/`.txt` `SKIPPED` without aborting valid files, corrupt GPX `FAILED`, endpoint preservation after `20 m` simplification, `S3TrackSource` end-to-end, localized `he` RTL / `en` LTR completion & early scan-failure emails rendered in the initiating admin's `preferred_language` with preserved `Content-Language`, header-injection/XSS guards, and `email_sent_at` duplicate suppression.
- **`AC-57`, `AC-61`, `AC-63`–`AC-65`, `AC-77`, `AC-79`–`AC-80`, `AC-89`–`AC-90`, `AC-99`:** Verified new edges inheriting upload `overall_difficulty` (batch default `1`) while reused edges retain existing `initial_difficulty` and explicit `edge_ratings`; async `PENDING -> PROCESSING -> ACTIVE` lifecycle via real Procrastinate worker with finite `ele` capture and atomic `graph_metadata.revision` bump strictly last; abandoned `PROCESSING` recovery, healthy `LeaseHeartbeatThread` non-reclamation, universal `active_attempt_id` fencing across all transitions (`ACTIVE`/`REJECTED` with `pre_commit_work` rollback/`RETRY`/`TECHNICAL_FAILED`), and `TECHNICAL_FAILED` post-commit `OperationalAlertHook` (zero PII, `credit_preserved=True`); snapping radius boundary, lowest-ID tie-break, same-job node visibility, reverse unordered edge reuse, no self-loops, 2-point straight `LINESTRING` matching geodesic `length_m`, retry `config_snapshot` immutability (`20/20` preserved after DB updates to `10/10`), and `DEGENERATE_GEOMETRY` rejection invoking `on_upload_rejected` with zero graph mutations; interrupted 5-file batch recovery & decoupled email retry; high-priority user uploads (`100`) dequeued ahead of queued batch files (`10`); distinct `ingestion_runs` and `(edge_id, ingestion_run_id)` provenance across multi-user identical fingerprints, 0-new-edge uploads, and re-ingestion under changed `NODE_SNAP_RADIUS_M`.

#### 2.2 `T-015` — User Uploads, Canonical Duplicate Policy, Eligibility, Grace & Free-Allowance Replay (`933cf78`, 24/24 PASS)
- **`AC-53`–`AC-61`, `AC-91`–`AC-92`, `AC-94`, `AC-99` (Uploads & Real `T-014` Integration):** Verified rejection of empty, malformed XML, XXE/entity expansion, `.txt`, 1-point GPX, `lat=120`, and oversized bounded-streaming multipart (`413 FILE_TOO_LARGE`) with `qualifying_count` unchanged; multi-segment gap preservation (2 preview segments, 2 `UploadSegment` rows, 1 submission); draft `DELETE` (DB delete + post-commit storage unlink if unreferenced), expired draft (`409`), confirm extra-field rejection (`422`), and mandatory `overall_difficulty` `1..3`; durable storage write prior to DB insert (`503 STORAGE_FAILURE`, zero DB row/credit) and atomic DB/enqueue rollback on confirm + clean retry; payload-bound `Idempotency-Key` replay (`202`, zero duplicate jobs) and mismatch (`422 IDEMPOTENCY_KEY_MISMATCH`); canonical 6dp `normalized_fingerprint` same-user duplicate (`409 DUPLICATE_UPLOAD` for byte-identical and XML-metadata-modified files; different segment boundaries accepted `202`); real `handle_ingest_upload` -> `ACTIVE` permanent credit and cross-user 0-new-edge distinct provenance; concurrent `cleanup_expired_drafts` vs `confirm_upload` safety.
- **`AC-66`–`AC-73`, `AC-81`–`AC-83`, `AC-88`, `AC-100`–`AC-103` (Entitlement, Grace, Replay & Contribution Levels):** Verified new account lock (`MIN=1, FREE=0`), immediate threshold raise (`1 -> 2`), `system` admin exemption, and cross-session credit persistence; real `T-014` `DEGENERATE_GEOMETRY` invoking `apply_rejection_grace_in_session` (bounded `LEAST(now + 24h, expires_at)` on existing session `S1`, zero grace on post-rejection `S2`, non-extendable active grace, zero grace for never-eligible user); owned free-allowance state machine (`FREE=0` disabled; `FREE=1` failure release, stored `response_json` replay with `diagnostics=None` at 0 remaining, `422` payload mismatch conflict for both free-allowance and contribution-eligible callers, 5 concurrent reservations -> `1` reserved / `4` denied, `AC-81` expired reservation, mid-flight upload confirmation releasing unconsumed, mid-flight revoked session releasing -> `session_invalid`, `AC-72` lowering `FREE_ROUTE_CREATIONS` preserving live owned reservation); `GET /api/me/uploads` excluding drafts with sanitized messages, cross-user `403`, `MAX_ACTIVE_DRAFTS_PER_USER` (`429`) & per-user rate limits (`429`); `ACTIVE`-only contribution levels (`5 ACTIVE + 3 in-flight + 1 REJECTED` -> `qualifying_count=8`, `active_count=5` `Explorer` -> `Adventurer` on promotion; exact `0, 5, 6, 9, 10, 19, 20, 35` boundaries with `Trail Master` `next_level=None`) and OpenAPI parity across all 5 endpoints.

#### 2.3 `T-016` — Exact Full-Graph Hybrid Routing Service & Endpoint (`e56aa23`, 8/8 PASS)
- **`AC-24`–`AC-30`, `AC-38`, `AC-78`, `AC-88`, `AC-93` (Hybrid Branches, Exactness & RBAC):** Verified connected trail network (`driving-car` Start->Entry + exact `pgr_dijkstra` segments + `driving-car` Exit->Finish with `edge_id`, `ele`, `avg_difficulty`, `display_level`), `CLOSE` (2 km) -> `FAR` (10 km) radius expansion, full external `cycling-mountain` fallback when no entry exists within `FAR`, entry-found/no-exit continuous access + fallback, disconnected-component continuous connector, provider error & continuity-failure handling (`429 ROUTING_PROVIDER_QUOTA`, `503 ROUTING_PROVIDER_ERROR`, `503 ROUTE_CONTINUITY_FAILED` -> zero partial route, reservation released unconsumed), difficulty-neutral routing (explicit `edge_ratings=3` updates `avg_difficulty`/`display_level` via `edge_difficulty` view while keeping identical geometric path), globally optimal path looping outside tight Start/Finish bounding box under both `distance` (4-hop shorter geodesic) and `hops` (2-hop east loop) modes via locked `pgr_dijkstra` (`pgr_bdDijkstra` explicitly rejected), `system` admin exemption (`0` uploads, `FREE=0`) + admin-only `diagnostics` (`diagnostics=None` for `regular` even with `include_diagnostics=True`), per-user rate limits (`429`), zero uploader/rating-author PII in `POST /api/routes` responses, and OpenAPI parity.
- **`AC-62`, `AC-71`–`AC-72`, `AC-81`–`AC-83` (Real `T-014` & `T-015` Integration):** Verified concurrent `POST /api/routes` during real `T-014` `handle_ingest_upload` returning consistent committed graph snapshot revisions (`1` or `2`) with `0` `idle in transaction` DB connections during external provider calls; verified full `POST /api/routes` + real `T-015` free-allowance lifecycle (`FREE=0` -> `403`, `FREE=1` failed provider release, settled `R1` replay `200` with `replayed=True` / `diagnostics=None` / `0` provider calls at 0 remaining, `R2` -> `403`, altered coords -> `422 REQUEST_ID_CONFLICT` for both free-allowance and contribution-eligible callers, 5 concurrent requests -> `1x 200` / `4x 403`, `AC-81` expired reservation -> `409 RESERVATION_EXPIRED`, mid-flight upload confirm releasing unconsumed `200`, mid-flight revoked session releasing -> `401 SESSION_REVOKED`, and `AC-72` lowering `FREE_ROUTE_CREATIONS` preserving live owned reservation).

### 3. Batch 7 Architectural Assumptions, Reviews, Security Audits & Defect Log

- **Documented Architectural Assumptions:**
  1. **Bounded Streaming Multipart Parser (`app/tracks/multipart.py`):** Implemented Option B bounded streaming multipart parser enforcing `MAX_UPLOAD_MB` + overhead prior to buffering (`413 FILE_TOO_LARGE`) without modifying `backend/pyproject.toml` (`python-multipart` not installed).
  2. **Production Snapping & Provenance SQL (`app/ingestion/sql.py`):** Preserves strict `ARCH §4.8` lock ordering (`pg_advisory_xact_lock(GRAPH_WRITER_ADVISORY_LOCK_KEY)` -> `SELECT graph_metadata` -> `nodes` -> `edges` -> `tracks` -> `ingestion_runs` + `edge_contributions` -> fenced `uploads`/`batch_files` -> `UPDATE graph_metadata` strictly last before commit).
  3. **Exact Full-Graph `pgr_dijkstra` + `edge_difficulty` Join (`app/routing/graph.py`):** Locks `pgr_dijkstra` (`pgr_bdDijkstra` explicitly rejected per `T-007`), joins `edge_difficulty` view for `avg_difficulty`/`display_level` strictly outside inner shortest-path SQL (zero bbox/difficulty pruning), and closes the `REPEATABLE READ READ ONLY` snapshot before external HTTP calls.
  4. **Distinct Batch-Import Start Advisory Lock (`POST /api/admin/imports`):** Serializes concurrent batch-import start requests with a dedicated `BATCH_IMPORT_START_ADVISORY_LOCK_KEY` separate from `GRAPH_WRITER_ADVISORY_LOCK_KEY` (`409 BATCH_IMPORT_ALREADY_RUNNING`).
  5. **Non-Retroactive In-Flight `FREE_ROUTE_CREATIONS` Lowering Policy (`AC-72`):** Lowering `FREE_ROUTE_CREATIONS` blocks new reservations above the new cap while preserving already-owned live in-flight `RESERVED` rows through `Tx2` settlement.
- **Code Review Verdicts (`code-reviewer`):**
  - `T-014`: **APPROVED** (`#16`, after addressing both blocking findings & notes from `#14`).
  - `T-015`: **APPROVED** (`#21`; minor non-blocking follow-up note: `GET /api/me/uploads` & `POST /api/uploads/{id}/confirm` share `Depends(get_tracks_service)` -> `get_storage_adapter`, safe to make storage lazy in a follow-up).
  - `T-016`: **APPROVED** (`#25`, zero blocking issues).
- **Security Audit Verdict (`security-auditor`, `#27`):** **SECURITY_APPROVED** across all `25` production files (`11` `T-014` + `9` `T-015` + `5` `T-016`) — **0 `SECURITY_BLOCK` findings**, including mandatory **Early Security Review PASS** for `T-015` (minor non-blocking defense-in-depth note: in a future pass, `S3TrackSource.open_track_bytes` in `app/ingestion/sources.py:501` can assert `source_ref` stays within `self._prefix` and apply a `max_upload_mb` byte cap).
- **Batch 7 Defect & Strike Log:**
  - `T-014` QA Strike `1/2` (`#24`/`#26`, fixed by `dev-ingestion` in `ca163b3`, landed in `afc7b9d`): `backend/app/integrations/mail/sender.py` (`build_email_message`) set `Content-Language` before `EmailMessage.set_content()`, which called `clear_content()` and silently dropped the header. Fixed and re-verified green across all 31 tests.
  - `T-015`: `0` production bugs (`0/2` QA strikes).
  - `T-016`: `0` production bugs (`0/2` QA strikes).
  - Debugger escalations: `0`.

---

## Batch 8: Edge Ratings, Viewport Network, Admin APIs & Backend Integration Checkpoint (`T-017`, `T-018`, `T-020`)

**QA Engineer:** `qa-engineer`  
**Branch:** `batch-8-ratings-viewport-admin-and-backend-checkpoint`  
**Landed Atomic Checkpoint Commits:**
- `T-017`: `2a2389c` (Concurrent Edge Difficulty Ratings & Validated Viewport Network APIs)
- `T-018`: `5bbbed0` (Admin Runtime Config, Read-Only Users Directory & Snapshot-Consistent ETag All-Data Map)
- `T-020`: `59416ea` (Backend Integration Checkpoint, Full 12-Router / 23-Operation Wiring, Middleware Ordering & OpenAPI/Angular Client Sync)

### 1. Combined Batch 8 Verification Results

| Check | Command | Result | Details |
|---|---|---|---|
| Backend Lint (Full) | `cd backend && .venv/bin/ruff check .` | **PASS** | `All checks passed!` (exit 0) |
| Backend Typecheck (`strict=true`) | `cd backend && .venv/bin/mypy app tests/integration/test_backend_checkpoint.py` | **PASS** | `Success: no issues found in 121 source files` (exit 0; T-017 & T-018 integration files also verified 0 errors via `mypy`) |
| OpenAPI & Angular Client Codegen Sync | `cd backend && .venv/bin/python -m app.contracts.codegen --check` | **PASS** | Exit 0 (`0` bytes diff on `backend/openapi.json` and `frontend/src/app/api-client/`) |
| `T-017` + `T-018` Unit + Live PostGIS/pgRouting Suite (`2a2389c`, `5bbbed0`) | `cd backend && .venv/bin/pytest tests/unit/test_ratings_network_unit.py tests/unit/test_admin_unit.py tests/integration/test_ratings_network.py tests/integration/test_admin.py -q` | **PASS** | **`60 passed`** (`11` T-017 unit + `27` T-018 unit + `14` T-017 integration + `8` T-018 integration, `0` failed, `0` skipped, `62.42s`) |
| `T-020` Backend Checkpoint Live PostGIS/pgRouting Suite (`59416ea`) | `cd backend && .venv/bin/pytest tests/integration/test_backend_checkpoint.py -q` | **PASS** | **`4 passed`** (`0` failed, `0` skipped, `25.03s`) |
| Full Backend Unit + Live PostGIS/pgRouting Suite (Phases 1–5) | `cd backend && .venv/bin/pytest tests/unit tests/integration -q` | **PASS** | **`663 passed`** (`563` unit + `100` live PostGIS/pgRouting integration tests across all backend modules, `0` failed, `0` skipped, `186.43s`) |
| Frontend Typecheck, Lint & Unit Suite | `cd frontend && npm run typecheck && npm run lint && npm test` | **PASS** | `tsc --noEmit` 0 errors, `eslint .` 0 errors, `vitest run` **`11/11` files, `76/76` tests passed** (`25.29s`) |

### 2. Per-Task Coverage & AC Traceability

#### 2.1 `T-017` — Concurrent Edge Ratings & Validated Viewport Network APIs (`2a2389c`, 25/25 PASS)
- **`AC-33`, `AC-34`, `AC-103` (Fallback, Mean/Half-Up Rounding & Equal Weighting):** Verified unrated edges fall back to `initial_difficulty` (default level `1` / upload `overall_difficulty`), real `T-014` edge reuse leaves `initial_difficulty` and explicit ratings untouched, first explicit rating replaces fallback without averaging with `initial_difficulty`; verified exact arithmetic mean and half-up rounding (`[1,3]->2`, `[1,2,2]->2`, `[1,1,2]->1`, `[1,2]->2`, `[2,3]->3`) across `PUT/GET /api/network/edges/{id}/rating` and `GET /api/network/edges`; verified `Trail Master` (20+ ACTIVE uploads) and `Explorer` (0 uploads) ratings are weighted strictly equally.
- **`AC-74`, `AC-75`, `AC-76`, `AC-84`, `AC-85` (Auth, Concurrency & Lock Ordering):** Verified rating and viewport APIs succeed for authenticated users with `0` uploads and `FREE_ROUTE_CREATIONS=0` (not route-entitled) while granting `0` upload credit; enforced guest `401 UNAUTHORIZED`, revoked session `401`, inactive `403 ACCOUNT_INACTIVE`, unknown edge `404 NOT_FOUND`, and invalid payloads/path IDs `422`; verified one editable rating per `(edge_id, user_id)` with sequential & 8-thread concurrent same-user updates producing zero duplicates and strict atomic `graph_metadata.revision` increments; verified 10 distinct authenticated users concurrently rating the same edge (`report_count == 10`, exact mean `2.2`, zero lost updates, revisions `1..10`); verified concurrent `PUT` ratings alongside real `T-014` edge-reuse ingestion with zero permanent deadlocks, intact `initial_difficulty`/explicit ratings, and monotonic `graph_revision`.
- **`AC-87`, `AC-88`, `AC-93` (Viewport Protection, Rate Limits & Privacy):** Verified country-wide/oversized bbox WITH forged `zoom=15` returns `422 VIEWPORT_TOO_LARGE`, malformed/inverted/out-of-range/`NaN`/`Inf` bbox returns `422 VALIDATION_ERROR`, `zoom < min_zoom` short-circuits with `edges=[]` and `truncated=False`, and `LIMIT+1` sets `truncated=True` with deterministic `ORDER BY edge_id ASC`; verified per-user sliding-window `429 RATE_LIMITED` + `Retry-After` and user isolation on both `GET /api/network/edges` and `PUT /api/network/edges/{id}/rating`; verified zero uploader or other-rater PII across all responses and caller-only `user_rating`.

#### 2.2 `T-018` — Administrative APIs: Config, Users Directory & Snapshot-Consistent All-Data Map (`5bbbed0`, 35/35 PASS)
- **`AC-13`, `AC-42` (Strict Admin RBAC & Users Directory):** Verified guest `401 UNAUTHORIZED`, `regular` `403 FORBIDDEN`, and `inactive` `403 ACCOUNT_INACTIVE` across all 5 `T-018` endpoints (`GET/PUT /api/admin/config`, `GET /api/admin/users`, `GET /api/admin/network/{edges,nodes}`); verified `GET /api/admin/users` projects only `{id, username, first_name, last_name, email, user_type}` ordered by `id ASC` with zero `password_hash`, `created_at`, or `preferred_language`.
- **`AC-39`, `AC-41`, `AC-86`, `AC-93` (ACTIVE-Only GeoJSON, Single-Snapshot ETag Cache & Privacy):** Verified `DRAFT`/`PENDING`/`REJECTED` uploads and `upload_segments` are excluded from `/api/admin/network/{edges,nodes}`, RFC 7946 `[lng, lat]` coordinate order, finite `ele` (`[lng, lat, ele]`) vs `NULL`/`NaN` (`[lng, lat]`, `ele=None`), and zero uploader/rater PII; verified deterministic strong ETags, RFC 9110 `If-None-Match` (`304 Not Modified` on strong, `W/` weak, comma-separated lists, `*`) + `Cache-Control: private, no-cache`, automatic `200` invalidation with fresh ETag after real `T-014` ingestion AND after real `T-017` ratings, and auth-first `401`/`403` enforcement even when matching `If-None-Match` is sent; verified single `REPEATABLE READ READ ONLY` MVCC snapshot consistency both deterministically (pausing mid-transaction after reading `graph_metadata.revision` while concurrent rating + ingestion commit) and under concurrent HTTP read/write stress (ETag/revision never skews from geometry/ratings).
- **`AC-46`, `AC-47`, `AC-77` (Atomic Runtime Config & Snapshot Immutability):** Verified `PUT /api/admin/config` persists raw JSONB scalar numbers (`jsonb_typeof(value) = 'number'`) immediately reflected in `GET /api/admin/config`, `load_entitlement_config` (`GET /api/me/entitlement`), and `load_snapping_config_from_db`, while leaving existing `sessions.grace_until`, `route_usage`, committed graph geometry, and `RETRY` `uploads.ingestion_config_snapshot` untouched (verified real `T-014` re-ingestion honors the `20/20` snapshot while new uploads adopt updated `5/5` config); verified `422` rejection of `0`/`-1`/non-numeric `str`/`bool`/`NaN`/`Infinity`/missing/extra fields leaving DB unchanged, atomic full rollback of all 5 keys on mid-transaction PostgreSQL trigger failure, and zero secret or non-canonical key exposure.

#### 2.3 `T-020` — Backend Integration Checkpoint & Final OpenAPI Sync (`59416ea`, 663/663 Backend + 76/76 Frontend PASS)
- **Full Application Wiring & OpenAPI Parity:** Verified single wired `create_app()` mounts all 12 routers covering all 23 unique `(method, path)` operations (`0` duplicates, `0` shadowed paths) matching committed `backend/openapi.json` (`operationId`s, `tags`, 2xx responses, `requestBody` presence, and shared schemas) and generated `frontend/src/app/api-client/` (`codegen --check` exit 0, frontend `typecheck`/`lint`/`vitest` 76/76 PASS).
- **Middleware Ordering & Alembic Chain:** Verified `CSRFMiddleware` (outer) rejects cross-origin unsafe `POST /api/auth/login` probes with `403 CSRF_VALIDATION_FAILED` without consuming `RateLimitMiddleware` (inner) buckets, while valid same-origin bursts return `429 RATE_LIMITED` + `Retry-After`; verified single Alembic head `0002_production_schema`, 16 ORM tables on `Base.metadata`, and clean `upgrade head -> downgrade base -> upgrade head` round-trip on live PostGIS/pgRouting restoring all 16 tables, `edge_difficulty` view, `graph_metadata(id=1, revision=0)`, and all 5 canonical `app_config` rows.
- **End-to-End Cross-Module Smoke Flow:** Verified full 13-step user & admin journey through ONE wired `create_app()` (`/api/health`, `/api/config/public`, register/login/me, preferences, entitlement, upload validate/confirm, My Tracks, real `T-014` ingestion, viewport edges, edge rating, hybrid route, Hebrew map search, admin config/users/ETag `200 -> 304 ->` rating invalidation `-> 200`, and logout `-> 401`).

### 3. Batch 8 Reviews, Security Audits & Defect Log

- **Code Review Verdicts (`code-reviewer`):**
  - `T-017` & `T-018`: **APPROVED** (`#13`, 0 blocking defects across all 19 files).
  - `T-020`: **APPROVED** (`#22`, 0 defects across all checkpoint wiring, Alembic, and test-helper diffs).
- **Security Audit Verdicts (`security-auditor`):**
  - `T-017` & `T-018` (Mandatory Early Security Review): **APPROVED** (`#14`, 0 security findings — SQL parameterization, live-DB auth/RBAC, auth-first caching, zero PII/secret leakage, bbox/zoom DoS & bounded cache protections verified).
  - `T-020`: **APPROVED** (`#23`, 0 security findings — default `enable_csrf=True` + `enable_rate_limit=True`, outer CSRF -> inner RateLimit ordering, production docs suppression, and auth/RBAC across all 23 live routes verified).
- **Non-Blocking Observation:** Legacy `backend/app/search/router.py` (`T-030`) declares only `200`/`422` in its FastAPI decorator (runtime error handling and canonical `backend/openapi.json` from `app/contracts/openapi_app.py` are unaffected).
- **Batch 8 Defect & Strike Log:**
  - `T-017`: `0` production bugs (`0/2` QA strikes).
  - `T-018`: `0` production bugs (`0/2` QA strikes).
  - `T-020`: `0` production bugs (`0/2` QA strikes).
  - Debugger escalations: `0`.

---

## Batch 9A: Frontend Authentication, Bilingual Legal, 404 & Interactive Track Map (`T-021`, `T-022`)

### 1. `T-021` — Authentication Flows, Bilingual Legal Copy Guard & 404 Page (`qa-engineer`)

#### Verification Results

| Check | Command (run inside `frontend/`) | Result | Details |
|---|---|---|---|
| Scoped Vitest Suite (Dev + QA) | `npx vitest run src/app/features/auth src/app/features/legal src/app/features/not-found` | **PASS** | **`9/9` test files, `100/100` tests passed** (`30` developer unit tests + `70` independent QA tests across `auth-flows.qa.spec.ts`, `auth-static-audit.qa.spec.ts`, `legal-guard.qa.spec.ts`; `0` failed, `0` skipped) |
| Scoped ESLint | `npx eslint src/app/features/auth src/app/features/legal src/app/features/not-found` | **PASS** | Exit `0` (`0` errors, `0` warnings) |
| TypeScript Typecheck | `npm run typecheck` (`tsc --noEmit`) | **PASS** | Exit `0` (`0` errors) |
| AC-98 Legal Content Production Guard | `node src/app/features/legal/verify-legal-content.mjs` | **EXPECTED FAIL (Exit `1`)** | Correctly fails non-zero on shipped development placeholder copy in `he` + `en`; independent CLI subprocess tests verify exit `0` on approved 9-section bilingual copy and exit `1` on `he`-only/`en`-only sentinels, intro/title sentinels, `< 9` sections, empty section bodies, or missing `LEGAL_CONTENT_IS_PLACEHOLDER = false` |

#### AC Traceability & Audit Summary (`T-021`)
- **`AC-1`, `AC-2` (FR-001 Registration Validation & Live Checklist):** Audited `auth-validators.ts` against `backend/app/contracts/schemas.py::RegisterRequest` — exact parity on trimmed name length (`1..16`, rejecting 17-char & whitespace-only), email structure (`3..50`, rejecting missing `@`, double dots, spaces, control chars), username (`^[A-Za-z]{4,32}$`, rejecting digits like `user123`, underscores, Hebrew, 3/33 chars), and password (`^[A-Za-z0-9@$!%*?&]{4,16}$` with lower+upper+digit+special, rejecting 3/17 chars, missing classes, and disallowed `#`). Verified 5-item live checklist toggles independently, `Sign up` stays disabled until all 5 rules pass, and forced invalid submit sends zero HTTP requests.
- **`AC-3`, `AC-4` (Registration Submission & Distinct Error Mapping):** Verified default `preferred_language: 'he'` and `'en'` submission, name/email trimming, double-submit guard, navigation to `/login` on `succeed`, and distinct localized field/banner mapping for `USERNAME_TAKEN`, `EMAIL_TAKEN`, `VALIDATION_ERROR` (`422`), `RATE_LIMITED` (`429` with and without `Retry-After`), network/service errors (`0`/`503`), and `500` — clearing errors upon subsequent field edit without losing form values.
- **`AC-6`, `AC-12` (Navigation & Route Guards):** Verified `/login`, `/register`, and `/privacy-and-terms-of-use` cross-links in both `he` and `en`, and `AUTH_ROUTES` `guestGuard` protection.
- **`AC-7`, `AC-8` (Login Gating, Session & Anti-Enumeration):** Verified `Sign in` stays disabled when username is empty/whitespace-only or password is empty, double-submit sends one request, success updates `AuthStateService` and navigates to `/track-map`; verified byte-identical error DOM (`* Invalid username or password` + `Forgot password? contact support` `mailto:` via `HealthMonitorService.supportMailtoHref`) across unknown user (`401 INVALID_CREDENTIALS`), wrong password (`401 INVALID_CREDENTIALS`), and inactive account (`401`/`403 ACCOUNT_INACTIVE`), while `429` and `500` render distinct messages without the forgot-password link.
- **`AC-11` (Logout Resilience & Pending Revocation):** Verified `logoutPending` banner, attempt counter, manual retry invoking `AuthStateService.retryPendingLogout()` with `expected_session_id` (single in-flight guard, retry stays active on outage, clears banner & storage on server confirmation), and dismissible `localLogoutNotice` persisting dismissal across language switches.
- **`AC-49` (Global Spinner Scope):** Verified `LoadingOverlayService.show()` / `.track()` are never called during registration, login, or logout retry (`active() === false`).
- **`AC-50`, `AC-51`, `AC-98` (Public Bilingual Legal, Production Guard & 404):** Verified routed direct loads of `/privacy-and-terms-of-use` render all 9 matching `he` + `en` sections without auth guards and `routerLink="/login"` back links; verified `verify-legal-content.mjs` CLI exit codes across 12 positive/negative subprocess cases; verified routed `/non-existent-route` renders localized `"Page not found!"` and `routerLink="/"` return link.
- **`AC-109`, `AC-110`, `AC-112` (i18n Parity, Runtime RTL/LTR Switch & Logical CSS):** Verified zero hardcoded UI strings across all 4 component templates/TS files, 100% `assets/i18n/auth/{he,en}.json` key and `{{placeholder}}` parity, every referenced `auth.*`/`shared.*` key resolves in both languages, runtime `he` ↔ `en` flip preserves all typed inputs and flips `<html lang dir>`, CSS uses logical properties only, and all 4 component style blocks are strictly `< 4kB`.
- **`T-021` Defect & Strike Log:** `0` production bugs (`0/2` QA strikes, `0` debugger escalations).

### 2. `T-022` — Interactive Track Map, Hybrid Routing, Edge Rating, GPX 1.1 & Search (`qa-engineer`)

#### Verification Results

| Check | Command (run inside `frontend/`) | Result | Details |
|---|---|---|---|
| Scoped Map Vitest Suite (Dev + QA) | `npx vitest run src/app/features/map` | **PASS** | **`12/12` test files, `91/91` tests passed** (`21` developer tests + `70` independent QA tests across `gpx-exporter.qa.spec.ts` [13], `route-request.service.qa.spec.ts` [21], `edge-disambiguation.qa.spec.ts` [9], `map-static-audit.qa.spec.ts` [14], `map-search-bar.qa.spec.ts` [4], `track-map-page.qa.spec.ts` [9]; `0` failed, `0` skipped) |
| Scoped Map ESLint | `npx eslint src/app/features/map` | **PASS** | Exit `0` (`0` errors, `0` warnings) |
| Full Frontend Vitest Suite | `npm run test` (`vitest run`) | **PASS** | **`32/32` test files, `267/267` tests passed** (`76` core/shared baseline + `100` T-021 + `91` T-022; `0` failed, `0` skipped) |
| Full Frontend ESLint | `npm run lint` (`eslint .`) | **PASS** | Exit `0` (`0` errors, `0` warnings) |
| Full Frontend Typecheck | `npm run typecheck` (`tsc --noEmit`) | **PASS** | Exit `0` (`0` errors) |
| Full Frontend Production Build | `CI=true NG_CLI_ANALYTICS=false HOME=/tmp npm run build` (`ng build`) | **PASS** | Exit `0`, `0` warnings (`Initial total: 226.00 kB raw / 63.49 kB transfer`, all component style budgets satisfied) |

#### AC Traceability & Audit Summary (`T-022`)
- **`AC-16`, `AC-17` (Israel Default Map, Zoom Bounds & Geolocation):** Verified default center `(32.6, 35.0)`, zoom `13`, min zoom `7` / max zoom `16`; verified granted geolocation centers map and adds `'current-location'` marker, while denied, throwing, unavailable, or non-finite geolocation falls back silently with zero error banners.
- **`AC-18`, `AC-19`, `AC-20`, `AC-21` (3-Click Start/Finish, Read-Only Inputs & Clear All):** Verified active step highlight (`aria-current="step"`), `readonly` attribute on all four coordinate inputs, 3-decimal display (`toFixed(3)`) with full-precision `POST /api/routes` payload, 3rd click resetting Start and clearing Finish (`Create Track` disabled) while retaining the previously drawn route & `Create GPX File`, and always-enabled `Clear All` clearing Start, Finish, current-location marker, temporary search marker, search bar, route polyline, and inputs.
- **`AC-22`, `AC-23`, `AC-29`, `AC-49`, `AC-66`, `AC-82`, `AC-88` (Route Gating, Spinner, Replay & Error Handling):** Verified `Create Track` gating across entitled/locked/0-pt/1-pt/2-pt states, AC-66 lock banner (`1` upload needed + `/my-tracks?upload=1` CTA), immediate clearing of old route on start, `LoadingOverlayService.track()` activation and release on 200/error/unsubscribe, double-click suppression, RFC 4122 UUID v4 `request_id` reuse on ambiguous failures (`status 0`, `500`/`502`/`503`/`504`, `TimeoutError`, `AbortError`, `409 REQUEST_IN_FLIGHT`) recovering `replayed: true` even when entitlement reads `allowed: false`, and fresh UUID generation on endpoint change, `reset()`, `200`, `409 REQUEST_ID_EXPIRED`/`RESERVATION_EXPIRED`/`REQUEST_ID_CONFLICT`, `403`, `429`, and `422`; verified zero partial route geometry and disabled `Create GPX File` on failure.
- **`AC-31`, `AC-32`, `AC-108` (Zero Excluded Metrics, Difficulty Legend & Coming Soon):** Verified zero distance/duration/elevation/overall-difficulty metrics in UI or catalogs, persistent `<ot-difficulty-legend [showExternalConnectorNote]="true" />`, `save_route` Coming Soon shown only after valid route generation alongside `add_waypoint` and `ai_route_planner`, with zero HTTP calls on click.
- **`AC-35`, `AC-36`, `AC-37` (Client-Side GPX 1.1 Export):** Verified GPX 1.1 `xmlns` + `xsi:schemaLocation`, OnTrack `<metadata>`, single `<trk>` / `<trkseg>`, boundary-seam deduplication, full lat/lng precision, `<ele>` emitted strictly for finite numbers (including `0`/`-0`/negative/float) and omitted for `undefined`/`null`/`NaN`/`±Infinity`/non-numbers, XML escaping, `route.gpx` download with zero HTTP requests, disabled state without valid route, and continued export availability after subsequent eligibility loss while new `Create Track` is blocked.
- **`AC-74`, `AC-76`, `AC-87`, `AC-97` (Rate Trails Mode, Viewport Bbox, Truncation & Edge Disambiguation):** Verified strict `Plan Route` vs `Rate Trails` separation (rate clicks never mutate Start/Finish; plan mode ignores `edgeSelect` and skips viewport fetches), `network_layer_min_zoom` gating from `/api/config/public`, exact `west,south,east,north` `bbox` query order, `viewport-truncated-hint` on `truncated: true` and `422 VIEWPORT_TOO_LARGE`, `mergeRatableEdges` deduplicating viewport ACTIVE edges + route `network` segments while excluding `external` segments, zoom-aware ~20px hit tolerance opening `EdgeDisambiguationDialogComponent` on `>= 2` matches and `EdgeRatingDialogComponent` on single match, immediate color/difficulty update across viewport + route on `PUT` save, and prior state retention on `429`/`500` failure.
- **`AC-104`, `AC-105`, `AC-106`, `AC-107` (Bilingual Location Search):** Verified cross-language `"חיפה"` and `"Mount Carmel"` searches usable without route entitlement, 300ms debounce + `distinctUntilChanged` + `switchMap` stale-request cancellation, empty/ambiguous/`503` (with working retry)/`429` feedback, non-interfering `'search'` marker on result select, explicit `Set as Start`/`Set as Finish` adoption, and `Clear All` cleanup.
- **`AC-109`, `AC-110`, `AC-112` (i18n Parity, Runtime RTL/LTR & Logical CSS):** Verified zero hardcoded UI strings across all 4 map components, 100% `assets/i18n/map/{he,en}.json` key and `{{placeholder}}` parity, all referenced `map.*`/`shared.*` keys resolve in both languages, runtime `he` ↔ `en` preserves markers/route/mode, and CSS uses logical properties exclusively.
- **`T-022` Defect & Strike Log:** `0` production bugs (`0/2` QA strikes, `0` debugger escalations; helper `qa-map-units` integrated & killed cleanly).

### 3. Batch 9A Final Review, Security Audit & Post-Review Verification Sign-Off (`T-021`, `T-022`)

- **Post-Review `T-022` Fixes Verified (`dev-map-2`, `#31`):**
  - Unified `MapSearchBarComponent` search stream (`searchTrigger$` + `debounce` + pre-`switchMap` `filter` + `lastExecutedTerm` reset) eliminating duplicate `Enter` requests, post-`clear()` re-search suppression, delayed wipes, and whitespace-edit cancellations.
  - Registered `DestroyRef.onDestroy` in `TrackMapPageComponent` to reset singleton `RouteRequestService` on unmount and guard async `getCurrentPosition` callbacks against post-destroy writes.
  - Updated `mergeRatableEdges` to preserve fresher viewport `avgDifficulty`/`displayLevel` while setting `onActiveRoute: true`; re-emitted `viewportFetch$` on `network_layer_min_zoom` config updates in `'rate'` mode; added `i18n.hasKey(...)` fallback to `shared.errors.INTERNAL_ERROR` across map/search/rating/route error paths; stripped XML 1.0 illegal control characters in `gpx-exporter.ts::escapeXml` while preserving `\t`/`\n`/`\r`.
  - **Final Verification (`frontend/`):** `npx vitest run src/app/features/map` **PASS (`12/12` files, `94/94` map tests)**; `npm run test` **PASS (`32/32` files, `270/270` total frontend tests)**; `npm run lint` **PASS (`0` errors, `0` warnings)**; `npm run typecheck` **PASS (`0` errors)**; `CI=true NG_CLI_ANALYTICS=false HOME=/tmp npm run build` (`ng build`) **PASS** (`Initial total: 226.00 kB raw / 63.49 kB est. transfer`).
- **Final Gate Sign-Offs (Batch 9A — `T-021` & `T-022`):**
  - **`code-reviewer` (`#35`):** **APPROVED** (`0` blocking findings; non-blocking follow-ups carried forward to `T-025`/`T-029`).
  - **`security-auditor` (`#33`):** **APPROVED** (`0` blocking findings; `0` Critical / `0` High / `0` Medium; static XSS/storage/XML/error-leakage and strict file-ownership audits clean).

---

## Batch 9B: Frontend Track Upload, My Tracks, Admin Area & Frontend Integration Checkpoint (`T-023`, `T-024`, `T-025`)

**QA Engineer:** `qa-engineer`  
**Branch:** `batch-9b-fe-upload-my-tracks-admin-and-checkpoint`  
**Landed Atomic Checkpoint Commits:**
- `T-023`: `f0688fd` (Frontend Track Upload Modal & Personal Page `My Tracks`)
- `T-024`: `5ee48bf` (Frontend Admin Area: Config, Repository Map, Users Directory, Batch Import & Playground)
- `T-025`: `43190a8` (Frontend Integration Checkpoint: `OtAppShellComponent` Wiring, Lazy Route Registration & Full Build Verification)

### 1. Combined Batch 9B Verification Results

| Check | Command (run inside `frontend/`) | Result | Details |
|---|---|---|---|
| `T-023` Scoped Vitest Suite (`#11`) | `npx vitest run src/app/features/upload src/app/features/my-tracks` | **PASS** | **`6/6` test files, `34/34` tests passed** (`20` dev + `14` QA across `upload-modal.qa.spec.ts` [9] & `my-tracks-page.qa.spec.ts` [5]; `0` failed, `0` skipped) |
| `T-024` Scoped Vitest Suite (`#15`) | `npx vitest run src/app/features/admin` | **PASS** | **`9/9` test files, `34/34` tests passed** (`26` dev + `8` QA in `admin-features.qa.spec.ts`; expanded to `36` after `#18` auth-cache purge tests, `70/70` combined `T-023`+`T-024` in `#23`/`#26`) |
| `T-025` Full Frontend Vitest Suite (`#31`) | `npm test` (`vitest run`) | **PASS** | **`48/48` test files, `344/344` tests passed** (includes `app.component.spec.ts`, `app.routes.qa.spec.ts` [3 cross-feature integration tests], and 5-scope `he`/`en` key + `{{placeholder}}` parity across `shared`, `auth`, `map`, `upload`, `admin`) |
| Full Frontend TypeScript Typecheck (`#31`) | `npm run typecheck` (`tsc --noEmit`) | **PASS** | Exit `0` (`0` errors) |
| Full Frontend ESLint (`#31`) | `npm run lint` (`eslint .`) | **PASS** | Exit `0` (`0` errors, `0` warnings) |
| Full Frontend Production Build (`#31`) | `CI=true HOME=/tmp npm run build` (`ng build`) | **PASS** | Exit `0` (`dist/ontrack`, initial `343.84 kB` raw / `94.13 kB` est. transfer; all `6` lazy feature chunks emitted cleanly: `admin-routes`, `map-routes`, `my-tracks-routes`, `auth-routes`, `legal-routes`, `not-found-routes`; zero warnings on `T-023`/`T-024`/`T-025`) |
| `AC-98` Legal Placeholder Guard (`#31`, `#34`) | `node src/app/features/legal/verify-legal-content.mjs` | **EXPECTED FAIL (Exit `1`)** | `[AC-98 FAIL]` confirms placeholder guard blocks production release while `LEGAL_CONTENT_IS_PLACEHOLDER = true` and placeholder `he`/`en` sections remain |
| Nginx SPA Fallback Verification (`#28`, `#31`) | Audited `nginx/nginx.conf` (`L133–L139`) | **PASS** | `root /usr/share/nginx/html; index index.html; location / { try_files $uri $uri/ /index.html; }` serves HTTP `200` SPA fallback on direct refresh of `/privacy-and-terms-of-use` and `/404` |

### 2. Per-Task Coverage & AC Traceability

#### 2.1 `T-023` — Track Upload Modal & Personal Page `My Tracks` (`f0688fd`, 6/6 files, 34/34 PASS, `#11`)
- **`AC-32`, `AC-49`, `AC-53`–`AC-58`, `AC-91`, `AC-94` (Upload Modal & Confirm Flow):** Verified responsive `<ot-dialog [mobileFullScreen]="true">`, full server validation error feedback & file replacement, multi-segment `<trkseg>` gap preservation (`buildPreviewPolylines` + `fitBounds`), mandatory overall difficulty `1–3` with no default, strict `{ overall_difficulty }`-only `POST /api/uploads/{id}/confirm` (`202`), UUID `Idempotency-Key` reuse per `(upload_id, overall_difficulty)` and regeneration on draft/difficulty change or `IDEMPOTENCY_KEY_MISMATCH`, `409 DUPLICATE_UPLOAD`, `409`/`429 DRAFT_LIMIT_EXCEEDED`, `429 RATE_LIMITED` (`Retry-After`), `503 STORAGE_FAILURE`, best-effort `DELETE /api/uploads/{id}` on cancel/close/file-replace, immediate `202` entitlement unlock, and zero global spinner (`LoadingOverlayService` inactive).
- **`AC-61`, `AC-68`, `AC-73`, `AC-88`, `AC-100`–`AC-102`, `AC-108`–`AC-110`, `AC-112` (`My Tracks` Page, Polling & i18n/RTL):** Verified `?upload=1` auto-open from `/track-map` CTA with `replaceUrl` clear, non-draft submissions list (`PENDING`/`PROCESSING`/`RETRY`/`ACTIVE`/`REJECTED`/`TECHNICAL_FAILED`), `ACTIVE`-only contribution level boundaries (`0, 5, 6, 9, 10, 19, 20, 35`) hiding next-level target at `Trail Master`, immediate `AuthStateService.updateContributionLevel(...)` navbar sync, auto-stopping `timer`+`switchMap` polling (`4500 ms` via `MY_TRACKS_POLL_INTERVAL_MS`) active only while in-flight statuses exist, friendly localized rejection & technical-delay notices (never exposing `safe_error_message` or stack traces), zero-HTTP `<ot-coming-soon featureKey="my_routes" />`, verbatim `<bdi dir="ltr">` filenames, 100% `he`/`en` parity, runtime RTL/LTR toggle preserving state, logical CSS, and `< 4096 B` component style budgets.

#### 2.2 `T-024` — Frontend Admin Area & Route Playground (`5ee48bf`, 9/9 files, 34/34 QA + 36/36 post-audit PASS, `#15`, `#23`, `#26`)
- **`AC-13`, `AC-46`–`AC-47`, `AC-77` (Admin Guard & Runtime Configuration):** Verified `adminGuard` redirects `regular` users to `/track-map` (zero `/api/admin/*` calls) and guests to `/login`; verified all 5 config fields enforce exact backend Pydantic bounds (`[1,10000]`, `(0,10000]`, `(0,10000]`, `[0,10000]`, `[0,8760]`), reject invalid strings (`"abc"`), `NaN`/`±Infinity`/non-integers/out-of-range values client-side, preserve saved state on failed save, expose zero secrets, and avoid global spinner.
- **`AC-32`, `AC-39`–`AC-41`, `AC-49` (Repository Map & Auth-Scoped ETag Cache):** Verified `Load all tracks` (bold dashed polylines `weight: 6`, `dashArray: '10 6'`, colored strictly by `displayLevel`) and `Load all points` (circular `'node'` markers + zoom-scaled Web Mercator nearest-node click popup showing `node_id`, 6-decimal `lat`/`lng`, finite `0`/negative Dead Sea `ele`, hiding `null` `ele`), RFC 7946 `[lng, lat]` swap, `ETag`/`If-None-Match` `304` cache hit handling (`HttpResponse` & `HttpErrorResponse`) + `200` invalidation, `AuthStateService`-scoped cache & layer purge on logout/role switch/`401`/`403`, and `LoadingOverlayService.track(...)` activation/release strictly on `Load all tracks`, `Load all points`, and Playground `Create Track`.
- **`AC-38`, `AC-42`–`AC-43`, `AC-109`–`AC-110`, `AC-112` (Users Directory, Batch Import & Playground):** Verified read-only 6-column Users Directory (`ID`, `Username`, `First name`, `Last name`, `Email`, `User type`, verbatim `<bdi>`, zero `password_hash`/`created_at`), Cloud & Server local Batch Import triggers (`202` ack, `409 BATCH_IMPORT_ALREADY_RUNNING`, no global spinner), dedicated Playground `createRoute({ ..., include_diagnostics: true })` honoring admin entitlement exemption (zero `/api/me/entitlement` calls) with `<ot-difficulty-legend [showExternalConnectorNote]="true" />` and full `RouteDiagnosticsSchema` panel, 100% `he`/`en` parity, logical CSS, and `< 4096 B` component style budgets.

#### 2.3 `T-025` — Frontend Integration Checkpoint (`43190a8`, 48/48 files, 344/344 PASS, `#31`)
- **Shell, Lazy Routes & Cross-Feature Integration (`AC-12`, `AC-13`, `AC-38`, `AC-50`, `AC-51`, `AC-58`, `AC-98`, `AC-100`, `AC-109`, `AC-110`):** Verified `provideOnTrackCore()` + `provideRouter(routes, withComponentInputBinding())` in `app.config.ts` and root `OtAppShellComponent` (`data: { useRouterOutlet: true }`) wrapping default `'' -> 'login'`, lazy `AUTH_ROUTES` (`guestGuard`), `authGuard`-protected `MAP_ROUTES` (`track-map`) & `MY_TRACKS_ROUTES` (`my-tracks`), `adminGuard`-protected `ADMIN_ROUTES` (`admin`), and public lazy `LEGAL_ROUTES` (`privacy-and-terms-of-use`) & `NOT_FOUND_ROUTES` (`404`, `**`). Verified full `T-022 -> T-023` `/track-map` entitlement lock CTA -> `/my-tracks?upload=1` modal confirm -> live navbar contribution badge sync (`explorer -> adventurer`), deep-link role guards, clean-profile Hebrew RTL default + runtime `rtl <-> ltr` toggle, 5-scope i18n parity, production build with 6 lazy chunks, `AC-98` placeholder guard exit `1`, and `nginx/nginx.conf` SPA fallback.

### 3. Batch 9B Pragmatic Assumptions, Remediations, Reviews & Security Sign-Offs

- **Documented Pragmatic Assumptions (`#3`, `#6`, `#8`):**
  1. **Zero Cross-Feature Edits (`#3`):** `OtMapComponent` (`shared/map/`) was left untouched; admin repository node selection uses zoom-scaled Web Mercator nearest-node hit-testing on `(mapClick)`, and `/track-map -> /my-tracks?upload=1` connects `T-022` and `T-023` via query params without editing `features/map/`. `OtAppShellComponent` mounts globally via route `data: { useRouterOutlet: true }` without editing `app.component.ts` or `core/shell/`.
  2. **Upload Modal & `My Tracks` Ergonomics (`#6`):** `UploadModalComponent` accepts optional `[maxUploadMb]` input rather than issuing an unsolicited `getPublicConfig()` call on mount; `TECHNICAL_FAILED` always renders the localized `upload.myTracks.technicalDelayMessage` (never raw `safe_error_message`) for full `he`/`en` localization and zero stack-trace leakage; `deleteUploadDraft` fires on explicit cancel/close or file replacement rather than `ngOnDestroy` to avoid spurious teardown requests.
  3. **Admin Config Inputs & Root ETag Cache (`#8`):** Admin configuration fields use `type="text"` with `inputmode="numeric"`/`"decimal"` and strict finite-number/integer validators so non-numeric inputs (e.g., `"abc"`, `AC-47`) can be typed and cleanly rejected client-side across jsdom and real browsers; `AdminNetworkCacheService` is `providedIn: 'root'` so ETag caches survive admin tab switches while strictly scoped and purged via `AuthStateService` lifecycle (`#18`/`#23`).
  4. **Headless Map Adapter & Standalone `AC-98` Script (`#3`):** `OtMapComponent` continues using `HeadlessCanvasMapAdapter` by default until Leaflet is installed/wired via `OT_LEAFLET_FACTORY` (`T-001`/`T-029`), and `verify-legal-content.mjs` remains standalone until `package.json` `build` is updated in `T-029`/CI.
- **Remediated QA, Security & Review Findings (`#9`, `#13`, `#18`, `#19`):**
  - **`T-023` QA (`#9`, Strike 1/2 -> Fixed & Verified `#11`):** Resized `.ot-upload-preview__map` from `14rem` to `min-block-size: 18rem; block-size: 18rem;` to prevent `OtMapComponent` overflow onto `<ot-difficulty-legend>`, and guarded `MyTracksPageComponent.rejectionReasonKey()` with `i18n.hasKey(...)` falling back to `upload.rejections.UNKNOWN`.
  - **`T-024` QA (`#13`, Strike 1/2 -> Fixed & Verified `#15`):** Added `resolveAdminErrorKey(i18n, err)` across all 5 admin pages so unrecognized server/proxy error codes fall back to `shared.errors.INTERNAL_ERROR` instead of leaking raw `shared.errors.*` keys.
  - **`T-024` Security Audit (`#18` `SECURITY_BLOCK` -> Fixed & Verified `#23`):** Bound `AdminNetworkCacheService` cache entries and lifecycle to `AuthStateService` `(sessionId, userId, isAdmin)` via `effect()` + synchronous `reconcileAuthScope()`, added cache purge on `401`/`403`, and cleared rendered map layers/popups/status in `AdminRepositoryMapPageComponent` on `401`/`403` with unit tests.
  - **`T-023` Code Review (`#19` `CHANGES_REQUESTED` -> Fixed & Verified `#26`):** Compacted inline styles in `upload-modal.component.ts` (`3,191 B`) and `my-tracks-page.component.ts` (`3,652 B`) strictly under the `4096 B` `anyComponentStyle` budget while preserving logical CSS and `min-block-size: 18rem`, and tightened `upload-static-audit.spec.ts` assertion to `< 4096`.
  - **Debugger Escalations:** `0`.
- **Final Gate Sign-Offs (Batch 9B — `T-023`, `T-024`, `T-025`):**
  - **`security-auditor`:** **SECURITY_PASS** on `T-023` & `T-024` (`#23`) and **SECURITY_PASS** on `T-025` (`#34`) — `0` blocking findings across XSS/DOM safety, untrusted uploads, secret/PII non-exposure, auth-scoped cache isolation, CSRF, route guards, and `AC-98` guard verification.
  - **`code-reviewer`:** **APPROVED** on `T-023` & `T-024` (`#26`) and **APPROVED** on `T-025` (`#35`) — `0` blocking findings.
- **Non-Blocking Observations Carried Forward (`#23`, `#28`, `#31`, `#34`, `#35`):**
  - Pre-existing `11`-byte component style budget warning on `T-022`'s `frontend/src/app/features/map/track-map-page.component.ts` (`4.01 kB` vs `4.00 kB` budget, outside Batch 9B owned paths).
  - `frontend/src/app/features/legal/verify-legal-content.mjs` is verified standalone and should be chained into the production `build` script / CI pipeline in `T-029`.
  - `AdminPlaygroundPageComponent.branchKey`/`costModeKey` safely interpolate server enum keys; adding an `i18n.hasKey(...)` fallback in a future cleanup will keep UI resilient to future backend enum additions.

---

## Batch 10 (`T-026`): Full-System Automated QA Suite & Data Privacy Verification

**QA Engineer:** `qa-engineer`  
**Branch:** `batch-10-e2e-privacy-qa-security-and-ops-docs` (base commit `66d1948` — Leaflet map adapter integration + uncommitted `T-026` test suites & coordinator-approved fixes)  
**Scope:** Independent full-system verification of `T-026` — Backend Cross-API Privacy & RBAC Integration Suite (`backend/tests/integration/test_privacy_authz.py`), Full Backend Regression Suite (Unit + Live PostGIS/pgRouting Integration + POC), Frontend Static/Unit/i18n/Build/Legal-Guard Verification, Playwright 3-Profile E2E Suite (`frontend/e2e/*.spec.ts`), and Complete `AC-1`–`AC-112` Implementation-Readiness Traceability Matrix.

### 1. Independent Verification Execution Matrix

| Check | Exact Command | Result | Counts & Timing Evidence |
|---|---|---|---|
| Privacy & Authz Lint | `backend/.venv/bin/ruff check backend/tests/integration/test_privacy_authz.py` | **PASS** | `All checks passed!` (exit `0`) |
| Backend Privacy & Authz Integration Suite (Live PostGIS/pgRouting) | `backend/.venv/bin/pytest backend/tests/integration/test_privacy_authz.py -v` | **PASS** | **`8 passed`**, `0 failed`, `0 skipped`, `2 warnings` in **`104.42s`** (`0:01:44`) against `pgrouting/pgrouting:16-3.5-3.7` |
| Full Backend Suite (Unit + Live PostGIS/pgRouting Integration + POC) | `cd backend && .venv/bin/pytest -q` | **PASS** | **`794 passed`**, `0 failed`, `0 skipped`, `4 warnings` in **`318.42s`** (`0:05:18`) — breakdown: `563` unit (`tests/unit`) + `108` live PostGIS/pgRouting integration (`tests/integration`) + `123` POC (`tests/poc`) |
| Frontend TypeScript Typecheck (`strict`) | `cd frontend && npm run typecheck` (`tsc --noEmit`) | **PASS** | Exit `0`, **`0 errors`** |
| Frontend ESLint | `cd frontend && npm run lint` (`eslint .`) | **PASS** | Exit `0`, **`0 errors`**, **`0 warnings`** |
| Frontend Vitest Unit & 5-Scope i18n Parity Suite (Default Timeout) | `cd frontend && npm test` (`vitest run`) | **PASS** | **`49/49` test files, `345/345` tests passed**, `0 failed`, `0 skipped` in **`71.68s`** under default `5000ms` timeout (includes 5-scope `he`/`en` i18n parity across `core/i18n`, `auth`, `map`, `upload`, `admin` [`15` tests]; `app.routes.qa.spec.ts` passed `3/3` in `4276ms` — see timing note below) |
| Frontend Production Build & CSP Check | `cd frontend && CI=true HOME=/tmp npm run build` (`ng build`) | **PASS** | Exit `0` in **`17.002s`** (`Initial total: 518.53 kB` raw / `137.36 kB` est. transfer + 6 lazy feature chunks: `admin-routes`, `map-routes`, `my-tracks-routes`, `auth-routes`, `legal-routes`, `not-found-routes`); verified `frontend/dist/ontrack/browser/index.html` emits CSP-safe `<link rel="stylesheet" href="styles-LEGWW6KV.css">` with zero inline `onload=` (3 non-blocking warnings: Leaflet initial budget `+18.53 kB`, pre-existing `11 B` `track-map-page.component.ts` style budget, and Leaflet CommonJS notice) |
| `AC-98` Bilingual Legal Placeholder Guard | `node frontend/src/app/features/legal/verify-legal-content.mjs` | **EXPECTED FAIL (Exit `1`)** | `[AC-98 FAIL]` cleanly blocks production release while `LEGAL_CONTENT_IS_PLACEHOLDER = true` and placeholder sentinel copy remains in `he` (`#1–#9`) and `en` (`#1–#9`) |
| Playwright 3-Profile E2E Suite (Desktop + Emulated Mobile Touch) | `cd frontend && npm run e2e` (`playwright test`) | **PASS** | **`84 passed`**, `0 failed`, `0 skipped` in **`3.0m`** across all 3 device profiles (`28` tests × `3` projects: `desktop-chrome` `1280×800` **`28/28`**, emulated `mobile-android-chrome` Pixel 7 touch `360×740` **`28/28`**, emulated `mobile-ios-safari` iPhone 13 WebKit touch **`28/28`**). *Emulated mobile only — real-device Android/iOS verification remains `PENDING_HUMAN_GATE` (`T-029`).* |

### 2. Test Quality Audit & Non-Blocking Observations

- **Backend Privacy & Authz Audit (`backend/tests/integration/test_privacy_authz.py`, `8/8 PASS`):**
  - Runs against the single wired `create_app(..., enable_csrf=True, enable_rate_limit=False)` and live PostGIS/pgRouting Testcontainers with Alembic `upgrade head`.
  - Confirmed genuine, unweakened assertions across: recursive JSON key + case-insensitive substring PII scan (`AC-93`) covering uploader/rater/viewer/Trail Master/admin names, emails, usernames, filenames, Argon2 hashes, and raw session tokens across `/api/network/edges`, `/api/network/edges/{id}/rating`, `/api/routes` (including `system`-only `diagnostics`), and `/api/admin/network/{edges,nodes}`; all `19` protected guest route calls returning `401 UNAUTHORIZED` (`AC-13`); both `regular` and `Trail Master` (`25 ACTIVE`, `regular`) blocked with `403` across all `6` `/api/admin/*` endpoints including valid admin `If-None-Match` ETags (`AC-13`, `AC-41`, `AC-103`) and cross-user draft confirm/delete isolation; strictly unweighted `Trail Master` + `Explorer` rating (`mean = 2.0`) and identical route geometry (`AC-103`); exact 6-field `GET /api/admin/users` projection (`AC-42`); env secrets (`ORS_API_KEY`, `GRAPHHOPPER_API_KEY`, `SMTP_PASSWORD`, `SMTP_USERNAME`, DB password) + stray DB `app_config` row never exposed on `/api/health`, `/api/config/public`, `/api/admin/config`, or `422` errors (`AC-47`); exact `403 ROUTE_NOT_ALLOWED` vs `401 SESSION_REVOKED`/`SESSION_EXPIRED` vs `403 ACCOUNT_INACTIVE` + anti-enumeration `401 INVALID_CREDENTIALS` (`AC-70`, `AC-8`); and caller-only `GET /api/me/uploads` excluding `DRAFT`s while scrubbing both real `_FailingStorageAdapter` errors and poisoned stack-trace/`File "..."` rows (`AC-73`).
- **Frontend Playwright E2E Audit (`frontend/e2e/*.spec.ts` + `helpers/{mock-api,ui-helpers}.ts`, `84/84 PASS`):**
  - Confirmed genuine assertions with zero weakened checks across all 7 spec files (`smoke.spec.ts`, `auth.spec.ts`, `health-and-i18n.spec.ts`, `map-planning.spec.ts`, `map-rating-and-search.spec.ts`, `upload-and-my-tracks.spec.ts`, `admin.spec.ts`): clean-profile Hebrew (`he`, `dir="rtl"`) default + zero-reload English (`en`, `dir="ltr"`) toggle preserving form state, strict `document.documentElement.scrollWidth <= window.innerWidth` overflow checks and zero-raw-i18n-key regex scans across desktop + emulated Android/iOS, real Leaflet canvas (`data-map-engine="leaflet"`, `.leaflet-container`) + Israel Hiking tile stubbing, geolocation granted vs denied, 3-click Start/Finish + read-only 3-decimal display + full-precision `POST /api/routes`, lost-response `request_id` replay, client-side GPX 1.1 download XML inspection with `0` HTTP requests surviving eligibility loss, `Plan Route` vs `Rate Trails` separation + nearby-edge disambiguation (`AC-97`) on desktop & mobile touch, multi-tab `logout_pending` + reload non-restoration + manual retry (`AC-11`), upload multi-segment preview + `PENDING -> ACTIVE` polling + verbatim UGC filenames + Trail Master badge, and admin Config/Map/Users/Imports/Playground flows.
  - Note on WebKit mocked `304`: Playwright WebKit cannot fulfill mocked HTTP `304` responses via `page.route()`; `admin.spec.ts` still verifies outbound `If-None-Match` ETag headers across all 3 profiles (`desktop-chrome`, `mobile-android-chrome`, `mobile-ios-safari`), verifies UI `304` cache-hit indicators on Chromium desktop & mobile, and live HTTP `304` revalidation is verified against FastAPI in `test_admin.py` and `test_privacy_authz.py`.
- **Non-Blocking Audit Observations:**
  1. **`app.routes.qa.spec.ts` Cold-Transform Timing (`npm test`):** Passed cleanly under default `5000ms` timeout (`3/3` in `4276ms`) in an uncontended run, though Test 1 can approach/exceed `5000ms` under heavy CPU load due to cold Vite lazy-route compilation (`#31`). Recommend keeping CI uncontended or setting a per-test timeout (`15000ms`) in a follow-up.
  2. **E2E Mock Contribution Threshold (`frontend/e2e/helpers/mock-api.ts:109`):** `computeContributionLevel()` uses `activeCount >= 3` for `Adventurer` rather than the frozen `AC-101` boundary `>= 6`. Existing E2E assertions test counts `0`, `1`, and `22` (unaffected), and exact `0, 5, 6, 9, 10, 19, 20, 35` boundaries are proven in backend (`test_contracts.py`, `test_auth.py`, `test_uploads_entitlement.py`) and frontend unit suites (`my-tracks-page.qa.spec.ts`). Aligning `mock-api.ts` to `>= 6` is recommended in a follow-up cleanup.
  3. **Bare Single-Line POSIX Path Sanitization (`#6`, `backend/app/tracks/service.py:104`):** Real worker failures never write raw storage paths into `uploads.safe_error_message` (verified via `_FailingStorageAdapter`), though `_UNSAFE_MESSAGE_PATTERN` would allow a bare single-line path without stack-trace/exception tokens if written directly to DB outside the worker — flagged for `security-auditor` awareness.
  4. **Production Worker Entrypoint Wiring (`#3`):** `docker-compose.yml` still invokes `python -m app.workers.placeholder`, and live `app/workers/app.py` task-handler registration for the standalone worker container remains tracked for pre-production (`T-028`/`T-029`). All worker ingestion, batch, lease, heartbeat, fencing, and recovery handlers are verified live via `test_ingestion_batch.py`, `test_worker_recovery.py`, and `test_privacy_authz.py`.

### 3. Production Defects Discovered & Resolved During Batch 10 E2E (`#3`, `#13`, `#22`, `#31`)

| # | Area / File(s) | Root Cause Discovered | Resolution & Independent Verification |
|---|---|---|---|
| **CSP Fix (`#3`)** | `frontend/angular.json` | Angular 19 production default `optimization.styles.inlineCritical: true` emitted `<link rel="stylesheet" ... media="print" onload="this.media='all'">`, which `nginx/nginx.conf` CSP (`script-src 'self'`) blocks, breaking Leaflet CSS in production. | Set `optimization.styles.inlineCritical: false` under `configurations.production`. Verified `CI=true HOME=/tmp npm run build` emits clean `<link rel="stylesheet" href="styles-LEGWW6KV.css">` with zero inline `onload=`. |
| **Bug 1 (`#13`, `#31`)** | `app-shell.component.ts`, `login-page.component.ts`, `register-page.component.ts`, `legal-page.component.ts`, `not-found-page.component.ts`, `health-monitor.service.ts` | `withComponentInputBinding()` in `app.config.ts` called `setInput(key, undefined)` for omitted route `data` keys, overwriting `input<boolean>(true)` defaults (`autoStartHealthMonitor`, `showLanguageSelector`) with `undefined`, disabling `GET /api/health` polling (`AC-48`) and `/api/config/public` `support_email` fetch (`AC-8`). | Added `{ transform: (v: boolean \| undefined) => v ?? true/false }` on routed boolean inputs and moved `HealthMonitorService` immediate check + 60s timer outside `NgZone` (re-entering per tick). Verified green in `auth.spec.ts`, `health-and-i18n.spec.ts`, and Vitest (`345/345`). |
| **Bug 2 (`#13`, `#31`)** | `shared/map/map.component.ts`, `shared/ui/dialog/dialog.component.ts`, `shared/ui/loading-overlay/loading-overlay.component.ts` | `.ot-dialog-container` (`z-index: 900`) rendered beneath unisolated Leaflet controls (`.leaflet-top`/`.leaflet-bottom`) and `.ot-map-mode-bar` (`z-index: 1000`), causing mobile taps on `save-edge-rating-btn` and `edge-disambiguation-list` to be intercepted (`AC-76`, `AC-97`). | Added `isolation: isolate; z-index: 0;` to `.ot-map-wrapper`, raised `.ot-dialog-container` to `z-index: 1100`, and raised `.ot-loading-overlay` to `z-index: 1200`. Verified green across `mobile-android-chrome` (`28/28`) and `mobile-ios-safari` (`28/28`). |
| **Bug 3 (`#22`, `#31`)** | `features/map/track-map-page.component.ts` | Bare `OT_GEOLOCATION` `InjectionToken` without a root factory caused `inject(OT_GEOLOCATION, { optional: true })` to always return `null` in production, making `navigator.geolocation` unreachable dead code (`AC-16`/`AC-17`). | Added `providedIn: 'root'` factory returning `navigator.geolocation` (while keeping test `useValue: null` overrides intact) and invoked `getCurrentPosition` outside `NgZone` (re-entering on callback). Verified green across all 3 Playwright browsers (`map-planning.spec.ts`) and Vitest (`345/345`). |

- **Batch 10 QA Strike & Escalation Summary:** `0/2` QA strikes needed after `dev-privacy` (`#6`) and `dev-e2e` (`#31`) delivered; `0` debugger escalations.

### 4. Complete `AC-1`–`AC-112` Implementation-Readiness Traceability Matrix

Legend: **`PASS`** = verified by automated unit, live PostGIS/pgRouting integration, and/or Playwright 3-profile E2E suites; **`PENDING_HUMAN_GATE`** = requires external human/production inputs in Gate 7 (`T-028`) or Gate 8 (`T-029`) per `docs/SPEC.md` Section 8.

| AC | Requirement Summary | Verification Evidence (Layers & Suites) | Status |
|---|---|---|---|
| **AC-1** | Live 5-item registration checklist & button gating | FE Unit (`auth-flows.qa.spec.ts`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-2** | Strict client & server field/password validation | BE Unit + Live Int (`test_auth.py`, `test_contracts.py`) + FE Unit (`auth-validators.spec.ts`) | **PASS** |
| **AC-3** | Successful registration flow (`regular`, redirect `/login`) | BE Live Int (`test_auth.py`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-4** | Distinct duplicate username & case-insensitive email errors | BE Live Int (`test_auth.py`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-5** | Argon2id password hashing & zero hash/password exposure | BE Live Int (`test_auth.py`, `test_privacy_authz.py`) | **PASS** |
| **AC-6** | Registration & login nav + legal links | FE Unit (`auth-flows.qa.spec.ts`) + Playwright 3-profile (`smoke.spec.ts`, `auth.spec.ts`) | **PASS** |
| **AC-7** | Login gating, session creation & immediate navbar update | FE Unit (`auth-flows.qa.spec.ts`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-8** | Anti-enumeration error, `inactive` block & support `mailto:` | BE Live Int (`test_auth.py`, `test_privacy_authz.py`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-9** | Configurable session expiration (`401` / `/login`) | BE Live Int (`test_auth.py`, `test_privacy_authz.py`) + FE Unit (`interceptors.spec.ts`) | **PASS** |
| **AC-10** | Server-side session revocation on logout persisting across restart | BE Live Int (`test_auth.py`, `test_privacy_authz.py`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-11** | Logout resilience, `logout_pending` & multi-tab safety | BE Live Int (`test_auth.py`) + FE Unit (`auth-state.service.spec.ts`) + Playwright 3-profile (`auth.spec.ts`) | **PASS** |
| **AC-12** | Guest vs authenticated route redirects (`/`, `/login`, `/register`, protected) | FE Unit (`app.routes.qa.spec.ts`) + Playwright 3-profile (`smoke.spec.ts`, `auth.spec.ts`) | **PASS** |
| **AC-13** | Server (`401`/`403`) & UI role enforcement across admin & foreign uploads | BE Live Int (`test_auth.py`, `test_admin.py`, `test_privacy_authz.py`) + Playwright 3-profile (`auth.spec.ts`, `admin.spec.ts`) | **PASS** |
| **AC-14** | Session restore on reload & `HttpOnly` cookie | BE Live Int (`test_auth.py`) + FE Unit (`auth-state.service.spec.ts`) + Playwright 3-profile (`auth.spec.ts`, `health-and-i18n.spec.ts`) | **PASS** |
| **AC-15** | Navbar personal (`My Tracks`) & `system`-only Admin navigation | FE Unit (`ui-primitives.spec.ts`) + Playwright 3-profile (`auth.spec.ts`, `upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-16** | Israel Hiking Hebrew topographic map default `(32.6, 35.0)` & zoom `7–16` | FE Unit (`track-map-page.qa.spec.ts`, `leaflet-map.adapter.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-17** | Browser geolocation granted vs denied silent fallback | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-18** | Start & Finish selection, 3-decimal display & full-precision submit | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-19** | 3rd click resets Start/Finish markers while retaining prior route | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-20** | Read-only Start & Finish coordinate inputs | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-21** | `Clear All` resets markers, geolocation, search, route & buttons | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-22** | `Create Track` gating by 2 endpoints + entitlement | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-23** | Route calculation global spinner & old-route clearing | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-24** | Hybrid route — connected trail network (`pgr_dijkstra`) | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-25** | Hybrid route — `CLOSE` to `FAR` radius expansion | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-26** | Hybrid route — full external fallback when no entry within `FAR` | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-27** | Hybrid route — Entry found, no Exit continuous access + fallback | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-28** | Hybrid route — disconnected components `driving-car` connector | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-29** | External provider `429`/`503`/continuity failure -> zero partial route | BE Live Int (`test_routing.py`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-30** | Difficulty-neutral route selection (color updates only) | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-31** | Ephemeral route (cleared on reload) & zero excluded metrics | FE Unit (`map-static-audit.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-32** | Consistent difficulty colors (`1–3` Green/Orange/Red) & legend across views | FE Unit (`contracts.spec.ts`, `map-static-audit.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`, `admin.spec.ts`) | **PASS** |
| **AC-33** | Unrated track default (`1`) & exclusion from explicit rating mean | BE Live Int (`test_production_schema.py`, `test_ratings_network.py`) | **PASS** |
| **AC-34** | Exact arithmetic mean & half-up display rounding (`[1.5)->2`, `[2.5]->3`) | BE Unit + Live Int (`test_production_schema.py`, `test_ratings_network.py`) | **PASS** |
| **AC-35** | Client-side GPX 1.1 export (`route.gpx`, 0 HTTP calls, single `<trkseg>`, finite `<ele>`) | FE Unit (`gpx-exporter.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-36** | `Create GPX File` disabled on initial load, failed route & `Clear All` | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-37** | GPX export survives subsequent eligibility/allowance loss | FE Unit (`track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-38** | Admin SPA area, `system` exemption & Playground diagnostics | BE Live Int (`test_routing.py`, `test_privacy_authz.py`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-39** | Admin `Load all tracks` bold dashed `ACTIVE`-only rendering & spinner | BE Live Int (`test_admin.py`) + FE Unit (`admin-features.qa.spec.ts`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-40** | Admin `Load all points` markers, spinner & coordinate popup | FE Unit (`admin-features.qa.spec.ts`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-41** | Admin map ETag/`If-None-Match` `304`, invalidation & auth-first `401`/`403` | BE Live Int (`test_admin.py`, `test_privacy_authz.py`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-42** | Admin Users Directory strict 6 columns & redaction of hash/`created_at` | BE Live Int (`test_admin.py`, `test_privacy_authz.py`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-43** | Batch import async `202` start & `409` duplicate concurrent lock | BE Live Int (`test_ingestion_batch.py`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-44** | Batch GPX/KML parsing, KML `lon,lat` fix, endpoint retention, `.twl` skip | BE POC + Live Int (`test_snapping_poc.py`, `test_ingestion_batch.py`) | **PASS** |
| **AC-45** | Batch success & early failure emails to initiating admin | BE Live Int (`test_ingestion_batch.py`) | **PASS** |
| **AC-46** | Admin config save, immediate enforcement & active grace/reservation policy | BE Live Int (`test_admin.py`, `test_uploads_entitlement.py`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-47** | Admin config validation & zero secret exposure across config/public/health/422 | BE Live Int (`test_admin.py`, `test_privacy_authz.py`) + Playwright 3-profile (`admin.spec.ts`) | **PASS** |
| **AC-48** | Health check 60s polling, outage banner, support `mailto:` & auto-recovery | BE Live Int (`test_foundation.py`) + FE Unit (`health-monitor.service.spec.ts`) + Playwright 3-profile (`health-and-i18n.spec.ts`) | **PASS** |
| **AC-49** | Global spinner strictly scoped to `Create Track`, `Load all tracks`, `Load all points` | FE Unit + Playwright 3-profile (`auth.spec.ts`, `map-planning.spec.ts`, `admin.spec.ts`) | **PASS** |
| **AC-50** | Public `/privacy-and-terms-of-use` direct URL `200`, reload, 9 sections, back link | Nginx audit (`test_infra_config.py`) + Playwright 3-profile (`smoke.spec.ts`) | **PASS** |
| **AC-51** | 404 page & return navigation via `/` to `/login` or `/track-map` | FE Unit (`auth-flows.qa.spec.ts`) + Playwright 3-profile (`smoke.spec.ts`) | **PASS** |
| **AC-52** | Desktop & Mobile touch usability (`scrollWidth <= innerWidth`, zero overflow) | Playwright Desktop + Emulated Android/iOS (`84/84` **PASS**); Real-device Android/iOS manual verification -> **`T-029`** | **PASS (Automated Emulated) / `PENDING_HUMAN_GATE` (Real-Device `T-029`)** |
| **AC-53** | Reject empty, malformed XML, XXE, `.txt`, 1-pt, out-of-range & oversized files | BE Unit + Live Int (`test_snapping_poc.py`, `test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-54** | Multi-segment `<trkseg>` gap preservation with zero synthetic bridging | BE Live Int (`test_snapping_poc.py`, `test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-55** | Draft cancel `DELETE`, expiry & server-owned geometry rejection of extra fields | BE Live Int (`test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-56** | Mandatory overall difficulty `1–3` (no default, invalid API `422`) | BE Live Int (`test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-57** | New edges inherit upload difficulty; existing edges & explicit ratings untouched | BE Live Int (`test_ingestion_batch.py`, `test_ratings_network.py`) | **PASS** |
| **AC-58** | Immediate `202` provisional credit with worker paused; shared graph unchanged | BE Live Int (`test_queue_poc.py`, `test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-59** | Zero credit on durable acceptance/DB/enqueue failure + clean retry | BE Live Int (`test_queue_poc.py`, `test_uploads_entitlement.py`) | **PASS** |
| **AC-60** | Idempotent confirm (`Idempotency-Key`), worker redelivery & same-user duplicate | BE Live Int (`test_queue_poc.py`, `test_uploads_entitlement.py`) | **PASS** |
| **AC-61** | Automatic async `PENDING -> ACTIVE` ingestion & permanent credit (no admin gate) | BE Live Int (`test_ingestion_batch.py`, `test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-62** | Concurrent routing during ingestion returns consistent committed snapshot | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-63** | Worker crash in `PROCESSING` recovery, liveness & `TECHNICAL_FAILED` credit preservation | BE POC + Live Int (`test_queue_poc.py`, `test_worker_recovery.py`, `test_ingestion_batch.py`) | **PASS** |
| **AC-64** | Node snapping radius, deterministic tie-break, same-job visibility & unordered edge reuse | BE POC + Live Int (`test_snapping_poc.py`, `test_ingestion_batch.py`) | **PASS** |
| **AC-65** | Reduction/snapping 5-pair trade-off metrics & retry config snapshot immutability | BE POC + Live Int (`test_snapping_poc.py`, `test_ingestion_batch.py`, `test_admin.py`) | **PASS** |
| **AC-66** | Locked new account (`MIN=1, FREE=0`): UI lock + Upload CTA + `POST /api/routes` `403` | BE Live Int (`test_uploads_entitlement.py`, `test_privacy_authz.py`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-67** | Admin `MIN_REQUIRED_TRACKS` increase enforced immediately without relogin | BE Live Int (`test_uploads_entitlement.py`, `test_admin.py`) | **PASS** |
| **AC-68** | `My Tracks` history & `qualifying_count` persist across logout/login | BE Live Int (`test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-69** | Business rejection drops credit; current session keeps grace, new session `403` | BE Live Int (`test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-70** | Grace expiry `403`, logged-out/revoked/expired `401`, never-eligible zero grace | BE Live Int (`test_uploads_entitlement.py`, `test_privacy_authz.py`) | **PASS** |
| **AC-71** | Lifetime free route allowance, finality, replay, failure release & mid-flight changes | BE Live Int (`test_uploads_entitlement.py`, `test_routing.py`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-72** | Atomic concurrent free-route enforcement (5 concurrent -> 1) & live config lowering | BE Live Int (`test_uploads_entitlement.py`, `test_routing.py`) | **PASS** |
| **AC-73** | `My Tracks` polling, caller isolation, draft exclusion & sanitized errors | BE Live Int (`test_uploads_entitlement.py`, `test_privacy_authz.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-74** | Independent edge rating without route entitlement & `Plan Route`/`Rate Trails` separation | BE Live Int (`test_ratings_network.py`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-75** | One editable rating per `(edge_id, user_id)` & concurrent same-user safety | BE Live Int (`test_ratings_network.py`) | **PASS** |
| **AC-76** | Live rating update, `graph_revision` bump, admin cache invalidation & error retention | BE Live Int (`test_ratings_network.py`, `test_admin.py`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-77** | Admin `20/20` m metric settings validation & retry snapshot immutability | BE Live Int (`test_admin.py`, `test_ingestion_batch.py`) + FE Unit (`admin-features.qa.spec.ts`) | **PASS** |
| **AC-78** | Globally optimal path outside Start/Finish bounding box (`distance` & `hops`) | BE POC + Live Int (`test_routing_poc.py`, `test_routing.py`) | **PASS** |
| **AC-79** | Abandoned `PROCESSING` recovery without falsely reclaiming heartbeating jobs | BE POC + Live Int (`test_queue_poc.py`, `test_worker_recovery.py`, `test_ingestion_batch.py`) | **PASS** |
| **AC-80** | Universal `active_attempt_id` fencing across all 4 transitions + lease renewal | BE POC + Live Int (`test_queue_poc.py`, `test_worker_recovery.py`, `test_ingestion_batch.py`) | **PASS** |
| **AC-81** | Free-allowance expired reservation race (`409 RESERVATION_EXPIRED`, 1 total consumed) | BE Live Int (`test_uploads_entitlement.py`, `test_routing.py`) | **PASS** |
| **AC-82** | Backend & frontend `request_id` replay after lost HTTP response + expiry handling | BE Live Int (`test_routing.py`) + FE Unit (`route-request.service.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-83** | Uniform `request_id` & `Idempotency-Key` payload binding (`422` on mismatch) | BE Live Int (`test_uploads_entitlement.py`, `test_routing.py`) | **PASS** |
| **AC-84** | 10-user concurrent edge ratings -> zero lost updates & exact mean | BE Live Int (`test_ratings_network.py`) | **PASS** |
| **AC-85** | Concurrent edge rating alongside ingestion edge reuse (no deadlock/data loss) | BE Live Int (`test_ratings_network.py`) | **PASS** |
| **AC-86** | Single `REPEATABLE READ` snapshot ETag + GeoJSON consistency under concurrent writes | BE Live Int (`test_admin.py`) | **PASS** |
| **AC-87** | Oversized bbox + forged `zoom=15` server rejection (`422`) & UI zoom/truncated hints | BE Live Int (`test_ratings_network.py`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-88** | Rate limits (`429` + `Retry-After`) & `MAX_ACTIVE_DRAFTS_PER_USER` across auth + core APIs | BE Live Int (`test_storage_limits.py`, `test_backend_checkpoint.py`, `test_ratings_network.py`, `test_search.py`) + Playwright 3-profile (`map-planning.spec.ts`, `map-rating-and-search.spec.ts`) | **PASS** |
| **AC-89** | Interrupted 5-file batch import recovery & decoupled at-least-once email retry | BE Live Int (`test_ingestion_batch.py`) | **PASS** |
| **AC-90** | High-priority user uploads (`100`) scheduled ahead of queued batch files (`10`) | BE Live Int (`test_worker_recovery.py`, `test_ingestion_batch.py`) | **PASS** |
| **AC-91** | Durable storage write (`tmp`+`fsync`+atomic rename+dir `fsync` / S3 PUT) before DB accept | BE Live Int (`test_storage_limits.py`, `test_uploads_entitlement.py`) | **PASS** |
| **AC-92** | Concurrent draft/orphan cleanup vs confirm safety & grace window protection | BE Live Int (`test_storage_limits.py`, `test_uploads_entitlement.py`) | **PASS** |
| **AC-93** | Deep recursive zero-PII privacy across shared network, ratings, routes & admin graph | BE Live Int (`test_privacy_authz.py`, `test_ratings_network.py`, `test_routing.py`, `test_admin.py`) | **PASS** |
| **AC-94** | Canonical 6-decimal `normalized_fingerprint` duplicate detection vs segment splits | BE Unit + Live Int (`test_snapping_poc.py`, `test_uploads_entitlement.py`) | **PASS** |
| **AC-95** | Deployed HTTPS production smoke tests & backup/restore verification | Production deployment required (`T-029`) | **`PENDING_HUMAN_GATE` (`T-029`)** |
| **AC-96** | Node snapping & geometry quality benchmark (Synthetic + Real Legacy Archive) | Synthetic 15-fixture 5-pair benchmark **PASS** (`T-003`/`T-007`); Real legacy archive + 5×/10× scaling -> **`T-028`** | **PASS (Synthetic) / `PENDING_HUMAN_GATE` (Real-Data `T-028`)** |
| **AC-97** | Nearby-edge disambiguation selector in `Rate Trails` mode (desktop & mobile touch) | FE Unit (`edge-disambiguation.qa.spec.ts`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-98** | Approved bilingual (`he` + `en`) 9-section production legal copy & build guard | Guard script `verify-legal-content.mjs` verified **PASS** (fails exit `1` on placeholder copy); approved prod legal copy & CI hook -> **`T-029`** | **PASS (Guard Script) / `PENDING_HUMAN_GATE` (Approved Copy `T-029`)** |
| **AC-99** | Multi-user, 0-new-edge & multi-config `ingestion_runs`/`edge_contributions` provenance | BE Live Int (`test_ingestion_batch.py`, `test_uploads_entitlement.py`) | **PASS** |
| **AC-100** | `ACTIVE`-only contribution level vs provisional `qualifying_count` & auto-promotion | BE Live Int (`test_auth.py`, `test_uploads_entitlement.py`) + Playwright 3-profile (`upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-101** | Contribution level boundaries (`0, 5, 6, 9, 10, 19, 20, 35`) & `Trail Master` terminal display | BE Unit + Live Int (`test_contracts.py`, `test_auth.py`, `test_uploads_entitlement.py`) + FE Unit (`my-tracks-page.qa.spec.ts`) | **PASS** |
| **AC-102** | Navbar + `My Tracks` badge display & cross-session persistence | FE Unit (`my-tracks-page.qa.spec.ts`) + Playwright 3-profile (`auth.spec.ts`, `upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-103** | Contribution level isolation from admin RBAC, rating weights & routing | BE Live Int (`test_privacy_authz.py`, `test_ratings_network.py`) | **PASS** |
| **AC-104** | Hebrew & English map location search without route entitlement (desktop & mobile) | BE Live Int (`test_search.py`) + Playwright 3-profile (`map-rating-and-search.spec.ts` **PASS**); Live geocoding provider (`T-028`) & real-device mobile (`T-029`) | **PASS (Automated) / `PENDING_HUMAN_GATE` (`T-028` / `T-029`)** |
| **AC-105** | Temporary search marker non-interference + explicit `Set as Start`/`Set as Finish` + `Clear All` | FE Unit (`map-search-bar.qa.spec.ts`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-106** | Search empty results, ambiguity, `503` provider failure & `429` quota/rate limits | BE Live Int (`test_search.py`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-107** | Search debounce, stale request cancellation (`switchMap`) & guest `401` denial | BE Live Int (`test_search.py`, `test_privacy_authz.py`) + FE Unit (`map-search-bar.qa.spec.ts`) + Playwright 3-profile (`map-rating-and-search.spec.ts`) | **PASS** |
| **AC-108** | Coming Soon placeholders (`Save Route`, `My Routes`, `Add Waypoint`, `AI Route Planner`) -> 0 HTTP calls | FE Unit (`ui-primitives.spec.ts`, `track-map-page.qa.spec.ts`) + Playwright 3-profile (`map-planning.spec.ts`) | **PASS** |
| **AC-109** | Clean-profile Hebrew RTL default, runtime `he`/`en` toggle with 0 reload & state preservation | FE Unit (`i18n.spec.ts`) + Playwright 3-profile (`smoke.spec.ts`, `health-and-i18n.spec.ts`) | **PASS** |
| **AC-110** | 100% UI translation completeness (5-scope `he`/`en` parity) & verbatim UGC preservation | FE Unit (`*-i18n.spec.ts`, 15 tests) + Playwright 3-profile (`health-and-i18n.spec.ts`, `upload-and-my-tracks.spec.ts`) | **PASS** |
| **AC-111** | Guest `localStorage` & account `PATCH /api/me/preferences` persistence + localized batch emails | BE Live Int (`test_auth.py`, `test_ingestion_batch.py`) + Playwright 3-profile (`health-and-i18n.spec.ts`) | **PASS** |
| **AC-112** | RTL/LTR desktop & mobile zero-overflow + cross-language search regardless of UI language | Playwright Desktop + Emulated Android/iOS (`84/84` **PASS**); Real-device Android/iOS RTL+LTR verification -> **`T-029`** | **PASS (Automated Emulated) / `PENDING_HUMAN_GATE` (Real-Device `T-029`)** |

**Summary of `AC-1`–`AC-112` Implementation Readiness:**
- **Fully Automated & Passing (`106` ACs):** `AC-1`–`AC-51`, `AC-53`–`AC-94`, `AC-97`, `AC-99`–`AC-103`, `AC-105`–`AC-111`.
- **Automated Gate Passing + `PENDING_HUMAN_GATE` (`5` ACs):** `AC-52` (real-device `T-029`), `AC-96` (real legacy archive `T-028`), `AC-98` (approved bilingual prod legal copy `T-029`), `AC-104` (live geocoding provider `T-028` & real-device `T-029`), `AC-112` (real-device `T-029`).
- **Production-Only `PENDING_HUMAN_GATE` (`1` AC):** `AC-95` (deployed HTTPS production smoke tests & backup/restore drill `T-029`).
- **Automated Failures:** **`0`**.

---

## Batch 10 (`T-027`): Final Code Review & Security Audit Sign-Off

> **Status:** **SIGNED OFF** — Both final Batch 10 (`T-026` & `T-027`) implementation-readiness gates passed with zero blocking findings.

| Gate | Reviewer | Verdict | Board Ref | Key Notes / Carried-Forward Items |
|---|---|---|---|---|
| Final Security Audit (`T-027`) | `security-auditor` | **`SECURITY_PASS`** | `#36` | **0 Critical, 0 High, 0 Medium** vulnerabilities across all 7 mandatory security boundaries (SQL parameterization, XXE/multipart/storage containment, Argon2id/cookies/multi-tab `logout_pending`, CSRF-before-RateLimit & Nginx/Angular CSP `inlineCritical: false`, universal `active_attempt_id` fencing & free-allowance settlement, abuse/privacy/secret non-exposure, and operational docs hygiene). |
| Final Code Review (`T-027`) | `code-reviewer` | **`APPROVED`** | `#37` → `#39` → `#40` | Initial `CHANGES_REQUESTED` (`#37`) isolated solely to 5 broken SQL/schema/contract items in `docs/RUNBOOK.md`; all production code, 3 `frontend/src/` fixes, `frontend/angular.json` CSP fix, `test_privacy_authz.py`, `frontend/e2e/**`, `README.md`, `docs/QA_REPORT.md`, and core concurrency invariants passed. Re-verified **`APPROVED`** (`#40`) after `#39` remediations. |

### 1. `docs/RUNBOOK.md` Review & Security-Hygiene Remediation Summary (`#36`, `#37` → `#39` → `#40`)
- **`§3.4` (`edge_contributions`):** Updated query to join via `ingestion_runs` (`JOIN ingestion_runs AS ir ON ir.id = ec.ingestion_run_id WHERE ir.upload_id = '<UPLOAD_UUID>'`) and clarified that `upload_segments` is populated during `/api/uploads/validate` (`>= 1`) while `ingestion_runs`/`edge_contributions` roll back to `0`.
- **`§4.1` & `§4.2` (`batch_imports`):** Corrected active states to `QUEUED`/`RUNNING` and replaced non-existent `completed_count`/`created_at` with `imported_count` and `ORDER BY started_at DESC`.
- **`§4.3` (`batch_files` recovery):** Replaced `safe_error_message`/`processed_at` with `safe_reason = NULL` and `finished_at = NULL`, and reopened terminal `batch_imports` (`COMPLETED_WITH_ERRORS`/`FAILED` → `RUNNING`, `finished_at = NULL`) in the same transaction before re-enqueuing.
- **`§5.2`–`§5.3` (`app.migration` & `users` schema):** Documented `users.user_type = 'inactive'` (no `is_active` column), `401 INVALID_CREDENTIALS` on login (`AC-8`) vs `403 ACCOUNT_INACTIVE` on existing live sessions (`AC-70`), and shared-host credential hygiene (`.pgpass` / direct Python invocation via `os.environ["DATABASE_URL"]` since `python -m app.migration` requires `--database-url`).
- **`§7.1` & `§7.3` (Backup hygiene, `graph_metadata`, storage consistency):** Added `umask 077` / `chmod 700` + off-host dump encryption guidance, changed query to `SELECT id, revision FROM graph_metadata;`, and aligned the storage consistency check to active/in-flight upload statuses (`PENDING`, `PROCESSING`, `RETRY`, `TECHNICAL_FAILED`, `ACTIVE`).

### 2. Carried-Forward Non-Blocking Observations (`#3`, `#6`, `#33`, `#36`, `#40`)
1. **Pre-Production Worker Wiring Gate (`T-029`, `#3`, `#36`, `#40`):** `docker-compose.yml:63` still launches `app.workers.placeholder` and `backend/app/workers/app.py:528` calls `run_worker(..., handlers=None)` without wiring `build_ingestion_worker_handlers()`. Cleanly tracked as a mandatory `T-029` pre-production cutover blocker (documented in `README.md:10` and `docs/RUNBOOK.md:220-231`).
2. **Defense-in-Depth Safe Error Pattern (`backend/app/tracks/service.py:104-107`, `#6`, `#36`):** Real worker errors never persist raw filesystem paths into `uploads.safe_error_message`; consider extending `_UNSAFE_MESSAGE_PATTERN` to reject bare single-line POSIX/Windows paths if a non-worker caller ever writes directly to that column.
3. **E2E Mock Helper Threshold (`frontend/e2e/helpers/mock-api.ts:109,123`, `#33`, `#40`):** `computeContributionLevel()` uses `>= 3` vs frozen `AC-101` `>= 6` for `Adventurer` (non-blocking E2E mock drift only; production backend and unit suites enforce exact `0..5 / 6..9 / 10..19 / 20+` boundaries).
4. **Initial Health Check Subscription Hygiene (`frontend/src/app/core/health/health-monitor.service.ts:86-92`, `#37`, `#40`):** The immediate `this.checkHealthNow().subscribe()` on line 86 is not attached to `this.pollSubscription` (low impact on root singleton; minor cleanup candidate).

---

## Batch 11: Pre-Production Cutover Engineering Readiness (`T-028` / `T-029` Prep)

**QA Engineer:** `qa-engineer`  
**Scope:** Independent QA authoring and full-system verification of Batch 11 pre-production cutover deliverables — wired Procrastinate worker entrypoint (`app.workers.app`), production maintenance CLI (`app.workers.maintenance`), `AC-95` production smoke-test CLI (`app.ops.smoke_test`), `app.tracks.service` bare path scrubbing, `docker-compose.yml` / `docker-compose.prod.yml` / `.env.example`, frontend release gates (`verify:legal` / `build:release` / `.github/workflows/ci.yml`), carried-forward cleanups (`HealthMonitorService` initial check subscription, `mock-api.ts` `AC-101` `>= 6` threshold, `track-map-page.component.ts` inline style budget, `app.routes.qa.spec.ts` `15_000` ms cold-route timeout), and live PostgreSQL + PostGIS + pgRouting backup & restore drill.

### 1. Independent QA Test Suites Added

1. **`backend/tests/unit/test_ops_and_maintenance.py` (`7 passed` in `4.42s`):**
   - `app.workers.maintenance`: verified `--reconcile`, `--cleanup`, `--all`, and `--json` flags, exit code `2` when no action flag is provided or `--database-url` is passed, exact `#3` JSON schema for `--reconcile --json`, `--cleanup --json`, and `--all --json`, skipping storage adapter on `--reconcile`, `engine.dispose()` in `finally:` on sweep errors, and scrubbing both URL-encoded and decoded DB passwords from stderr.
   - `app.ops.smoke_test`: verified `http`/`https` validation and `--strict-prod` `https://` enforcement, `--strict-prod` `/docs` + `/redoc` + `/openapi.json` `404` checks, `.local` `support_email` handling (allowed in non-strict dev, rejected in `--strict-prod`), `Set-Cookie` attribute enforcement (`HttpOnly`, `SameSite=Lax`, plus `Secure` under `--strict-prod`), env-only `SMOKE_USERNAME`/`SMOKE_PASSWORD` credentials (no `--password` CLI flag, fail-fast on partial credentials), and zero password/session-cookie leakage in JSON reports.
   - `app.workers.app`: verified in a clean subprocess that importing `app.workers.app` does not eagerly import `app.workers.ingestion_jobs` (no circular import), `resolve_default_worker_handlers()` lazily wires all 4 handlers, and `main()` forwards resolved handlers to `run_worker(...)`.
   - `app.tracks.service`: verified `_is_safe_display_message` and `_build_safe_upload_message` scrub bare single-line POSIX paths (`/data/uploads/...`, `/etc/passwd`, `/tmp/foo`, `/Users/x/y`, `/var/lib/...`) and Windows/UNC paths (`C:\...`, `D:/...`, `\\host\share\...`) while keeping normal prose (`GPX/KML`, `lat/lon`, `gain/loss`) intact.
2. **`backend/tests/integration/test_prod_cutover_readiness.py` (`4 passed` in `43.30s` against `pgrouting/pgrouting:16-3.5-3.7`):**
   - **Wired worker runtime (`app.workers.app.main(["--one-shot", "--queues", "user_uploads"])`):** Enqueued a valid Carmel GPX upload and a degenerate-geometry GPX upload via the wired HTTP API, invoked `worker_main(["--one-shot", "--queues", "user_uploads"])` with NO manual handler injection, and verified the valid upload became `ACTIVE` with real `tracks`, `nodes`, `edges`, `ingestion_runs`, `edge_contributions`, and incremented `graph_metadata.revision`, while the degenerate upload became `REJECTED` (`DEGENERATE_GEOMETRY`), dropped `qualifying_count` to `0`, and granted `AC-69` grace only to Session S1 (fresh Session S2 blocked with `403` on `POST /api/routes`).
   - **Live maintenance execution (`run_maintenance(run_reconcile=True, run_cleanup=True)`):** Verified all 6 sweeps against live PostgreSQL + local upload storage: re-enqueued an orphaned `PENDING` upload, deleted an expired `DRAFT` + file, deleted an aged orphan file beyond grace, deleted an expired `UserSession` (retaining active session), expired an overdue `RESERVED` `RouteUsage` row and cleared an expired replay payload while preserving the `CONSUMED` row, and deleted an expired `IdempotencyRecord`.
   - **Live `APP_ENV=production` smoke-test runner:** Executed `run_smoke_tests(..., strict_prod=True)` over `httpx.Client` + `httpx.ASGITransport` against `create_app(...)` with `APP_ENV=production`, `COOKIE_SECURE=True`, `support_email="ops@ontrack.example.com"`, `CSRF_ALLOWED_ORIGINS=("https://ontrack.example.com",)`, and seeded Argon2id user credentials (with an ASGI wrapper simulating Nginx serving `/privacy-and-terms-of-use`), verifying all 11 checks pass (`health`, `public_config`, `/docs`+`/redoc`+`/openapi.json` `404`, `spa_fallback`, `auth_login` with `HttpOnly; Secure; SameSite=Lax`, `auth_me`, `map_search`, `network_edges`, and CSRF `auth_logout`).
   - **Real PostgreSQL + PostGIS + pgRouting Backup & Restore Drill:** Seeded `users`, `nodes`, `edges`, `edge_ratings`, `tracks`, `uploads`, `app_config`, and `graph_metadata.revision = 7`; ran `pg_dump -Fc --no-owner --no-acl` inside the Testcontainers container (`container.exec`); dropped & recreated target database `ontrack_restored` with `postgis` + `pgrouting`; ran `pg_restore --no-owner --no-acl --exit-on-error`; verified extensions, `alembic_version`, `graph_metadata.revision`, exact table row counts, and a live `pgr_dijkstra` shortest-path query (`agg_cost == 600.0`).

### 2. Full Verification Matrix

| Check | Exact Command | Result | Counts & Timing Evidence |
|---|---|---|---|
| Backend Lint | `cd backend && .venv/bin/ruff check .` | **PASS** | `All checks passed!` (exit `0`) |
| Backend Typecheck | `cd backend && .venv/bin/mypy app` | **PASS** | `Success: no issues found in 123 source files` (exit `0`) |
| Full Backend Suite (Unit + Live PostGIS/pgRouting Integration + POC) | `cd backend && .venv/bin/pytest -q` | **PASS** | **`815 passed`**, `0 failed`, `0 skipped`, `4 warnings` in **`269.82s`** (`0:04:29`) — breakdown: `580` unit (`tests/unit`) + `112` live PostGIS/pgRouting integration (`tests/integration`) + `123` POC (`tests/poc`) |
| Frontend ESLint | `cd frontend && npm run lint` | **PASS** | Exit `0`, **`0 errors`**, **`0 warnings`** |
| Frontend TypeScript Typecheck | `cd frontend && npm run typecheck` | **PASS** | Exit `0`, **`0 errors`** |
| Frontend Vitest Unit & i18n Suite | `cd frontend && npm test` | **PASS** | **`49/49` test files, `346/346` tests passed**, `0 failed`, `0 skipped` in **`98.89s`** (also verified `78.81s` uncontended) |
| Frontend Production Build | `cd frontend && CI=true HOME=/tmp npm run build` | **PASS** | Exit `0` in **`29.000s`** (`Initial total: 518.75 kB` raw / `137.35 kB` est. transfer); **ZERO `anyComponentStyle` warnings** (only expected Leaflet initial-bundle `+18.75 kB` and CommonJS notices) |
| `AC-98` Legal Placeholder Guard | `cd frontend && npm run verify:legal` | **EXPECTED FAIL (Exit `1`)** | `[AC-98 FAIL]` cleanly blocks production release while `LEGAL_CONTENT_IS_PLACEHOLDER = true` and placeholder sentinel copy remains in `he` (`#1–#9`) and `en` (`#1–#9`) |
| Playwright 3-Profile E2E Suite | `cd frontend && npm run e2e` | **PASS** | **`84 passed`**, `0 failed`, `0 skipped` in **`8.4m`** (`desktop-chrome` **`28/28`**, `mobile-android-chrome` **`28/28`**, `mobile-ios-safari` **`28/28`**; note `health-and-i18n.spec.ts:98` 7-route loop on `mobile-ios-safari` hit a single 30s timeout during an earlier contended run [`83/84`], then passed cleanly in `17.3s` when re-run uncontended) |

### 3. Production Human Gates Remaining (`PENDING_HUMAN_GATE`)

All engineering/cutover-readiness automation for `T-028` / `T-029` preparation is verified **PASS**. The following 6 acceptance criteria explicitly remain **`PENDING_HUMAN_GATE`** awaiting external human/production-environment inputs:

| AC | Gate | Reason Remaining `PENDING_HUMAN_GATE` |
|---|---|---|
| **AC-52** | `T-029` | Real-device Android & iOS manual touch verification (automated Playwright emulated mobile `28/28` + `28/28` **PASS**). |
| **AC-95** | `T-029` | Live deployed HTTPS production environment smoke tests & production backup/restore drill (automated `APP_ENV=production` ASGI smoke checks & Testcontainers `pg_dump`/`pg_restore` drill **PASS**). |
| **AC-96** | `T-028` | Real legacy GPX/KML archive benchmark & 5×/10× scaling evaluation (synthetic 15-fixture benchmark **PASS**). |
| **AC-98** | `T-029` | Counsel-approved bilingual (`he` + `en`) 9-section production legal copy replacing placeholder text (`verify:legal` release gate **PASS**). |
| **AC-104** | `T-028` / `T-029` | Live external geocoding provider selection (`T-028`) and real-device mobile verification (`T-029`) (automated `FakeGeocodingProvider` + Playwright **PASS**). |
| **AC-112** | `T-029` | Real-device Android & iOS RTL/LTR visual/touch verification (automated Playwright emulated mobile **PASS**). |

### 4. Batch 11 Final Code Review & Security Audit Sign-Off

- **Security Audit (`security-auditor` — `SECURITY_PASS`, board `#29`):**
  - Verified `app.workers.app` and `app.workers.maintenance` expose no `--database-url` CLI flag and `maintenance.py` scrubs PG URL credentials plus encoded/decoded `DATABASE_URL` passwords from stderr via `scrub_sensitive_text()`.
  - Verified `app.ops.smoke_test` reads `SMOKE_USERNAME`/`SMOKE_PASSWORD` strictly from environment variables (no `--password` CLI flag; fails fast on partial credentials), prevents password/cookie leakage in stdout/JSON/details, strictly validates `--base-url` (`validate_base_url()`), and under `--strict-prod` enforces `https://`, `404` on `/docs`/`/redoc`/`/openapi.json`, non-`.local` `support_email`, and `HttpOnly; SameSite=Lax; Secure` cookies (`follow_redirects=False`).
  - Verified `docker-compose.yml`, `docker-compose.prod.yml`, `.env.example`, and `.github/workflows/ci.yml` contain zero hardcoded production secrets, bind `postgres` to `127.0.0.1` only, enforce `APP_ENV=production` + `COOKIE_SECURE="true"` + fail-fast `:?` variables in the prod override, preserve `permissions: contents: read` and `persist-credentials: false`, and gate `npm run build:release` on `refs/tags/v`.
  - Verified `_UNSAFE_MESSAGE_PATTERN` in `app.tracks.service` scrubs POSIX/Windows/UNC paths safely without ReDoS while preserving prose (`GPX/KML`, `lat/lon`), and confirmed `legal-content.ts` remains untouched (`LEGAL_CONTENT_IS_PLACEHOLDER = true`, `npm run verify:legal` exited `1`, `38` targeted unit tests passed in `6.99s`).
- **Code Review (`code-reviewer` — `APPROVED`, board `#30`):**
  - Verified full conformance to the Batch 11 architecture spec (`#3`), `docs/SPEC.md`, and `docs/ARCHITECTURE.md`: lazy `resolve_default_worker_handlers()` wiring in `app.workers.app.main()` (preserving `create_worker_app(..., handlers=None)` test isolation), `maintenance.py` CLI and exact JSON schema with `engine.dispose()` in `finally:`, `smoke_test.py` client lifecycle and CSRF checks, `tracks/service.py` path scrubbing, Compose/env/CI updates, `HealthMonitorService` `initialCheckSubscription` tracking, `mock-api.ts` `AC-101` `>= 6` threshold, `track-map-page.component.ts` CSS compaction, and `app.routes.qa.spec.ts` `15_000` ms timeout.
  - Verified `legal-content.ts` is untouched and human-gate items remain `PENDING_HUMAN_GATE`; re-confirmed directly: `ruff check .` (pass), `mypy app` (`0` issues across `123` files), `51` backend unit tests passed (`6.74s`), `node --check src/app/features/legal/verify-legal-content.mjs` (pass), `npm run lint` (pass), and `npm run typecheck` (pass).
