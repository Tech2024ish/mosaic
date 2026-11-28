# MOSAIC

MOSAIC is a supply-chain decision intelligence platform for mid-market distributors, beginning with African distribution businesses. It sits above existing ERP, inventory, accounting, POS, and spreadsheet systems to explain what is happening, why it is happening, and what the business should do next.

This repository contains the initial production-oriented foundation: a modular-monolith FastAPI backend, PostgreSQL persistence and migrations, a minimal React frontend, Docker Compose development services, and automated quality checks. Decision-engine functionality is intentionally not implemented yet.

## Quick start

### With Docker

1. Copy `.env.example` to `.env`.
2. Run `docker compose up --build`.
3. Open the API at <http://localhost:8000/docs> and the frontend at <http://localhost:5173>.

The backend runs migrations on container startup. The database health endpoint is `GET /health` and the versioned API root is `GET /api/v1`.

### Local development

Requirements: Python 3.12+, Node.js 20+, npm, and PostgreSQL 15+.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
alembic -c backend/alembic.ini upgrade head
uvicorn app.main:app --app-dir backend --reload
```

If the configured local PostgreSQL database does not exist yet, provision it using the credentials in `.env`:

```powershell
python -m scripts.provision_database
```

Run that command from `backend/` while the virtual environment is active, then apply migrations.

In another terminal:

```powershell
cd frontend
npm install
npm run dev
```

## Common commands

```powershell
pytest
ruff check .
ruff format --check .
mypy backend/app
alembic -c backend/alembic.ini upgrade head
```

For local frontend development, copy `frontend/.env.example` to `frontend/.env` when the API is not running at `http://localhost:8000`. The frontend reads `VITE_API_URL` at build time; it never embeds credentials, tokens, or tenant identifiers.

## Production deployment foundation

Set `ENVIRONMENT=production` for deployment. Production configuration rejects debug mode, development signing keys, the default database password, SQLite, wildcard/local CORS origins, and invalid limits. Provide `DATABASE_URL` or the `DB_*` variables, a generated `SECRET_KEY`, explicit `BACKEND_CORS_ORIGINS`, `FRONTEND_URL`, and `BACKEND_URL`. `VITE_*` values are public build-time configuration and must not contain secrets.

From `backend`, apply migrations with `py -m alembic upgrade head`, then start the API with `uvicorn app.main:app --host 0.0.0.0 --port 8000`. Docker Compose uses PostgreSQL, runs the existing migration entrypoint, and includes a backend healthcheck. Verify `/health` for liveness/database status and `/ready` for request-serving readiness. Build the frontend from `frontend` with `npm run build` and provide `VITE_API_URL` at build time.

## Phase 18 production security

API responses include baseline security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, and `Permissions-Policy`). Authenticated imports reject non-CSV filenames before storage, while stored keys remain generated and path-checked. Password reset tokens are hashed, expiring, one-time, and revoke active sessions when consumed. Production configuration rejects unsafe database, debug, signing-key, and CORS settings. The current application has no role-based permission model or distributed rate limiter; those remain explicit follow-up limitations rather than hidden client-side controls.

## Phase 0 baseline

The repository baseline is a modular monolith with centralized environment configuration, explicit SQLAlchemy session lifetimes, migration-managed PostgreSQL schema, authenticated tenant-scoped queries, safe API error handling, request correlation, and typed frontend API configuration. Production settings reject debug mode and development-only signing keys. `X-Request-ID` and `Server-Timing` are exposed to browser clients for operational diagnosis without exposing secrets.

Run the complete backend checks from the repository root:

```powershell
py -m pytest
py -m ruff check .
py -m ruff format --check .
py -m mypy .
```

Run migration and frontend checks from their respective directories:

```powershell
cd backend
py -m alembic current
cd ..\frontend
npm run build
```

## Repository layout

- `backend/app/core`: settings, security, and shared application concerns.
- `backend/app/models`: SQLAlchemy persistence models.
- `backend/app/schemas`: Pydantic API contracts.
- `backend/app/routers`: thin HTTP endpoints.
- `backend/app/services`: application orchestration and transaction boundaries.
- `backend/app/domain`: framework-independent future decision-engine modules.
- `backend/app/infrastructure`: database and external infrastructure adapters.
- `frontend`: React + TypeScript + Vite shell.
- `docs`: architecture and development documentation.
- `docker`: container entrypoint scripts.

## Phase 6 master data and inventory

The shared `POST /api/v1/imports` pipeline supports `products`, `warehouses`, `suppliers`, and `inventory_snapshots` in addition to `sales_history`. Master-data APIs are authenticated and tenant-scoped. Product, warehouse, and supplier codes are unique per organization; duplicate rows become validation errors. Inventory snapshots are historical and resolve product and warehouse references within the authenticated organization.

See [docs/data-ingestion.md](docs/data-ingestion.md) for supported CSV formats. Forecasting, optimization, ERP synchronization, and distributed ingestion infrastructure remain deferred.

## Scope boundary

The foundation does not include forecasting, machine learning, optimization, scenario simulation, recommendations, or ERP capabilities. Those will be added incrementally after the ingestion and operations foundations.

## Phase 12 sales analytics query

`GET /api/v1/analytics/sales` supports tenant-scoped summary metrics and optional grouped results. Use `group_by=date|product|warehouse`, `period=day|week|month` for date groups, and `limit=1..100`. Existing `date_from`, `date_to`, `product_code`, and `warehouse_code` filters remain supported. Example:

```text
GET /api/v1/analytics/sales?group_by=product&date_from=2026-01-01&date_to=2026-01-31
```

The endpoint requires a bearer token and performs aggregation in PostgreSQL using the authenticated user's organization scope. No database migration was required.

## Phase 13 decision intelligence overview

Authenticated users can use the Overview dashboard to review revenue, transactions, units sold, average sale value, revenue trends, grouped product/warehouse/date performance, and the selected analysis period. Date filters and day/week/month trend periods are sent to the existing tenant-scoped analytics APIs; the browser does not aggregate raw sales data.

## Authentication

Register an account, log in, and use the returned bearer token for protected endpoints. Login creates a revocable database-backed session:

```powershell
$account = @{ email = "analyst@example.com"; name = "Amina Ndlovu"; password = "Secure password 123!" } | ConvertTo-Json
$registered = Invoke-RestMethod http://localhost:8000/api/v1/auth/register -Method Post -ContentType "application/json" -Body $account
$login = Invoke-RestMethod http://localhost:8000/api/v1/auth/login -Method Post -ContentType "application/json" -Body $account
$headers = @{ Authorization = "Bearer $($login.access_token)" }
Invoke-RestMethod http://localhost:8000/api/v1/auth/me -Headers $headers
Invoke-RestMethod http://localhost:8000/api/v1/auth/logout -Method Post -Headers $headers
```

The authentication endpoints are `POST /api/v1/auth/register`, `POST /api/v1/auth/login`, authenticated `GET /api/v1/auth/me`, and authenticated `POST /api/v1/auth/logout`. Registration creates a new organization; organization IDs are never accepted from clients. Logout revokes only the current user's session. Optional Google sign-in uses `GET /api/v1/auth/google/start` and its OAuth callback; set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, and `FRONTEND_URL` to enable it. Google accounts use the same database-backed MOSAIC session and JWT flow.

Password registrations are unverified until the one-time link sent to the submitted email is opened. `GET /api/v1/auth/verify-email?token=...` consumes the expiring token; password login returns `403` until verification succeeds. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM_EMAIL` for delivery. When SMTP is absent, development logs that delivery is unavailable; verification tokens are never logged.

### Enable Google sign-in locally

Google credentials are project-specific and must be created in the [Google Cloud Console](https://console.cloud.google.com/apis/credentials). Configure the OAuth consent screen, create a Web application OAuth client, and add this authorized redirect URI:

```text
http://localhost:8000/api/v1/auth/google/callback
```

Copy the generated values into your untracked `.env` file:

```env
GOOGLE_CLIENT_ID=123456789012-example.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=GOCSPX-your-generated-secret
GOOGLE_REDIRECT_URI=http://localhost:8000/api/v1/auth/google/callback
FRONTEND_URL=http://localhost:5173
```

The values above are examples of the required format, not working credentials. Leave the Google fields blank to keep the feature disabled. Never commit the client secret.

## Phase 2 data ingestion

The first ingestion workflow supports tenant-aware sales-history CSV imports. See [docs/data-ingestion.md](docs/data-ingestion.md) and [examples/sales_history.csv](examples/sales_history.csv) for the format, lifecycle, validation, and idempotency rules. Authenticated requests use a signed bearer token tied to an active database session.

Phase 4 adds authenticated import history, detail/error inspection, retry controls for failed jobs, and tenant-scoped ingestion statistics. Distributed queues, Redis, Kafka, Celery, Kubernetes, advanced analytics, ML, forecasting, and optimization remain deferred.

Phase 5 adds cooperative import cancellation, tenant-scoped import activity history, streamed validation-error reports, structured ingestion logs, and lightweight operational metrics through the existing statistics API.

## Phase 7 reliability foundation

Phase 7 adds validated `X-Request-ID` correlation IDs, centralized safe operational logging, processing-attempt telemetry, failure categories, and the protected `GET /api/v1/imports/{import_id}/attempts` endpoint. `/ready` reports database-dependent readiness while `/health` remains available for health checks. Import statistics include attempt totals and average processing duration.

Job submission is behind an internal executor interface. The current adapter uses FastAPI `BackgroundTasks` and is intentionally not durable across restarts. A future durable queue can replace the adapter without changing API contracts or domain logic. Redis, Celery, Kafka, and distributed tracing remain deferred.

## Phase 8 performance and production hardening

Tenant-owned master-data list endpoints use database-side `offset`/`limit` pagination with a maximum page size of 100. Database pool sizing is configurable through `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_TIMEOUT_SECONDS`; SQLite test runs do not receive PostgreSQL-only pool arguments. Request responses expose application duration through `Server-Timing`, while `X-Request-ID` remains the diagnostic correlation identifier.

The application remains a modular monolith. No cache, distributed queue, microservice, or external observability platform was added. Import processing remains streaming at file-read level and uses the existing transaction/state-transition protections; very large valid-row/error batches remain a future optimization boundary.

## Phase 9 business data API

Authenticated users can explore tenant-scoped products, warehouses, suppliers, inventory snapshots, and sales history. Master-data endpoints support `search`, whitelisted `sort`/`order`, and bounded `offset`/`limit` pagination. Sales history is available through `GET /api/v1/sales` with product, warehouse, date-range, sorting, and pagination filters. The frontend business-data panel uses these APIs without loading unbounded datasets.

## Phase 10 analytics and reporting

Analytics endpoints aggregate existing tenant-owned data in PostgreSQL:

- `GET /api/v1/analytics/summary` returns sales, revenue, average sale, master-data counts, and latest inventory totals.
- `GET /api/v1/analytics/sales` returns filtered sales totals for an optional date range, product, or warehouse.
- `GET /api/v1/analytics/sales/trend?period=day|week|month` returns database-grouped sales time series.
- `GET /api/v1/analytics/products/top?limit=10` ranks products by revenue.
- `GET /api/v1/analytics/warehouses/performance?limit=10` ranks warehouses by revenue.
- `GET /api/v1/analytics/inventory` summarizes inventory records for optional date, product, and warehouse filters.

Every analytics endpoint requires authentication and derives its organization filter from the authenticated user. Date ranges are validated, ranking limits are bounded to 100, and grouping/filter parameters are explicitly constrained. The frontend analytics overview presents summary cards, monthly trend rows, top products, and warehouse performance without loading raw sales data into the browser. Forecasting, low-stock thresholds, supplier performance scoring, and decision recommendations remain deferred.

## Phase 11 reporting and export

Reports compose the Phase 10 analytics layer into reusable business outputs:

- `GET /api/v1/reports/sales`
- `GET /api/v1/reports/products`
- `GET /api/v1/reports/inventory`
- `GET /api/v1/reports/warehouses`
- `GET /api/v1/reports/{sales|products|inventory|warehouses}/export?format=csv`

Reports accept validated date, product, warehouse, period, and bounded limit filters. CSV exports use stable UTF-8 columns, safe generated filenames, tenant-scoped database queries, and streaming responses. Sales and inventory exports are capped by `REPORT_EXPORT_MAX_ROWS` (50,000 by default); aggregate product and warehouse exports remain bounded by the report limit. No PDF, Excel, persistent report files, or separate reporting database was introduced.

## Phase 14 inventory intelligence

The authenticated workspace includes an Inventory Intelligence view built on the existing historical `inventory_snapshots` model. `GET /api/v1/inventory/summary` reports current total units, products with available units, warehouses holding available units, and products with no available units. `GET /api/v1/inventory/by-warehouse` and `GET /api/v1/inventory/by-product` provide bounded, tenant-scoped current-position views with search, status filtering, and whitelisted sorting.

Current position means the latest snapshot for each organization/product/warehouse combination. The platform exposes `in_stock` and `out_of_stock` only; no low-stock threshold is fabricated because the schema has no reorder-level policy. No migration was required. The frontend Inventory Intelligence page uses the authenticated API client and keeps loading, empty, retry, and responsive states consistent with the Overview workspace.

## Phase 15 product and warehouse performance

The authenticated workspace provides a Product & Warehouse Performance view. It reuses the existing tenant-scoped analytics endpoints to rank products and warehouses by revenue, units sold, or transaction count, with bounded results, safe ordering, optional date ranges, and exact business-code filters. Aggregation remains in PostgreSQL; no second analytics store or migration was introduced. The view is descriptive only, with forecasting, recommendations, and optimization deferred.

## Phase 16 business insights

Authenticated users can access `GET /api/v1/insights/overview` for deterministic sales, product, warehouse, and current-inventory observations. `GET /api/v1/insights/comparison` compares a required current date range with the immediately preceding range of equal length. Insights use explicit categories such as positive, negative, informational, and attention; no forecasts, AI explanations, or recommendations are generated. Both endpoints validate dates, reuse tenant-scoped services, and return empty results safely.

## Security and data-integrity fixes

- Sales fingerprints are tenant-scoped (migration `0011_tenant_sales_fingerprints`), and repeated identical sales in a file are kept. Run `alembic upgrade head` after pulling. The migration uppercases stored sales codes, which the downgrade cannot reverse.
- Every bearer token must reference a revocable database session.
- Google sign-in binds its OAuth `state` to an HttpOnly browser cookie. Linking Google to an existing password account whose email was never verified removes that account's unproven password.
- Login, registration and forgot-password are limited separately per submitted email (`AUTH_RATE_LIMIT_ATTEMPTS`) and per client IP (`AUTH_RATE_LIMIT_IP_ATTEMPTS`, higher so clients behind a shared address are not locked out together), each per `AUTH_RATE_LIMIT_WINDOW_SECONDS`. Reset tokens are 256-bit random values and are not rate-limited. The limit is per process, so a distributed limiter is still needed for a global limit across replicas. Behind a reverse proxy, set uvicorn's `FORWARDED_ALLOW_IPS` to the proxy's address so client IPs come from `X-Forwarded-For`.
- API responses send `Content-Security-Policy: default-src 'none'` (except `/docs` and `/redoc`), and production frontend builds include a CSP meta tag restricting scripts and connections to the app and `VITE_API_URL`.
- Unhandled errors return the request's `X-Request-ID` in both the header and the body.
