# ShopPilot AI — System Architecture

**Baseline Commit:** `508e224` (`main`) | **Gates 0–6 Closed (`2026-12-15`)** | **Phase 18C Local Preparation Verified**  
For phase history, product decisions (`PD-01`–`PD-09`), acceptance gates, and deferred items, see [docs/roadmap.md](roadmap.md).

---

## 1. System Overview & Technology Stack

ShopPilot AI is an autonomous AI customer-support and e-commerce platform. Routine customer support, catalog/order/ticket lookups, and policy-bounded commerce actions are handled by a single logical AI support agent, while human administrators supervise escalations, fulfilment, return inspections, and exceptional takeovers.

| Layer                    | Technologies                                                                                 |
| ------------------------ | -------------------------------------------------------------------------------------------- |
| **Frontend**             | Next.js (App Router), TypeScript, Tailwind CSS (`apps/web/`)                                 |
| **Backend API & Worker** | FastAPI, Python, Pydantic, `psycopg 3` / `psycopg_pool`, `uv` (`services/api/`)              |
| **Database & Platform**  | Supabase (PostgreSQL, Auth, Storage, `pgvector` 768-dim embeddings) (`supabase/migrations/`) |
| **AI & Orchestration**   | Google Gemini (`google-genai`), LangGraph (`langgraph-checkpoint-postgres`), `TicketWorker`  |

```mermaid
flowchart LR
    Browser["Customer / Admin Browser"] -->|"HTTP / SSE"| Web["Next.js App Router (apps/web)"]
    Web -->|"Authenticated REST / SSE"| API["FastAPI Single Worker (services/api)"]
    Web -.->|"Auth Cookie / Session"| Auth["Supabase Auth"]
    API -->|"shoppilot_api (BYPASSRLS + SECURITY DEFINER)"| DB["Supabase PostgreSQL + pgvector"]
    API -->|"Private PDFs"| Storage["Supabase Storage"]
    API -->|"Bounded Retries / Limiters"| Gemini["Google Gemini API"]
    Worker["TicketWorker (shoppilot_ticket_worker)"] -->|"SKIP LOCKED + Fencing"| DB
    Worker -->|"Shared Services & Tools"| Gemini
```

---

## 2. Layer Responsibilities

### Frontend (`apps/web/`)

- **Server Components by default:** Protected routes verify the active account server-side (`GET /me`) with `Cache-Control: no-store`. `apps/web/proxy.ts` refreshes Supabase Auth cookies and enforces `AUTH_CHECK_TIMEOUT_MS = 5000`, returning `503` without clearing session cookies on auth gateway stalls.
- **Customer Routes:** `/`, `/login`, `/signup`, `/products`, `/products/[id]`, `/cart`, `/orders`, `/orders/[id]`, `/tickets`, `/tickets/[id]`, `/tickets/new`, `/chat`, `/account`.
- **Administrator Routes:** `/dashboard`, `/dashboard/orders`, `/dashboard/orders/[id]`, `/dashboard/tickets`, `/dashboard/tickets/[id]`, `/dashboard/escalations`, `/dashboard/escalations/[id]`, `/dashboard/knowledge-base`, `/dashboard/knowledge-assistant`, `/dashboard/ai-operations`.
- **Client Boundaries:** `apps/web/lib/` centralizes API calls; `apps/web/lib/sse.ts` parses incremental UTF-8 SSE frames; `apps/web/app/chat/confirmation-card.tsx` renders inline confirmation cards; `AccountBoundary` clears stale views on sign-out or account switch.

### Backend (`services/api/`)

- **Strict Layering:** `routers` (HTTP contracts & dependency resolution) → `services` (business rules & orchestration) → `repositories` (parameterized SQL) → PostgreSQL.
- **Shared Logic:** Customer REST, AI Chat Tools, `TicketWorker`, and Admin REST share the same deterministic services (`orders`, `payments`, `cancellations`, `returns`, `refunds`, `tickets`, `escalations`, `confirmations`).
- **Transaction Boundary:** Database transactions are kept short (`10s` default statement timeout) and **never** span Gemini API calls or SSE streaming.

### Database (`supabase/migrations/`, `supabase/seed.sql`)

- **Schema Source of Truth:** `50` forward SQL migrations across `39` RLS-enabled application tables: `19` `public`, `8` `shoppilot_ticket`, `7` `shoppilot_guardrail`, and `5` `shoppilot_checkpoint`.
- **Replay-Safe Seed:** `supabase/seed.sql` runs in a single transaction (`ON CONFLICT DO NOTHING` / identity verification) and never overwrites live account roles, product edits, or existing orders/tickets.

---

## 3. Identity, RBAC & Database Security

- **Human Roles (`public.user_role`):** `customer | admin`. Legacy `support_agent` was removed in Phase 6.9.3.
- **AI Actor (`AIContext`):** `actor_type = 'ai'` with `actor_id = NULL`—never a Supabase Auth user, JWT, or admin identity. `build_customer_request_context()` derives `customer_id` exclusively from the verified JWT subject, rechecks `shoppilot_ticket.account_is_active(uuid)` (rejecting deleted/banned accounts), and loads `AIContext` once per turn in `load_and_authorize`.
- **Least-Privilege DB Roles:**
  - `shoppilot_api` (`LOGIN`, `NOINHERIT`, `BYPASSRLS`): Holds `SELECT` on core tables, `INSERT` on `audit_logs`, append-only `SELECT/INSERT` on `messages`, and **no** unrestricted `UPDATE` on `public.orders`, `public.returns`, `public.pending_confirmations`, or `shoppilot_ticket.*`. All state transitions execute through `postgres`-owned `SECURITY DEFINER` functions (`search_path = ''`, explicit `EXECUTE` grants).
  - `shoppilot_ticket_worker`: Accesses ticket queues and shared business actions exclusively through fenced `SECURITY DEFINER` functions (`shoppilot_ticket.*`).
  - `anon` / `authenticated`: Zero direct table/sequence write grants; RLS enforces row isolation on all 39 tables.

---

## 4. Structured Request Planner & LangGraph `ChatGraph`

`ChatGraph` replaces legacy dual-stage intent/operation selection and the regex corroboration veto (`_corroborated_business`) with a single-call structured planner and deterministic 3-path rendering.

```mermaid
flowchart TD
    Start(["POST /conversations/{id}/messages"]) --> Auth["load_and_authorize (1 AIContext + AgentState v3)"]
    Auth --> Fast{"Deterministic Fast Path?"}
    Fast -->|"Greeting / Thanks / Generic Affirm w/o Pending"| PathA["Path A: 0-LLM Template or Clarify"]
    Fast -->|"Active Pending Confirmation Reply"| Confirm["handle_confirmation -> verify_outcome -> Path A Receipt"]
    Fast -->|"Explicit SKU / UUID / Selected Product"| ExecRead["execute_read_or_calc -> Path A"]
    Fast -->|"General NL Request"| Planner["structured_planner (1 Gemini call -> RequestPlan)"]
    Planner --> Resolver["plan_resolver.validate_and_resolve (Registry + UUID Grounding)"]
    Resolver -->|"Read / Calc"| ExecRead
    Resolver -->|"Mutation Proposal"| PrepConf["prepare_confirmation (10m TTL) -> Path A Card"]
    Resolver -->|"Knowledge / Policy"| PathC["Path C: Secured Public RAG (Embed + Gen + Cite)"]
    ExecRead -->|"len(replies) <= 1"| PathA
    ExecRead -->|"Multi-fact"| PathB["Path B: ResponseEvidence Synthesis"]
    PathA --> Commit["persist_and_emit (Verify Ownership/Citations -> DB -> SSE)"]
    PathB --> Commit
    PathC --> Commit
    Confirm --> Commit
```

- **`RequestPlan` (`services/api/app/schemas/request_plan.py`):** Closed Pydantic schema (`strict=True, extra="forbid", frozen=True`) covering `intent`, `operation`, `entity {type, selector, id, position}`, `requested_fields`, `parameters`, `missing_fields`, `ambiguity_reason`, and `unsupported_reason`. Treated as an untrusted proposal.
- **`plan_resolver.py`:** Validates against `chat_tools.REGISTRY`, `AICapability`, `StrictToolModel`, `conflicting_request()`, and strict UUID-in-question/context grounding (blocking ungrounded IDs and hallucinated `date_from`/`date_to` ranges).
- **3-Path Rendering (`chat_synthesis.py`):**
  - **Path A (0 LLM calls):** Greetings, clarifications, single-reply reads (`OrderDetail`, `TicketDetail`, `ReturnPolicy`, `RefundBasis`, multi-row `Product` lists), confirmation cards, and all mutation receipts.
  - **Path B (1 LLM call):** Multi-fact synthesis constrained by `ResponseEvidence` (`facts`, `resource_ids`, `monetary_values`, `statuses`, `eligibility`, `action_outcome`, `citations`, `unavailable_fields`, `unsupported_capabilities`). `validate_outcome_guard()` rejects `"cancelled"`, `"refunded"`, `"paid"`, or `"settled"` unless `action_outcome == "executed"`.
  - **Path C (1 embed + 1 gen):** Secured public RAG (`rag.answer_query`).

---

## 5. Conversation Memory & Entity Resolution

- **`AgentState` v3 (`shoppilot_checkpoint`):** Stores `schema_version: 3`, `user_message_id`, `attempt_id`, `stage`, `active_topic`, `active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities` (max 5), `ordered_reference` (up to 10 positional slots), `conversation_summary` (max 12 topic phrases), and `context_message_id`. Backward-compatible with v2 checkpoints.
- **Security & Precedence:** `AIContext` and DB pools remain in `Runtime[Execution]`, never in checkpoints. Persisted `active_*_id` values are treated as hints and revalidated against DB ownership on every turn. Explicit SKUs/UUIDs in the current message override active state; multiple candidates trigger `ambiguity_reason`.
- **Serialization & Idempotency:** `ChatAdmissionRegistry` / `ChatLease` enforces one active send per conversation in-process (`409 ChatBusy`), backed by PostgreSQL unique indexes on `(conversation_id, client_message_id)`. Replaying an identical `client_message_id` returns the persisted reply with `0` LLM calls; mismatched content returns `409`.

---

## 6. RAG, Embeddings, Retrieval & Citation Validation

- **Ingestion (`documents.py`):** Admin-only PDF upload (configurable `MAX_DOCUMENT_SIZE`: `20 MiB` dev default / `5 MiB` Render Free; `MAX_MULTIPART_BODY_BYTES`: `21 MiB` dev / `6 MiB` Render Free) to private Storage (`20 MiB` bucket limit preserved), `pypdf` extraction (75 MB per-stream decompression limits, `_MAX_PDF_PAGES=500`, `_MAX_EXTRACTED_UTF8_BYTES=4 MiB`), deterministic ~800-token chunking with ~100-token overlap, 768-dim Gemini embeddings, transactional chunk insertion, and `FOR UPDATE SKIP LOCKED` stale-claim recovery (`120s` lease, `40s` renewal).
- **Retrieval (`retrieval.py`):** `_ROLE_VISIBILITY` maps `customer` and `ai` to `public` only (`admin` sees `public + internal`). Queries are bounded to 3,200 UTF-8 bytes, embedded once, and matched against `ready` chunks with `K=5` and `RAG_MAX_COSINE_DISTANCE = 1.0`.
- **Prompt & Citation Validation (`rag_prompt.py`, `generation.py`):** Evidence is serialized as untrusted JSON within a 24 KiB whole-chunk budget. Gemini returns structured JSON (up to 4 claims, 2 quotes/claim). Server-side validation enforces verbatim quote matching against the current request's chunks and binds literal numeric values and UUIDs to the supporting quote (`validate_citations`). The final assistant transaction re-locks and re-verifies document `ready` + `public` status before commit. Citation checks verify evidence linkage, not general semantic entailment.

---

## 7. Agent Tools & Durable Confirmations

### Tool Registry (`chat_tools.REGISTRY`)

- **Read/Calc Tools:** `search_products`, `list_orders`, `get_order` (includes `payment_status`), `list_tickets`, `get_ticket`, `check_return_policy`, `calculate_refund`, `get_refund_status`.
- **Confirmed Mutation Tools:** `prepare_order` → `create_order` (creates `pending` order and directs to `/orders/[id]` for UI payment), `cancel_order`, `initiate_return`, `create_ticket` (with preflight `find_matching_open_ticket` duplicate prevention).
- **Capability Projection (`capabilities.py`):** `ApplicationCapability` projects enabled tools and workflow flags directly into `structured_planner.py` and `rag_prompt.py`, replacing hardcoded KB abstention patches.

### Durable Action Confirmations (`public.pending_confirmations`)

- **10-Minute TTL (`PD-08`):** Bound to `(customer_id, conversation_id, operation_type, target_resource_id, parameters_hash, expected_state_version, response_message_id, client_request_id)`.
- **Single-Use Execution:** `ChatGraph` `prepare_confirmation` creates at most one active `pending` row per conversation (superseding prior pending rows). `handle_confirmation` locks and consumes the row (`FOR UPDATE`), revalidates state version (e.g., rejects if order shipped before confirm), executes the deterministic service, and verifies the committed DB receipt via `verify_outcome` before rendering a Path A receipt. Generic `"yes"` without an active unexpired row routes to `clarify`.

---

## 8. Commerce, Payment, Cancellation, Return & Refund Workflows

```mermaid
stateDiagram-v2
    [*] --> pending: "POST /orders or AI create_order (stock deducted)"
    pending --> confirmed: "UI Simulated Payment succeeded"
    pending --> cancelled: "Customer/AI Cancel OR 30m Expiry Sweep (stock restored once)"
    confirmed --> processing: "Admin Fulfilment"
    confirmed --> cancelled: "Customer/AI Cancel (stock restored + refund decision)"
    processing --> shipped: "Admin Fulfilment"
    shipped --> delivered: "Admin Fulfilment"
    delivered --> refunded: "Whole-Order Return (<=30d) + Refund Settled"
    cancelled --> refunded: "Paid Cancellation Refund Settled"
```

- **Order Creation (`orders.py`):** Locks `products` (`ORDER BY id ASC FOR UPDATE`), computes authoritative `Decimal` totals from DB prices (`409 PRICE_CHANGED` if stale), deducts `products.stock`, sets `expires_at = created_at + 30 min`, and enforces `(customer_id, client_request_id)` + SHA-256 fingerprint idempotency.
- **Simulated Payment (`payments.py`):** UI-only (`POST /orders/{id}/payments`, `PD-06`). Acquires `lock_order_for_payment` (`FOR UPDATE`), verifies `pending` + `expires_at > now()`, records `public.payments` (`succeeded | failed`), and transitions to `confirmed` on success.
- **Pending Expiry (`order_expiry.py`):** Dual-path 30-minute expiration via lazy check in `simulate_payment` and periodic `expire_stale_pending_orders` (`FOR UPDATE SKIP LOCKED`, `actor_type = 'system'`), restoring stock at most once (`stock_restored_at IS NULL`).
- **Cancellation & Returns (`cancellations.py`, `returns.py`):** Whole-order scope (`PD-05`). Cancellation is permitted only in `pending` or `confirmed` (`PD-03`). Returns are permitted on `delivered` orders within 30 days (`UNIQUE(order_id)` active return) and enter `inventory_disposition = 'pending_inspection'` (`PD-07`); admins explicitly record `restocked` (increments stock once) or `damaged_discarded` via `POST /admin/returns/{id}/disposition`.
- **Refunds & Escalation (`refunds.py`, `escalations.py`):** Currency-matched inclusive auto-approval limits (`USD 50.00` for historical USD; `INR 500.00` for INR, `PD-04`/`PD-09`). Amounts `<= limit` auto-approve (`internally_approved`) and settle (`settlement = 'settled'`, `orders.status = 'refunded'`); higher amounts create `pending_review` + `escalations` rows. Paid `order_cancellation` escalations expose `approve`-only (`reject` returns `409`). Cumulative settled + reserved refunds never exceed `succeeded` `payments.amount`.

---

## 9. Autonomous AI `TicketWorker` & Admin HITL

- **Durable Queue (`shoppilot_ticket.jobs`, `ticket_worker.py`):** Workers claim jobs via `FOR UPDATE SKIP LOCKED` with a `20s` lease, `5s` heartbeat, `50s` lease horizon, per-attempt fencing tokens, and `32s` job deadline. Crash recovery reclaims expired leases and replays mutations idempotently via `uuid5(claim.id, op)`.
- **Autonomous Investigation (`ticket_graph.py`):** Categorizes tickets (`cancellation`, `return_refund`, `damaged_item`, `order_inquiry`, `policy_question`), prevents duplicate open tickets (`find_matching_open_ticket`), enforces `_customer_authorized_action` (category/assignment alone cannot trigger mutations), and invokes shared services via fenced `shoppilot_ticket.execute_business_action`.
- **Evidence-Gated Resolution:** `shoppilot_ticket.complete_fenced` transitions a ticket to `resolved` **only** when backed by a committed DB receipt (cancelled order, settled refund, verified order/product projection, or cited public RAG answer). Above-limit refunds and disputes route to `escalated`.
- **Admin HITL & Resumption (`admin_escalations.py`, `admin_tickets.py`):**
  - `POST /admin/escalations/{id}/approve | /reject | /acknowledge` validates `phase13.v2` SHA-256 `review_fingerprint` + `client_request_id`. On approval, `complete_ticket_escalation_resumption` settles the refund, posts a customer-visible `ticket_messages` update (for ticket-linked escalations), and resolves the ticket. `POST /admin/refunds/reconcile` recovers interrupted settlements.
  - `POST /admin/tickets/{id}/takeover` cancels active AI work and locks human ownership; `POST /admin/tickets/{id}/return-to-ai` queues a `nonfinancial` successor bound to the exact newest customer clarification.

---

## 10. Caching, Provider Quota Management & Reliability

- **Bounded In-Memory Caching (`ttl_cache.py`, no Redis):**
  - `_QUERY_EMBEDDING_CACHE`: Thread-safe LRU+TTL keyed by `(model, dimensions, prefix, normalized_query)`.
  - `_PUBLIC_RAG_CACHE`: Keyed by in-process `kb_version`, cross-process PostgreSQL fingerprint (`get_public_kb_fingerprint`), `visibility='public'`, `rag_max_cosine_distance`, model, dimensions, and normalized query, with post-query re-verification. Never caches `internal` docs, customer data, or provider errors.
- **Single-Call Structured Planner & Fast Paths:** `structured_planner.py` + `plan_resolver.py` handle explicit SKU/UUID lookups, list/detail/referential follow-ups, and strict/inclusive price filters deterministically (`0` planner LLM calls) before falling back to one `RequestPlan` Gemini call or Path C RAG.
- **Provider Concurrency & Retries:** `ProviderLimiters` (`gemini_generation_max_concurrency=2`, `gemini_embedding_max_concurrency=4`, `rag_provider_concurrency_wait_seconds=4.0`), `RetryPolicy` (`gemini_retry_window_seconds=10.0`, SDK retries disabled; `call_with_retries` preserves actual retry attempts on `ProviderCallError`), `gemini_generation_timeout_seconds=20.0`, and `SharedProviderBudget` (`shoppilot_guardrail`) share one absolute request deadline (`validate_provider_budget` < 60s).
- **Process & DB Reliability:** Single Uvicorn worker (`--workers 1`) supervised by `app/supervisor.py` (non-root `appuser` in `services/api/Dockerfile`, dynamic `PORT`, bounded `SIGTERM` shutdown, optional supervised `TicketWorker` with automatic crash recovery and `1s–5s` idle polling backoff); `BoundedExecutor` for auth (`4` concurrent, `5s` transport / `8s` total) and PDF CPU work (`2` concurrent); `psycopg_pool` (`1–10` connections, `DB_POOL_MAX_SIZE=5` in `render.yaml`, `5s` checkout, `10s` statement timeout).
- **Proxy, CORS & Health Contracts:** `CORS_ALLOWED_ORIGINS` (explicit allowlist, `*` rejected), `PROXY_HEADERS_ENABLED` + `FORWARDED_ALLOW_IPS` (explicit private/CGNAT CIDRs in `render.yaml`, `*` rejected in production), fail-closed `validate_production_settings()` (rejects privileged DB roles, non-TLS remote DSNs, missing `GEMINI_API_KEY` or `GEMINI_SHARED_BUDGET=false`), and bounded health endpoints (`/health` liveness, `/health/ready` & `/health/db` `3s` DB readiness, `/health/worker` reporting `200 disabled` vs `200 healthy` vs `503 unhealthy` from `TicketWorker` loop heartbeat).
- **Same-Container Process Non-Isolation:** Running FastAPI and `TicketWorker` inside one Render Free container shares the 512 MiB RAM / 0.5 CPU cgroup, filesystem (`/tmp`), and process environment (`DATABASE_URL`, `TICKET_WORKER_DATABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, Gemini keys); this is not a strong security isolation boundary, and DB least-privilege separation relies on PostgreSQL role credentials (`shoppilot_api` vs `shoppilot_ticket_worker`).
- **Observability:** Correlation middleware sets `X-Request-ID`; `ProviderMetrics` (`GET /admin/metrics`) tracks 42 bounded-label series (`planner_route_total`, `synthesis_path_total`, `confirmation_events_total`, `commerce_mutations_total`, `ticket_worker_resolutions_total`, etc.) with zero PII or IDs in labels.

---

## 11. Security, Guardrails & Audit Findings Summary

### Audit Findings (`F-001`–`F-014`) & Final Disposition

| ID        | Finding                                                                    | Final Status  | Resolution / Mitigation                                                                                                                   |
| --------- | -------------------------------------------------------------------------- | ------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| **F-001** | Regex veto (`_corroborated_business`) rejected `9/12` order paraphrases    | **Resolved**  | Replaced in Phase 21 with `RequestPlan` + `structured_planner` + `plan_resolver` (`0` `CLARIFY_VETO`).                                    |
| **F-002** | `synthesize_business_response` wasted a 10s LLM call on single-reply reads | **Resolved**  | Phase 20 Path A bypasses synthesis (`1 → 0` calls); Phase 28 adds Path B `ResponseEvidence`.                                              |
| **F-003** | Missing order cancellation, fulfilment, and inventory restoration          | **Resolved**  | Phases 23 & 25 (`orders` status trigger, `SECURITY DEFINER` transitions, `cancellations.py`).                                             |
| **F-004** | Missing simulated payment lifecycle and refund settlement                  | **Resolved**  | Phases 24–25 (`payments.py`, `refunds.py`, `INR ₹500` / `USD $50` limits, settlement).                                                    |
| **F-005** | Multi-call LLM pipeline latency & concurrency bottlenecks                  | **Mitigated** | Consolidated to 1 planner call + Path A 0-LLM + caches; concurrent quota failures persist (`conc=2` `4/6` fail, `conc=4` `8/8` fail).     |
| **F-006** | `TicketWorker` disabled & `TicketGraph` read-only                          | **Resolved**  | Phase 27 (`execute_business_action`, evidence-gated `resolved`, approval resumption); prod worker requires verified quota.                |
| **F-007** | Frontend `ticketIntent()` blocked `Tool.CREATE_TICKET` in chat             | **Resolved**  | Phase 26 (`T-26.5` / `T-26.7`) enabled confirmed `create_ticket` and removed `ticketIntent()`.                                            |
| **F-008** | Historical Phase 18A ~285s session-loss incident                           | **Mitigated** | `AUTH_CHECK_TIMEOUT_MS = 5000` in `proxy.ts` fails closed with `503` without clearing cookies; historical root cause remains unconfirmed. |
| **F-009** | No query embedding or public RAG caching                                   | **Resolved**  | Phase 29 (`T-29.3`) bounded in-memory LRU+TTL caches (no Redis).                                                                          |
| **F-010** | `build_customer_request_context` ran 3× per turn                           | **Resolved**  | Phase 22 (`T-22.1`) consolidated into 1 load in `load_and_authorize`.                                                                     |
| **F-011** | Hardcoded KB abstention patches instead of capability contract             | **Resolved**  | Phase 28 (`T-28.1`) `ApplicationCapability` code projection.                                                                              |
| **F-012** | Lack of structured `AgentState` & narrow `is_referential()` regexes        | **Resolved**  | Phase 22 `AgentState` v3 (`active_*_id`, `recent_entities`, `ordered_reference`).                                                         |
| **F-013** | Mocked Gemini tests & shared-process `TestClient` lifespan conflict        | **Resolved**  | Phase 19 (`conftest.py` guard) + `T-30.3` live Gemini eval (`136/150` calls, `0` security violations).                                    |
| **F-014** | `admin_overview` `LATERAL` join under 2s timeout                           | **Accepted**  | Measured `2.400 ms` at `1,200` tickets / `96,000` jobs (warm-buffer disposable workload only).                                            |

### Guardrails & Threat Findings (`H1`–`H6`)

- **H1/H2 (HTTP/Multipart Bounds):** Closed by received-byte limits (`413`), parse-time multipart bounds, duplicate-key rejection, and JSON depth caps.
- **H3 (Rate Limiting & Shared Budget):** Mitigated by `shoppilot_guardrail` PostgreSQL fixed-window limits and `SharedProviderBudget`; production deployment requires verified project-level quotas.
- **H4 (Claim-Level Evidence Linking):** Partially mitigated by verbatim quote + literal value/UUID binding (does not establish general semantic entailment).
- **H5 (Sensitive-Data Inventory):** Narrowed to projected fields; user-entered PII in prompts still reaches Gemini.
- **H6 (Telemetry):** Bounded fixed-label counters; no general keyword-refusal or secondary-LLM judge.

### Measured Performance & Live Evaluation Summary

- **Phase 20 Synthesis Bypass:** Reduced synthesis provider calls `1 → 0` across all 11 single-reply Path A categories (`207/207` offline, `82/82` Postgres).
- **Phase 21 `T-21.5` Live Planner:** `33/34` (`97.1%`) Stage B E2E routing, `12/12` (`100%`) Stage 0 paraphrases, `6/6` (`100%`) held-out `HO-01`–`HO-06`, `0` ungrounded IDs.
- **Phase 29 Live Benchmark & Caching:** Sequential `p95` improved `17.011s → 8.411s` (`conc=2` wall `22.289s → 12.335s`); closeout sequential `p50 = 1.3471s`, preliminary `p95 = 3.0346s` (`n=10`).
- **Phase 30 `T-30.3` Live Evaluation (`136/150` physical calls, `0` security violations):** Single-call Gemini transport `0.46s–2.12s` (`< 4s` business / `< 8s` RAG targets); `RagEvalLive` `30/30` HTTP `200`; Hindi/Romanized `M02`–`M06`, `M08` passed.

---

## 12. Current Architecture Limitations & Production-Readiness Requirements

1. **Provider Quota & Concurrency (`F-005`):** Process-local `gemini_generation_max_concurrency=2` does not pace upstream RPM/RPS. Production concurrency readiness and enabling `TicketWorker` in production require a verified, dedicated Gemini quota allocation.
2. **Single-Worker Process Scope:** Rate-limit admission (`ChatAdmissionRegistry`), in-memory caches, and `ProviderMetrics` are process-local (`--workers 1`); horizontal scaling multiplies limits.
3. **Live Semantic Boundaries:** Semantic prompt-injection resistance beyond tested attributed-quote shapes and multilingual/indirect hostile text is not claimed. Conservative edge cases (`C19` Turn 1 clarify, `rag-23` echoed-date block, `rag-30` warranty-conflict abstention, `L16` intent label on unsupported phrasing) remain documented.
4. **Auth Timeout Root Cause (`F-008`):** Mitigated via `5s` `503` timeout in `proxy.ts`, but the historical Phase 18A ~285s hang root cause remains unconfirmed.
5. **Production-Readiness Requirements (Phase 18C):** Verified production Gemini quotas (`TICKET_WORKER_ENABLED=0` retained in `render.yaml`), `MAX_DOCUMENT_SIZE=5242880` (`5 MiB`) / `MAX_MULTIPART_BODY_BYTES=6291456` (`6 MiB`) configured in `render.yaml` alongside `GEMINI_GENERATION_MAX_CONCURRENCY=1`, `GEMINI_EMBEDDING_MAX_CONCURRENCY=2`, `INGESTION_CPU_MAX_CONCURRENCY=1`, and `TICKET_WORKER_IDLE_MAX_SECONDS=5` (keeping API-only at `251.33 MiB`, 5 MiB PDF + active `TicketWorker` at `385.23 MiB`, and live local production Docker + Supabase Cloud idle/single-ticket run at `306.6–306.8 MiB` / `512 MiB` with `205.2 MiB` headroom and `0.17–0.96%` CPU; `15/15` manual production application acceptance and `13/13` manual production AI acceptance including RAG fallback passed), deployment ingress limits & parser isolation, paid `order_cancellation` `approve`-only policy (approved during Phase 30; no new policy decision needed), and production-volume index tuning (`F-014` only verified warm-buffer up to `96k` jobs). Live cloud `TicketWorker` verification so far covers startup, `/health/worker` (`200 healthy`), and one `waiting_customer` clarification job; full autonomous `resolved`, human approval, post-approval resumption, and duplicate prevention remain to be verified against cloud. Trivy image scan (`0` `CRITICAL`, `0` Python-package CVEs after removing system `pip` from runtime stage; `47` Debian 13.8 OS `HIGH`s have `fix=None`) and `orjson` removal (`meteorjson==3.13.0` via `langgraph==1.3.3` / `langgraph-checkpoint-postgres==3.3.0`) are complete.
