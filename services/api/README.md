# ShopPilot AI API (`services/api`)

FastAPI backend and autonomous `TicketWorker` for ShopPilot AI. Handles customer commerce, simulated payments, cancellations, returns, refund settlement, grounded RAG, LangGraph-orchestrated chat, durable confirmations, and administrator HITL workflows.

For system architecture and security invariants, see [docs/architecture.md](../../docs/architecture.md). For phase history and acceptance evidence, see [docs/roadmap.md](../../docs/roadmap.md).

## Technology Stack

- **Framework & Runtime:** FastAPI, Python `>=3.14`, Uvicorn (`--workers 1`), `uv`
- **Validation & Settings:** Pydantic v2, `pydantic-settings`
- **Database:** PostgreSQL (`psycopg 3`, `psycopg_pool`), Supabase (`pgvector` 768-dim embeddings, Auth, private Storage)
- **AI & Orchestration:** Google Gemini (`google-genai`), LangGraph (`langgraph-checkpoint-postgres`), `pypdf`
- **Testing & Evaluation:** `pytest`, `httpx`, unified evaluation runner (`tests/evals/run_evals.py`)

## Directory Structure

```text
services/api/
├── app/
│   ├── core/             # Config, DB/checkpoint pools, provider limiters/budgets/retries, TTL caches, observability, request limits
│   ├── repositories/     # Parameterized SQL queries & SECURITY DEFINER calls
│   ├── routers/          # Thin HTTP & SSE endpoints (customer, rag, chat, admin)
│   ├── schemas/          # Closed Pydantic request/response, tool, and RequestPlan models
│   ├── services/         # Deterministic commerce, RAG, ChatGraph, TicketGraph, confirmations, and capabilities
│   ├── auth.py           # Bounded Supabase JWT verification & active-account checks
│   ├── db.py             # Async psycopg_pool lifecycle
│   ├── main.py           # FastAPI app, middleware, exception handlers, background sweeps
│   ├── storage.py        # Bounded Supabase Storage upload/cleanup executors
│   ├── ticket_schedule.py# Operator CLI to preview/apply manual ticket job scheduling
│   └── ticket_worker.py  # Autonomous FOR UPDATE SKIP LOCKED ticket worker & health check
├── tests/
│   ├── evals/            # Offline/live RAG & Agent evaluation suites, baselines, and run_evals CLI
│   ├── conftest.py       # Local/test DB guard (never uses remote .env DATABASE_URL)
│   └── Invoke-Phase610Tests.ps1  # Disposable Supabase stack test, browser, upgrade, rollback & eval runner
├── .env.example
├── ticket-worker.env.example
├── Dockerfile
└── pyproject.toml
```

Backend layering is strictly `routers → services → repositories → database`.

## Prerequisites

- Python `>=3.14` and [`uv`](https://docs.astral.sh/uv/)
- Docker Desktop (for local Supabase stack and Compose)
- Node.js / `npx` (to run `supabase@3.4.0` CLI migrations)
- PowerShell (for `tests/Invoke-Phase610Tests.ps1` disposable test/eval runs)

## Environment Variables

Copy `services/api/.env.example` to `services/api/.env` for local development (or `.env.docker` for Docker Compose). Never commit real credentials or private connection strings.

| Variable | Purpose |
| --- | --- |
| `APP_NAME`, `ENVIRONMENT` | Service name and environment (`development` or `production`). |
| `DATABASE_URL` | PostgreSQL DSN using the least-privilege `shoppilot_api` role (direct or session-mode connection). |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | Supabase project URL and service-role key (used only server-side for Auth/Storage). |
| `GEMINI_API_KEY` | Google Gemini API key (optional offline; required for live planner/RAG/embeddings). |
| `GEMINI_SHARED_BUDGET` | Enable PostgreSQL `shoppilot_guardrail` shared provider budgets (`true` required when `ENVIRONMENT=production` with `GEMINI_API_KEY`). |
| `GEMINI_GENERATION_MODEL` | Generation model (default `gemini-3.5-flash-lite`). |
| `LOG_FORMAT` | `text` (default) or `json` (structured logs with `X-Request-ID` correlation). |
| `GEMINI_EMBEDDING_TIMEOUT_SECONDS`, `GEMINI_GENERATION_TIMEOUT_SECONDS`, `RAG_REQUEST_DEADLINE_SECONDS` | Provider call timeouts and overall RAG request deadline (`10s`, `20s`, `60s` defaults in `config.py`). |
| `GEMINI_EMBEDDING_MAX_CONCURRENCY`, `GEMINI_GENERATION_MAX_CONCURRENCY` | Process-local provider concurrency caps (`4` and `2` defaults). |
| `RAG_PROVIDER_CONCURRENCY_WAIT_SECONDS`, `INGESTION_PROVIDER_CONCURRENCY_WAIT_SECONDS` | Max wait for a local provider slot (`4s`, `20s` defaults). |
| `GEMINI_RETRY_MAX_ATTEMPTS`, `GEMINI_RETRY_INITIAL_DELAY_SECONDS`, `GEMINI_RETRY_WINDOW_SECONDS` | Bounded provider retry policy (`2` attempts, `0.25s` initial delay, `10s` window defaults). |
| `RAG_MAX_COSINE_DISTANCE` | Strict cosine distance cutoff for retrieval (default `1.0`). |
| `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT_SECONDS`, `DB_POOL_MAX_WAITING`, `DB_CONNECT_TIMEOUT_SECONDS`, `DB_STATEMENT_TIMEOUT_MS`, `DB_POOL_MAX_LIFETIME_SECONDS`, `DB_POOL_MAX_IDLE_SECONDS`, `DB_POOL_OPEN_TIMEOUT_SECONDS` | Per-process `psycopg_pool` sizing and timeouts (`1–10` connections, `5s` checkout, `10s` statement timeout). |
| `AUTH_VERIFICATION_TIMEOUT_SECONDS`, `AUTH_TRANSPORT_TIMEOUT_SECONDS`, `AUTH_VERIFICATION_MAX_CONCURRENCY`, `AUTH_ADMISSION_WAIT_SECONDS`, `AUTH_MAX_WAITING` | Bounded Supabase Auth verification executor and HTTP transport limits. |
| `INGESTION_CPU_*`, `INGESTION_CLAIM_LEASE_SECONDS`, `INGESTION_LEASE_RENEWAL_INTERVAL_SECONDS`, `INGESTION_RECOVERY_*`, `INGESTION_LEGACY_PROCESSING_*` | PDF CPU limits, atomic ingestion lease (`120s` lease, `40s` renewal), and stale-claim recovery. |
| `ORDER_EXPIRY_SWEEP_ENABLED`, `ORDER_EXPIRY_SWEEP_INTERVAL_SECONDS`, `ORDER_EXPIRY_BATCH_SIZE`, `ORDER_EXPIRY_MAX_TICKS_PER_RUN` | Periodic `FOR UPDATE SKIP LOCKED` sweep for 30-minute unpaid pending orders. |
| `STORAGE_IO_*`, `DOCUMENT_CLEANUP_*` | Bounded Storage upload/download admission and graceful cleanup drain. |
| `CORS_ALLOWED_ORIGINS` | Comma-separated explicit CORS allowlist (default `http://localhost:3000`; `*` rejected). |
| `PROXY_HEADERS_ENABLED`, `FORWARDED_ALLOW_IPS` | Enable Uvicorn `--proxy-headers` with explicit trusted proxy IPs/CIDRs (never `*` in production). |
| `TICKET_WORKER_ENABLED`, `TICKET_WORKER_HEALTH_PATH`, `TICKET_WORKER_IDLE_MAX_SECONDS` | Supervise one `TicketWorker` inside the API container (`0` disabled by default), heartbeat file path, and idle poll backoff cap (`5.0s`). |
| `TICKET_WORKER_QUOTA_MODE` | `shared` (production with `GEMINI_SHARED_BUDGET=true`), `independent`, or `disposable` (isolated verification stack only). |
| `MAX_DOCUMENT_SIZE`, `MAX_JSON_BODY_BYTES`, `MAX_MULTIPART_BODY_BYTES` | Maximum PDF upload size (`20 MiB` dev default, `5 MiB` in `render.yaml`) and received-byte request caps (`64 KiB` JSON, `21 MiB` dev / `6 MiB` Render Free multipart for `/admin/documents`). |

## Supabase Setup & Migrations

All schema changes live in `supabase/migrations/` (`50` migrations across `39` RLS-enabled application tables). Seed data lives in `supabase/seed.sql` and is replay-safe.

From the repository root:

```powershell
npx.cmd --offline --yes supabase@3.4.0 start
npx.cmd --offline --yes supabase@3.4.0 migration list --local
npx.cmd --offline --yes supabase@3.4.0 migration up --local
```

## Restricted Database Roles

Never configure `DATABASE_URL` or `TICKET_WORKER_DATABASE_URL` with `postgres` or `service_role`.

- **`shoppilot_api`**: Least-privilege API role (`NOINHERIT`, `BYPASSRLS` with `SECURITY DEFINER` state transitions and `account_is_active` checks).
- **`shoppilot_ticket_worker`**: Least-privilege worker role accessing queues and shared business actions exclusively through fenced `shoppilot_ticket.*` functions.

Provision role passwords out of band in an owner `psql` session on the target database without granting extra privileges:

```sql
\password shoppilot_api
\password shoppilot_ticket_worker
```

## Running the FastAPI Server

Install dependencies once in `services/api/`:

```bash
uv sync --frozen
```

Run with **a single worker (`--workers 1`)** because rate-limit admission, `ChatAdmissionRegistry`, TTL caches, and `ProviderMetrics` are process-local.

**Windows (PowerShell):** `psycopg 3` async requires `SelectorEventLoop`:

```powershell
Set-Location services/api
uv run --frozen python -c "import asyncio, uvicorn; asyncio.run(uvicorn.Server(uvicorn.Config('app.main:app', port=8000, proxy_headers=False)).serve(), loop_factory=asyncio.SelectorEventLoop)"
```

**Linux / macOS:**

```bash
cd services/api
uv run --frozen uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --no-proxy-headers
```

## TicketWorker Configuration & Startup

`TicketWorker` is **disabled by default** (`TICKET_WORKER_ENABLED=0`). Do not enable a provider-backed worker in production until it has an independently enforced Gemini quota allocation.

Copy `services/api/ticket-worker.env.example` to `services/api/.env.ticket-worker` (or inject via secret environment):

| Variable | Purpose |
| --- | --- |
| `TICKET_WORKER_ENABLED` | Set to `1` to allow the worker loop to start. |
| `TICKET_WORKER_QUOTA_MODE` | `independent` (verified separate provider quota) or `disposable` (isolated verification stack only). |
| `TICKET_WORKER_DAILY_HTTP_LIMIT` | Daily HTTP attempt cap enforced by the worker. |
| `TICKET_WORKER_DATABASE_URL` | PostgreSQL DSN using `shoppilot_ticket_worker`. |
| `TICKET_GEMINI_API_KEY` | Dedicated Gemini API key for the worker. |
| `GEMINI_SHARED_BUDGET` | Shared PostgreSQL budget toggle (`false` unless verified quota grouping or isolated synthetic test). |
| `TICKET_GEMINI_GENERATION_MODEL` | Generation model (default `gemini-3.5-flash-lite`). |
| `TICKET_WORKER_HEALTH_PATH` | Optional health heartbeat file path (used by `--health-check`). |

Start or health-check from `services/api/`:

```powershell
uv run --frozen python -m app.ticket_worker
uv run --frozen python -m app.ticket_worker --health-check
```

For manual operator scheduling of an unscheduled eligible ticket (preview first, then `--apply` if approved):

```powershell
uv run --frozen python -m app.ticket_schedule <ticket-uuid>
```

## Docker Compose

From the repository root (uses `docker-compose.yml` and `services/api/.env.docker`):

```bash
docker compose up --build api
docker compose --profile ticket-worker up --build ticket-worker
docker compose --profile ticket-worker stop ticket-worker
```

## API Endpoints & Swagger

Interactive OpenAPI documentation is served at `/docs` (Swagger UI), `/redoc`, and `/openapi.json`.

| Group | Prefix / Routes | Purpose |
| --- | --- | --- |
| **Health & Identity** | `/health`, `/health/db`, `/me` | Liveness, DB connectivity, and verified actor profile (`Cache-Control: private, no-store`). |
| **Catalog & Cart** | `/products`, `/cart` | Public product listing/details; customer persistent cart (`GET`, `POST/PATCH/DELETE /cart/items`). |
| **Orders & Payments** | `/orders` | Atomic `cart`/`buy_now` order creation, order details/lifecycle, simulated payment (`POST /orders/{id}/payments`), whole-order cancellation & returns. |
| **Tickets** | `/tickets` | Customer ticket creation, details, messages, processing status, and clarification replies. |
| **Chat & RAG** | `/conversations`, `/feedback`, `/rag/query` | Conversation history, SSE chat (`POST /conversations/{id}/messages`), pending confirmations, feedback, and secured RAG query. |
| **Admin Operations** | `/admin` | Overview (`/overview`), documents (`/documents`), AI operations (`/ai-operations`), metrics (`/metrics`), order fulfilment (`/orders`), ticket handoff (`/tickets`), escalations (`/escalations`), return disposition (`/returns/{id}/disposition`), and refund reconciliation (`/refunds/reconcile`). |

## Shared Gemini Quota Configuration

When `GEMINI_SHARED_BUDGET=true` (mandatory in `ENVIRONMENT=production`), `SharedProviderBudget` reads policy rows from `shoppilot_guardrail` in PostgreSQL during startup (`app.main.lifespan`) for both the configured `generation` model (`gemini-3.5-flash-lite`) and `gemini-embedding-2` (768 dimensions). Missing or malformed policies fail startup closed rather than falling back to unlimited calls.

## Automated Testing

`tests/conftest.py` runs against a local or dedicated `TEST_DATABASE_URL` and never uses a remote `.env` `DATABASE_URL`.

From `services/api/` (unit/non-DB or against local test DB):

```powershell
uv run --frozen pytest
```

From the repository root using the isolated disposable Supabase runner (recommended; provisions and tears down its own stack):

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify -Offline -PortOffset 4101
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh -Offline -PortOffset 4161
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 3691 -TestPath @('tests/test_admin_overview.py')
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -DockerWeb -Offline -PortOffset 4141
```

## Offline & Live Evaluation

**Offline evaluation** uses controlled deterministic providers and denies Gemini transport:

```powershell
# Unified offline RAG + Agent evaluation on one disposable stack
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Eval -Offline -EvaluationArtifactDir "$env:TEMP\shoppilot-eval"

# Individual offline suites
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEval -Offline -PortOffset 3480 -EvaluationArtifact "$env:TEMP\rag-eval.json"
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode AgentEval -Offline -PortOffset 3520 -EvaluationArtifact "$env:TEMP\agent-eval.json"
```

Operate the unified runner directly from `services/api/`:

```powershell
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals validate
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals list-cases --suite all
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals run --suite all --mode scorer --artifact-dir "$env:TEMP\scorer"
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals compare --candidate "$env:TEMP\shoppilot-eval\run.json"
```

**Live Gemini evaluation** is opt-in and consumes real API quota. It requires `PHASE15_LIVE=1`, `PHASE15_QUOTA_CONFIRMED=1`, a dedicated `PHASE15_EVAL_GEMINI_KEY`, and verified `rpm,tpm,rpd,max_active` tuples in `PHASE15_EVAL_EMBEDDING_LIMITS` and `PHASE15_EVAL_GENERATION_LIMITS`:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEvalLive -Offline -PortOffset 3500 -EvaluationArtifact "$env:TEMP\rag-live.json"
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode AgentEvalLive -Offline -PortOffset 3521 -EvaluationArtifact "$env:TEMP\agent-live.json"
```

## Logging, Monitoring & Troubleshooting

- **Correlation & Logs:** `CorrelationMiddleware` attaches `X-Request-ID` to every response. Set `LOG_FORMAT=json` for structured JSON logs.
- **Health Endpoints:**
  - `GET /health`: API liveness (`200 {"status": "ok"}`, no DB/Gemini calls).
  - `GET /health/ready` (and `GET /health/db`): Bounded `3s` DB readiness (`200` connected, `503` sanitized on timeout/pool/DB error).
  - `GET /health/worker`: Reports `200 {"status": "disabled", "worker": "disabled"}` when `TICKET_WORKER_ENABLED=0`, `200 {"status": "ok", "worker": "healthy"}` when worker loop heartbeat is fresh (`<= 50s`), and `503 {"status": "unhealthy", "worker": "unhealthy"}` when enabled but missing/stale.
- **Render & UptimeRobot (Phase 18C):** `render.yaml` deploys a single non-root Docker container (`app.supervisor`) on Render Free (`512 MiB` / `0.5 CPU`) with `autoDeployTrigger: off`, `TICKET_WORKER_ENABLED=0`, `MAX_DOCUMENT_SIZE=5242880` (`5 MiB`), `MAX_MULTIPART_BODY_BYTES=6291456` (`6 MiB`), `healthCheckPath: /health`, and `DB_POOL_MAX_SIZE=5`. Configure UptimeRobot 5-minute HTTP monitoring against `/health/ready` (and `/health/worker` only if `TicketWorker` is enabled).

## Cloud Database Preparation (Owner-Executed)

**Completed Provisioning Status (`cdbthvuglpezdnhhmgkp`, 2026-12-15):**
- `50/50` migrations synchronized.
- Database roles, schema, data, and migration history backups created.
- Storage `documents` bucket contains only a zero-byte folder placeholder.
- Both custom role passwords (`shoppilot_api`, `shoppilot_ticket_worker`) provisioned and Supavisor session-pooler authentication verified.
- `shoppilot_guardrail.provider_budget` initialized (`generation`: `12` RPM, `180000` TPM, `225` RPD, `max_active=1`; `embedding`: `12` RPM, `27000` TPM, `450` RPD, `max_active=2`).
- New production administrator created.

Before deploying to Render (`cdbthvuglpezdnhhmgkp`), run these steps out of band as the database owner (never commit credentials or execute against production without explicit authorization):

1. **Backup cloud database (PostgreSQL 17 client via Docker if `pg_dump` is not on host `PATH`):**
   ```powershell
   docker run --rm -v "${PWD}:/backup" public.ecr.aws/supabase/postgres:17.12.0.002 `
     pg_dump --format=custom --no-owner --no-acl --file=/backup/shoppilot_cloud_backup.dump "<OWNER_SESSION_DSN>"
   ```
   **Recovery Scope:** `pg_dump --format=custom` backs up application schemas (`public`, `shoppilot_ticket`, `shoppilot_guardrail`, `shoppilot_checkpoint`) and data. Full disaster recovery additionally requires:
   - **Database & Auth:** Supabase Dashboard backups / Point-in-Time Recovery (PITR) for `auth.*` users and identities.
   - **Custom Roles:** Reprovision `shoppilot_api` and `shoppilot_ticket_worker` passwords (`\password`) and verify migration role grants on any fresh cluster.
   - **Storage:** Back up or re-upload objects in the private `documents` Storage bucket (not included in `pg_dump`).
2. **Provision least-privilege passwords & verify via IPv4 Supavisor session pooler (`?sslmode=require`, URL-encoded passwords):**
   Supavisor session-pooler (`aws-0-<region>.pooler.supabase.com:5432`) usernames **must** include the project reference suffix (`<role>.<project-ref>`, e.g., `postgres.cdbthvuglpezdnhhmgkp`, `shoppilot_api.cdbthvuglpezdnhhmgkp`, `shoppilot_ticket_worker.cdbthvuglpezdnhhmgkp`):
   ```sql
   \password shoppilot_api
   \password shoppilot_ticket_worker
   ```
   Verify both `shoppilot_api.<project-ref>` and `shoppilot_ticket_worker.<project-ref>` connect through the session pooler and hold no superuser/DDL privileges.
3. **Initialize `shoppilot_guardrail.provider_budget` without resetting counters** (substitute owner-verified Google project RPM, TPM, RPD, and `max_active` limits; preserves `requests_minute`, `tokens_minute`, `requests_day`, `minute_start`, `day_start`, and `cooldown_until`):
   ```sql
   INSERT INTO shoppilot_guardrail.provider_budget (quota_group, model, rpm, tpm, rpd, max_active)
   VALUES
     ('generation', 'gemini-3.5-flash-lite', <OWNER_GEN_RPM>, <OWNER_GEN_TPM>, <OWNER_GEN_RPD>, <OWNER_GEN_MAX_ACTIVE>),
     ('embedding',  'gemini-embedding-2',    <OWNER_EMB_RPM>, <OWNER_EMB_TPM>, <OWNER_EMB_RPD>, <OWNER_EMB_MAX_ACTIVE>)
   ON CONFLICT (quota_group) DO UPDATE SET
     model = EXCLUDED.model, rpm = EXCLUDED.rpm, tpm = EXCLUDED.tpm,
     rpd = EXCLUDED.rpd, max_active = EXCLUDED.max_active;
   ```
4. **Account hygiene & fixture review (non-destructive):** Audit/rotate or disable seeded demo accounts (`admintest@gmail.com`, `alice@gmail.com`, `agenttest@gmail.com`, `customertest@gmail.com`, `bob@gmail.com`, `carol@gmail.com`, `david-brown@shoppilot.invalid`, `emma@gmail.com`) via Supabase Auth, secure the production admin account, and preserve existing financial (`orders`, `payments`, `returns`, `refunds`), inventory (`products`), and `audit_logs` records (never run broad `DELETE` or `TRUNCATE` statements). Upload `references/knowledge-base/shoppilot-public-knowledge-base.pdf` via `/dashboard/knowledge-base` after deployment.
- **Saturation & Errors:** DB pool exhaustion (`PoolTimeout` / `TooManyRequests`), statement cancellation (`QueryCanceled`), and ticket queue capacity (`ticket_queue_capacity`) return sanitized `503` responses with `Retry-After` headers.

## Safe Shutdown, Migration & Rollback

1. **Drain before stopping:** Stop accepting new writes if migrating or rolling back. For `TicketWorker`, stop claiming and wait for active `20s` leases to finish or expire; verify zero live claims as DB owner before swapping binaries:
   ```sql
   SELECT count(*) FROM shoppilot_ticket.jobs
   WHERE status = 'running' AND lease_expires_at > clock_timestamp();
   ```
2. **Shutdown order:** Stop `TicketWorker` first, then stop FastAPI (lifespan gracefully drains Storage uploads, stops expiry/recovery sweeps, and drains cleanup tasks within bounded grace periods).
3. **Rollback order:** Roll back `apps/web` before `services/api`. Retain forward SQL migrations, business records, and `shoppilot_checkpoint` history; do not drop schema objects without a reviewed forward migration. If rolling back chat checkpoints after draining all chat writers, use `python -m app.core.rollback_chat_checkpoints --writers-drained` with `CHAT_CHECKPOINT_ROLLBACK_DSN` set to `shoppilot_api`.

## Known Limitations

- **Single-Worker Process Scope:** `--workers 1` is required; rate limits, `ChatAdmissionRegistry`, in-memory TTL caches, and `ProviderMetrics` are not shared across horizontal replicas.
- **Provider Concurrency & Quota:** `GEMINI_GENERATION_MAX_CONCURRENCY=2` does not pace upstream RPM/RPS; concurrent load can hit upstream `429` or `generation_unavailable` without dedicated production quota.
- **Simulated Commerce:** Payments (`POST /orders/{id}/payments`), refund settlements, and courier/fulfilment transitions are simulated; there is no real payment gateway or carrier API.
- **Document Deletion:** `DELETE /admin/documents/{id}` (`204`) confirms database deletion; Supabase Storage object cleanup is best-effort.
- **Semantic Boundaries & Pending Scope:** Citation checks verify verbatim quote and literal value/UUID linkage rather than general semantic entailment. Phase 17 historical analytics is deferred, Phase 18C production deployment is pending, and self-service password recovery is excluded.
