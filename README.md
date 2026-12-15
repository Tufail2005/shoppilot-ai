# ShopPilot AI

ShopPilot AI is an autonomous AI customer-support and e-commerce platform. Routine customer support, catalog/order/ticket lookups, and policy-bounded commerce actions are handled by a single logical AI support agent, while human administrators supervise escalations, fulfilment, return inspections, and exceptional takeovers.

## Key Implemented Features

- **Customer Commerce & Simulated Payments:** Public catalog (`/products`), persistent cart (`/cart`), atomic `pending` order creation with `Decimal` price verification and 30-minute unpaid expiry, and customer-initiated simulated payment (`POST /orders/{id}/payments`).
- **Cancellation, Returns & Refund Settlement:** Whole-order cancellation (`pending` / `confirmed`), 30-day `delivered` return requests with admin inspection disposition (`restocked` / `damaged_discarded`), and currency-matched refund auto-approval (`INR ₹500.00` / `USD $50.00` inclusive) vs. admin escalation.
- **Structured Request Planning & Conversation Memory:** Single-call `RequestPlan` planner (`ChatGraph`) with deterministic Path A (0-LLM) / Path B (`ResponseEvidence`) / Path C (RAG) rendering and `AgentState` v3 multi-turn entity memory (`shoppilot_checkpoint`).
- **Durable Action Confirmations:** 10-minute TTL `pending_confirmations` with inline chat confirmation cards for AI-prepared orders, cancellations, returns, and ticket creation.
- **Grounded RAG & Citation Validation:** Admin PDF ingestion (`public` / `internal` visibility), 768-dim `pgvector` retrieval (`K=5`), verbatim-quote + literal value/UUID citation binding, and bounded in-memory query/RAG TTL caches.
- **Autonomous AI `TicketWorker` & Admin HITL:** Durable `FOR UPDATE SKIP LOCKED` job queue (`shoppilot_ticket.jobs`) with fencing tokens, evidence-gated ticket resolution, admin escalation approve/reject/acknowledge, ticket takeover, and nonfinancial return-to-AI.
- **Shared Quotas & Security:** Server-side JWT + active-account verification, least-privilege DB roles (`shoppilot_api`, `shoppilot_ticket_worker`), PostgreSQL `shoppilot_guardrail` shared provider budgets, and RLS across all 39 application tables.

## Technology Stack

- **Frontend:** Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS v4 (`apps/web/`)
- **Backend & Worker:** FastAPI, Python `>=3.14`, Pydantic v2, `psycopg 3` / `psycopg_pool`, `uv` (`services/api/`)
- **Database & Platform:** Supabase (PostgreSQL, Auth, Storage, `pgvector`) (`supabase/`)
- **AI & Orchestration:** Google Gemini (`google-genai`), LangGraph (`langgraph-checkpoint-postgres`)

## High-Level Architecture

```text
Browser ──(HTTP / SSE)──▶ Next.js App Router (apps/web)
                                │
                    (Authenticated REST / SSE)
                                ▼
                        FastAPI (services/api, --workers 1)
                          ├──▶ Supabase Auth & Storage
                          ├──▶ Google Gemini API (bounded limiters/retries/budgets)
                          └──▶ Supabase PostgreSQL + pgvector (shoppilot_api)
                                ▲
                        TicketWorker (shoppilot_ticket_worker, SKIP LOCKED)
```

## Repository Structure

```text
shopPilotAI/
├── apps/web/               # Next.js App Router frontend & Playwright E2E suite
├── services/api/           # FastAPI backend, TicketWorker, pytest & eval suites
├── supabase/
│   ├── migrations/         # 50 forward SQL migrations (39 RLS-enabled tables)
│   ├── config.toml         # Local Supabase configuration
│   └── seed.sql            # Replay-safe seed data
├── docs/
│   ├── architecture.md     # Canonical system design, security invariants & audit disposition
│   └── roadmap.md          # Phase history (Phases 1–30), Gates 0–6, and acceptance records
└── docker-compose.yml      # Local multi-service Compose setup (api, web, ticket-worker profile)
```

## Quick Start

1. **Start local Supabase & apply migrations:**
   ```powershell
   npx.cmd --offline --yes supabase@3.4.0 start
   npx.cmd --offline --yes supabase@3.4.0 migration up --local
   ```
2. **Configure environments & DB roles:** Provision `shoppilot_api` (and optionally `shoppilot_ticket_worker`) passwords out of band in `psql`, then configure `services/api/.env` and `apps/web/.env.local`. See [services/api/README.md](services/api/README.md) and [apps/web/README.md](apps/web/README.md).
3. **Start Backend & Frontend:**
   - **API:** Follow the Windows (`SelectorEventLoop`) or Linux (`uvicorn --workers 1`) command in [services/api/README.md](services/api/README.md#running-the-fastapi-server).
   - **Web:** Run `npm run dev` in `apps/web/` (or `docker compose up --build api web` from the root).

## Testing Summary

- **Backend & Security (`Invoke-Phase610Tests.ps1 -Mode Verify -Offline`):** `3,102` passed, `0` failed (`51` opt-in live/eval skips) + `613/613` core RLS/security/privilege tests.
- **Database:** `50` SQL migrations applied cleanly; `39/39` application tables enforce RLS.
- **Frontend & Browser:** `144/144` Vitest tests, `tsc --noEmit`, `eslint` (`0` errors), `next build`, and `56` Docker-web Playwright tests (`0` failed).
- **AI Evaluation (`T-30.3`):** Offline `RagEval` (`46/48`, `security_gate: pass`), offline `AgentEval` (`63/78`, `security_gate: pass`), and authorized live Gemini evaluation (`136/150` physical calls, `0` security violations).
- **Manual Acceptance (`T-30.4`):** `16/16` owner manual acceptance passed (`J1`–`J13` + `J12` provider-failure recovery).

## Current Project Status

- **Completed:** Phases 1–16, 18A–18B, and 19–30 (**Gates 0–6 closed** as of `2026-12-15`).
- **Deferred:** Phase 17 Historical Analytics (archived on `feature/phase-17-analytics`).
- **Pending:** Phase 18C Production Deployment (Render/Vercel deployment, CI/CD, Supabase pooler, secret rotation, container image scan, and verified production Gemini quota).
- **Excluded:** Self-service password recovery, real payment gateways, partial-item cancellations/returns, and external shipping carrier APIs.

## Known Limitations

- **Simulated Commerce:** Payments, refund settlements, and courier/fulfilment states are simulated; no real money movement or live carrier tracking exists.
- **Provider Quota & Single-Worker Scope:** FastAPI runs with `--workers 1` (process-local rate limits, caches, and metrics). Enabling `TicketWorker` and concurrent production traffic requires a verified, dedicated Gemini quota allocation.
- **AI Semantic Boundaries:** Citation validation enforces verbatim quote and literal value/UUID binding rather than general semantic entailment; documented conservative edge cases remain in [docs/architecture.md](docs/architecture.md) and [docs/roadmap.md](docs/roadmap.md).

## Documentation

- [System Architecture](docs/architecture.md)
- [Implementation Roadmap & Release Record](docs/roadmap.md)
- [Backend Developer & Operator Guide](services/api/README.md)
- [Frontend Developer Guide](apps/web/README.md)
