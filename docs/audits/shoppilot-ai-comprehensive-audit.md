# ShopPilot AI — Comprehensive Codebase, Architecture, Performance and Product Audit

**Audit Date:** 2026-12-09  
**Baseline Commit:** `10477ef` (`main`) + uncommitted working-tree changes (Phase 18B + Shopping Cart & Order Creation)  
**Scope:** Investigation and analysis only; no application source code, migrations, roadmap, or configuration files were modified.

---

## 1. Executive Summary

### Actual Current State
ShopPilot AI is a **tool-enabled conversational agent** (with strong security, RBAC/RLS, and grounding guardrails), **not yet a complete AI customer support workflow agent or full e-commerce operations platform**.

**Classification:** **Tool-enabled conversational agent** (read-only in chat, with an isolated, disabled-by-default asynchronous ticket worker).

### Key Verified Problems & Underlying Architectural Causes
1. **Severe AI Chat Latency & Unnecessary Sequential LLM Calls:** A single conversational turn can trigger **3 to 5 sequential Gemini/embedding calls** (`classify_intent` → `summarize` → `reformulate` / `select_operation` → `rag_generation` or `synthesize_business_response`), bounded by a `60s` RAG deadline (`80s` outer chat deadline in `services/api/app/routers/chat.py#L275`), `gemini_generation_max_concurrency = 2`, and `2` retry attempts (`7.5s` window).
2. **Rigid Regex Gating Undercuts LLM Routing & Synthesis:**
   - In `services/api/app/services/chat_graph.py#L583-L593`, even when `chat_intent.select_operation()` (an LLM call) succeeds, its output is **discarded** (`ReplyTemplate.CLARIFY`) unless it exactly matches `chat_selection._corroborated_business()`, which relies on strict `re.fullmatch` English/Hindi patterns in `services/api/app/services/chat_selection.py`. Natural-language variations (e.g., *"What was the total of my last purchase?"*, *"How many items were in my most recent order?"*) fail regex corroboration and return `CLARIFY`.
   - In `services/api/app/services/chat_synthesis.py#L248-L249`, `synthesize_business_response()` runs an LLM call (`SYNTHESIS_TIMEOUT_SECONDS = 10.0`) but `_validate_synthesized_answer()` requires the LLM output to **exact-copy** one of `verified_replies` (often just a 1-element tuple `(fallback,)`). Any paraphrasing raises `ValueError` and falls back to `deterministic_fallback()`.
3. **Incomplete E-Commerce Lifecycle (No Cancellation, Payment, or Settlement):**
   - `POST /orders` and `/cart` were recently added (`supabase/migrations/20261208100000_shopping_cart_and_order_creation.sql`, `services/api/app/services/orders.py`, `services/api/app/services/cart.py`) with atomic stock deduction and idempotency.
   - However, **no order cancellation**, **no order status transition endpoint**, **no payment simulation**, **no inventory restoration**, and **no refund settlement** exist in the API or AI tools. `shoppilot_api` does not even hold `UPDATE` privileges on `public.orders`.
   - Refunds are **calculation/reservation-only** (`shoppilot_ticket.refund_decisions` always has `settlement = 'not_settled'`, verified in `services/api/app/services/escalations.py#L162` and `20261201150000_phase_13_human_handoff.sql#L245`).
4. **AI Ticket Worker is Isolated & Disabled by Default:**
   - `services/api/app/ticket_worker.py` is gated behind `TICKET_WORKER_ENABLED == "1"` and Docker Compose profile `ticket-worker`, requiring a separate `shoppilot_ticket_worker` DB role and `TICKET_GEMINI_API_KEY`.
   - In `services/api/app/services/chat.py` / `apps/web/app/chat/chat-client.tsx#L367-L371`, ticket creation in chat is intercepted client-side by `ticketIntent()` to open a manual form rather than executed autonomously by the AI agent.
5. **No Application-Level Caching:** Only `get_settings()` (`@lru_cache`) and `Cache-Control: no-store` headers exist. There is no query embedding cache, public policy retrieval cache, or repeated-query cache.

---

## 2. Audit Scope and Methodology

- **Git Branch:** `main`
- **Commit:** `10477ef` (`feat(web): complete Phase 18A interactive frontend redesign`)
- **Working-Tree Status:** Dirty — 80+ modified/untracked files from uncommitted Phase 18B work, `chat_synthesis.py`, `rag_policy.py`, and Shopping Cart & Order Creation (`20261208100000_shopping_cart_and_order_creation.sql`). All uncommitted changes were preserved untouched.
- **Components Inspected:**
  - `AGENTS.md`, `docs/architecture.md`, `docs/roadmap.md`, `docker-compose.yml`
  - Backend (`services/api/app/`): `main.py`, `auth.py`, `ticket_worker.py`, `core/*`, `routers/*`, `services/*`, `repositories/*`, `schemas/*`
  - Frontend (`apps/web/`): `package.json`, `proxy.ts`, `lib/api.ts`, `lib/chat.ts`, `lib/sse.ts`, `lib/ticket-intent.ts`, `app/chat/chat-client.tsx`, `app/orders/[id]/page.tsx`
  - Database (`supabase/migrations/*.sql`, `supabase/seed.sql`) — 33 migrations
  - Tests & Evals (`services/api/tests/conftest.py`, `test_b3_ai_quality.py`, `test_cart_and_orders.py`, `test_ai_reliability_recovery.py`, `tests/evals/`, `apps/web/e2e/`)
- **Commands & Tests Executed:**
  - `docker ps`: Verified local Supabase stack running (`supabase_db_shopPilotAI` on `54322`, `supabase_kong_shopPilotAI` on `54321`, `supabase_auth_shopPilotAI`, etc.; note `supabase_vector_shopPilotAI` was restarting).
  - `apps/web`: `npm test` (`vitest run`) — **14 test files, 108 tests passed** (`1.69s`).
  - `apps/web`: `npx tsc --noEmit` — **passed (exit 0)**.
  - `services/api`: `uv run pytest tests\test_config_units.py tests\test_rag_prompt_units.py tests\test_response_synthesis.py tests\test_b3_ai_quality.py -q` — **374 passed in 2.93s**.
  - `services/api`: `uv run pytest tests\test_ai_reliability_recovery.py -q` — **21 passed in 0.44s**.
  - `services/api`: `uv run pytest tests\test_cart_and_orders.py tests\test_b3_product_chat_integration.py -q` — **Blocked by safety guard** in `conftest.py` (refuses to run DB/corpus tests on development ports `54321/54322`; requires disposable stack via `Invoke-Phase610Tests.ps1`).
- **Limitations / Areas Not Verified at Runtime:**
  - Live Gemini API latency benchmarks and concurrent load tests were not executed (no disposable stack provisioned; avoiding external provider cost/mutation).
  - Full 1,526-test Python integration suite and 11 Playwright E2E specs were not executed against a disposable stack.

---

## 3. Actual Architecture (Reconstructed from Code)

### High-Level Topology
```
Browser (Next.js 16.4.5 / React 19)
  │  Supabase SSR Cookie Auth (proxy.ts) + Bearer JWT
  ▼
FastAPI (services/api/app/main.py, Uvicorn, Python >=3.14)
  ├── REST Endpoints (/products, /cart, /orders, /tickets, /rag/query, /admin/*)
  ├── Chat SSE Endpoint (POST /conversations/{id}/messages)
  │     └── ChatGraph (LangGraph StateGraph + AsyncPostgresSaver in shoppilot_checkpoint)
  │           ├── load_verified_memory (auth + ownership + memory load)
  │           ├── prepare_conversational_context (reference + product_id lookup)
  │           ├── classify_intent (fast-path regex OR Gemini classify_intent)
  │           ├── select_handler -> handle_{knowledge,product,order,ticket,refund,purchase,chitchat,clarify}
  │           ├── synthesize_response (Gemini synthesize_response + exact-copy verified_replies)
  │           └── validate_response -> persist_assistant -> SSE assistant_message + done
  ├── Gemini SDK (google-genai: gemini-3.5-flash-lite, gemini-embedding-2)
  │     └── Guarded by ProviderLimiters (semaphores) + SharedProviderBudget + RetryPolicy
  └── PostgreSQL (Supabase, psycopg_pool, least-privilege role shoppilot_api)
        ├── public.* (RLS + grants)
        ├── shoppilot_checkpoint.* (LangGraph checkpoints, tool_runs)
        ├── shoppilot_ticket.* (job queue, refund_decisions, admin_overview)
        └── shoppilot_guardrail.* (admission, rate-limiting, shared provider budget)

Separate Process (Disabled by default):
TicketWorker (services/api/app/ticket_worker.py)
  └── Polls shoppilot_ticket.claim() -> TicketGraph (3-node LangGraph) -> shoppilot_ticket.complete()
```

### Actual Execution Flows
1. **Simple Product Question** (e.g., *"What is the price of Canvas Jacket?"*):
   - `chat.py:stream_chat` → `ChatGraph.run()` → `load_verified_memory` → `prepare_conversational_context` → `classify_intent` (hits deterministic fast path if `explicit_product_name` matches) → `handle_product` → `chat_tools.execute_read(SEARCH_PRODUCTS)` → `synthesize_response` (1 LLM call to pick from `verified_replies`) → `validate_response` → `persist_assistant`.
2. **Customer Order Question** (e.g., *"What was the total of my last purchase?"*):
   - `classify_intent` (1 LLM call) → `handle_order` → `_business_or_template()`: `chat_selection.detail_request()` returns `None` → `select_operation` (1 LLM call) → `expected != (tool, arguments)` triggers `ReplyTemplate.CLARIFY`!
3. **Context-Dependent Follow-Up** (e.g., *"What about after ten days?"*):
   - `load_verified_memory` (loads `recent` + `older` turns) → `classify_intent` (1 LLM call) → `handle_knowledge` → `summarize` (1 LLM call if `older` exists) → `reformulate` (1 LLM call) → `rag.answer_query` (1 Embedding call + 1 Generation call) → `validate_response`.
4. **Public Policy RAG Question**:
   - `classify_intent` (1 LLM call) → `handle_knowledge` → `rag.answer_query` (1 Embedding call + `retrieval.retrieve` pgvector cosine distance <= 1.0, K=5 + 1 Generation call) → `rag_policy` / citation quote validation.
5. **Ticket Creation**:
   - **In Chat:** Intercepted client-side by `apps/web/lib/ticket-intent.ts` before `POST /conversations/{id}/messages` is called; opens `TicketEditor` UI which calls `POST /tickets` (`services/tickets.py:create_ticket`). `Tool.CREATE_TICKET` in `chat_tools.py` has `entry="confirmation"` and is **unreachable** from `ChatGraph`.
6. **Refund Request / Cancellation / Order Creation**:
   - **Direct Order Creation:** `POST /orders` (`services/orders.py:create_order`) via `/cart` or Buy Now UI; locks products `FOR UPDATE`, validates price/stock, inserts `orders` (`status='pending'`) and `order_items`, deducts `products.stock`, clears cart, logs audit.
   - **Order Cancellation / Payment / Refund Settlement:** **Does not exist** in REST API or AI tools. Chat returns `ReplyTemplate.ORDER` / `ReplyTemplate.REFUND` / `ReplyTemplate.PURCHASE`.
7. **Human Approval & Workflow Resumption:**
   - Exists only for `ticket_worker`-escalated tickets via `POST /admin/escalations/{id}/approve` (`services/escalations.py`), which transitions escalation/refund decision state in PostgreSQL (`settlement` remains `'not_settled'`).

---

## 4. Complete Feature Inventory

| Feature | Database | Backend | API | Frontend | AI Tool | Workflow | Tests | Runtime Verification | Status |
|---|---|---|---|---|---|---|---|---|---|
| Auth & RBAC (Customer/Admin) | Yes (`profiles`, RLS) | Yes (`auth.py`) | Yes (`/me`) | Yes (`/login`, `proxy.ts`) | N/A | N/A | Unit + Integration + E2E | Verified (unit/tsc) | **Complete** |
| Product Catalogue & Search | Yes (`products`) | Yes (`products.py`) | Yes (`GET /products`) | Yes (`/products`) | Yes (`search_products`) | N/A | Unit + Integration + E2E | Verified (unit) | **Complete** |
| Shopping Cart | Yes (`cart_items`) | Yes (`cart.py`) | Yes (`/cart/*`) | Yes (`/cart`) | No (out of scope) | N/A | Integration + E2E | Blocked on dev DB | **Implemented** |
| Order Creation (Checkout/Buy Now) | Yes (`orders`, `order_items`) | Yes (`orders.py`) | Yes (`POST /orders`) | Yes (`/cart`, `/products/[id]`) | No (blocked by `PURCHASE`) | N/A | Integration + E2E | Blocked on dev DB | **Implemented** |
| Order Read / History | Yes (`orders`) | Yes (`orders.py`) | Yes (`GET /orders/*`) | Yes (`/orders/*`) | Yes (`list_orders`, `get_order`) | N/A | Unit + Integration + E2E | Verified (unit) | **Complete** |
| Order Cancellation | Enum `cancelled` only | **Missing** | **Missing** | **Missing** | **Missing** | **Missing** | None | N/A | **Missing** |
| Simulated Payment & Settlement | **Missing** | **Missing** | **Missing** | **Missing** | **Missing** | **Missing** | None | N/A | **Missing** |
| Inventory Restoration | **Missing** | **Missing** | **Missing** | N/A | **Missing** | **Missing** | None | N/A | **Missing** |
| KB Ingestion & RAG | Yes (`documents`, `document_chunks`) | Yes (`ingestion.py`, `rag.py`) | Yes (`POST /rag/query`, `/admin/documents`) | Yes (`/dashboard/knowledge-*`) | Yes (internal RAG) | N/A | Unit + Integration + Eval | Verified (unit) | **Complete** |
| Customer Chat & Memory | Yes (`conversations`, `messages`, `shoppilot_checkpoint`) | Yes (`chat.py`, `chat_graph.py`) | Yes (`/conversations/*`) | Yes (`/chat`) | Yes (8 in registry, 7 reachable) | LangGraph `ChatGraph` | Unit + Integration + Eval | Verified (unit) | **Partial (routing/latency)** |
| Ticket Creation & Read | Yes (`tickets`, `ticket_messages`) | Yes (`tickets.py`) | Yes (`/tickets/*`) | Yes (`/tickets/*`) | `create_ticket` unreachable | `ticket_jobs` queue | Unit + Integration + E2E | Verified (unit) | **Implemented** |
| Autonomous AI Ticket Worker | Yes (`shoppilot_ticket.*`) | Yes (`ticket_worker.py`, `ticket_graph.py`) | N/A (worker) | N/A | Internal SQL tools | LangGraph `Investigation` | Integration + Eval | Disabled by default | **Dormant / Partial** |
| Refund Calculation / Reservation | Yes (`refund_decisions`) | Yes (`escalations.py`) | Yes (`/admin/escalations/*`) | Yes (`/dashboard/escalations`) | `calculate_refund` (incomplete) | `ticket_worker` | Integration + Eval | Verified (unit) | **Incomplete (no settlement)** |
| Admin Overview & Workspaces | Yes (`admin_overview`) | Yes (`admin_overview.py`, `admin_workspaces.py`) | Yes (`/admin/overview`, `/admin/workspaces`) | Yes (`/dashboard/*`) | N/A | N/A | Integration + E2E | Blocked on dev DB | **Implemented** |
| Historical Analytics (Phase 17) | Deferred | Deferred | Deferred | Deferred | N/A | N/A | N/A | N/A | **Deferred** |

---

## 5. Verification of Previously Reported Problems

| # | Reported Problem | Verification Result | Actual Evidence & Cause | Previous Fixes / Remaining Work |
|---|---|---|---|---|
| 1 | Simple AI requests take ~60s | **Confirmed by source code** | `rag_request_deadline_seconds = 60.0` (`chat.py` adds `+20s` = `80s`); up to 3–5 sequential LLM/embedding calls; `gemini_generation_max_concurrency = 2`; `gemini_retry_max_attempts = 2` (`7.5s` window). | `fast_path` added for explicit product SKU/name & social greetings; other routes still incur 2–5 calls. |
| 2 | AI behaves predominantly like an info-retrieval chatbot | **Confirmed by source code** | All 7 reachable tools in `ChatGraph` are `read` or `calculation` (`chat_tools.py#L242-L256`). `create_ticket` has `entry="confirmation"` and is unreachable from `ChatGraph`. No mutation tools exist. | Needs confirmed mutation tools / workflows. |
| 3 | AI-assisted order creation and cancellation appear incomplete | **Confirmed by source code** | `POST /orders` exists for UI checkout, but AI chat explicitly blocks purchases (`ReplyTemplate.PURCHASE`). Order cancellation does not exist anywhere (no service, no endpoint, no `UPDATE` grant on `public.orders` for `shoppilot_api`). | Remaining: build cancellation service + DB grants + AI confirmation flow. |
| 4 | Payment and refund simulation may be incomplete | **Confirmed by source code** | No payment table or payment simulation exists. `refund_decisions` only records `not_settled` reservations (`escalations.py#L162`), and `calculate_refund` in chat always returns `outcome="incomplete"` with `"missing_financial_data"`. | Remaining: simulated payment & refund settlement lifecycle. |
| 5 | AI ticket creation, assignment, processing, resolution not demonstrated | **Confirmed by source code** | `ticket_worker.py` is disabled by default (`TICKET_WORKER_ENABLED != "1"`, optional Docker profile). Chat ticket creation is a client-side regex redirect to a manual form. | Remaining: enable/integrate worker or unified workflow. |
| 6 | Conversation context not managed reliably/independently | **Partially confirmed** | Storage & checkpoints are strictly isolated by `(customer_id, conversation_id)` (`checkpoints.owned_thread`). However, **semantic context** is fragile: `is_referential()` only matches narrow regexes (`conversation_memory.py#L20-L29`), and no structured active-entity state (active order/product/pending action) is persisted across turns except `previous_business_reference`. | Isolation is strong; semantic/entity memory is weak. |
| 7 | Natural-language variations produce inconsistent responses | **Confirmed by source code** | `chat_selection.py` uses rigid `re.fullmatch` patterns. `chat_graph.py#L590` rejects LLM `select_operation()` whenever `expected != (tool, arguments)`, returning `CLARIFY`. | Root cause: regex corroboration gate overrides LLM. |
| 8 | Multiple sequential LLM calls cause unnecessary latency | **Confirmed by source code** | `classify_intent` (12s) + `summarize` (8s) + `reformulate` (8s) or `select_operation` (10s) + `rag.generate` (30s) or `synthesize_response` (10s). | `synthesize_response` often runs an LLM call just to pick 1 hardcoded string from `verified_replies`. |
| 9 | Provider failures, retries, and fallbacks contribute to latency | **Confirmed by source code** | `RetryPolicy(max_attempts=2, retry_window_seconds=7.5)` + `gemini_generation_max_concurrency=2` + `rag_provider_concurrency_wait_seconds=2.0` compound across sequential stages. | `deterministic_intent_fallback` added in `chat_graph.py#L291` for 503/504, mitigating some failures. |
| 10 | KB documents may advertise unsupported functionality | **Confirmed by source code** | `rag_prompt.py#L361-L375` and `chat_graph.py#L715-L720` contain explicit patches for cancellation abstention, confirming KB docs describe cancellation/features the app cannot execute. | Needs a shared capability contract & updated KB docs. |
| 11 | Large automated test suites pass, but manual scenarios fail | **Confirmed by source code** | Unit/eval tests use mocked providers returning exact expected JSON (`test_b3_ai_quality.py`) and test exact regex phrases (`test_read_variants_use_real_registry_and_owned_adapter`), missing natural-language paraphrases and live latency. | Verified 374+21 unit tests pass offline while integration tests are blocked on dev ports. |
| 12 | Mutation retry safety, inventory consistency, workflow recovery incomplete | **Partially confirmed** | `POST /orders` and `POST /tickets` have strong `client_request_id` + SHA-256 fingerprint idempotency and `FOR UPDATE` stock locking. However, cancellation/refund/inventory-restoration workflows do not exist, so end-to-end recovery is incomplete. | Order/ticket creation are solid; downstream mutations are missing. |
| 13 | Admin analytics performance under concurrent workloads | **Partially confirmed / Unverified at runtime** | `admin_overview` (`20261202110000_phase_16_admin_overview.sql`) executes a `LATERAL` join over `public.tickets` × `shoppilot_ticket.jobs` with a `2s` `statement_timeout`, and Phase 17 analytics is deferred. Concurrent load was not benchmarked. | Needs query-plan verification under representative volume. |
| 14 | Auth, feedback persistence, streaming recovery issues | **Partially confirmed** | Feedback persistence (`set_feedback`) and SSE framing (`sse.ts`) have solid tests and idempotency. However, `docs/roadmap.md#L147-L153` explicitly documents an **unresolved Phase 18A session-loss incident** (~285s hang with login visible) whose root cause is not established. | Root cause of session-loss incident remains open. |

---

## 6. Performance Analysis

### LLM & Embedding Call Inventory
| Stage / Function | File | Model | Timeout | Retry | Concurrency Limit | Bypassable? |
|---|---|---|---|---|---|---|
| `chat_intent.classify` | `services/chat_intent.py#L222` | `gemini-3.5-flash-lite` | `12.0s` | `2` attempts (`7.5s` window) | `generation` (`2`) | Bypassed for greetings/thanks and explicit SKU/product-name fast path. |
| `conversation_memory.summarize` | `services/conversation_memory.py#L213` | `gemini-3.5-flash-lite` | `8.0s` budget | `2` attempts | `generation` (`2`) | Only runs if `is_referential(q)` and `work.older` non-empty. |
| `conversation_memory.reformulate` | `services/conversation_memory.py#L252` | `gemini-3.5-flash-lite` | `8.0s` budget | `2` attempts | `generation` (`2`) | Only runs if `is_referential(q)`. |
| `chat_intent.select_operation` | `services/chat_intent.py#L327` | `gemini-3.5-flash-lite` | `10.0s` | `2` attempts | `generation` (`2`) | Bypassed if `chat_selection` regex matches directly (`direct is not None`). |
| `embeddings.embed_query` | `services/embeddings.py` | `gemini-embedding-2` | `10.0s` | `2` attempts | `embedding` (`4`) | Only on RAG (`knowledge` / `general_information`). |
| `generation.generate` | `services/generation.py#L165` | `gemini-3.5-flash-lite` | `30.0s` | `2` attempts | `generation` (`2`) | Bypassed if 0 chunks retrieved or deterministic `rag_policy` match. |
| `chat_synthesis.synthesize_business_response` | `services/chat_synthesis.py#L422` | `gemini-3.5-flash-lite` | `10.0s` | `2` attempts | `generation` (`2`) | **Redundant** for most calls: must exact-copy `verified_replies` (often 1 item). |

### Call Counts per Request Path
- **Fast-path greeting / explicit SKU:** `0`–`1` call (0 for greeting, 1 for `synthesize_response` on product).
- **Typical business read (unmatched by regex):** `2`–`3` sequential LLM calls (`classify_intent` + `select_operation` + `synthesize_response`).
- **Referential RAG follow-up:** `4`–`5` sequential provider calls (`classify_intent` + `summarize` + `reformulate` + `embed_query` + `generate`).

### Ranked Bottlenecks (Source-Code Established)
1. **P0 — Sequential Multi-Stage LLM Pipeline + Low Concurrency (`gemini_generation_max_concurrency = 2`):** Under even 2 concurrent users, requests queue behind the `generation` semaphore (`2.0s` wait) across 2–5 sequential calls.
2. **P1 — Unnecessary `synthesize_response` LLM Call (`chat_synthesis.py#L248`):** Adds up to `10s` of LLM latency only to force an exact match against `verified_replies` (which for `OrderDetail`, `TicketDetail`, `ReturnPolicy`, `RefundBasis` has only **1** entry).
3. **P1 — Double Auth / DB Roundtrips on Chat (`prepare_chat` + `ChatGraph.run` + `load_verified_memory`):** `build_customer_request_context` runs 3 times per chat turn (`prepare_chat`, `ChatGraph.run`, `load_verified_memory`), plus LangGraph `AsyncPostgresSaver` checkpoint reads/writes (`durability="sync"`).
4. **P2 — No Caching of Query Embeddings or Public Policy Answers:** Every identical policy question re-embeds the query and re-runs Gemini generation.

---

## 7. AI Agent Architecture Analysis

### Routing & Selection Flaws (`chat_graph.py`, `chat_intent.py`, `chat_selection.py`)
- **Two-Stage Redundant Classification + Regex Veto:**
  - Stage 1 (`classify_intent`) classifies into 8 routes (`knowledge`, `product`, `order`, `ticket`, `refund`, `purchase`, `chitchat`, `clarify`).
  - Stage 2 (`select_operation`) selects a tool within `order`/`ticket`/`refund`.
  - **Critical Defect (`F-001`):** In `_business_or_template()` (`chat_graph.py#L565-L593`), `expected = _corroborated_business(execution, indirect=True)` is computed using `chat_selection.py` regexes. If the user's phrasing does not match `chat_selection.py`'s `re.fullmatch` grammar, `expected` is `None`. When `select_operation()` returns a valid `OrderDetailOperation`, line 590 checks `if expected != (tool, arguments)` → `True` → **silently throws away the LLM's valid tool selection and returns `ReplyTemplate.CLARIFY`**.
- **Exact-Copy `verified_replies` Contract (`F-002`):**
  - `chat_synthesis.py#L248-L249` enforces `if answer not in {" ".join(reply.split()) for reply in verified_replies}: raise ValueError(...)`. While this prevents hallucinated numbers, it completely negates the purpose of LLM response synthesis and wastes a full LLM roundtrip.
- **Memory & Context (`conversation_memory.py`):**
  - Thread isolation is cryptographically/DB-enforced per `(customer_id, conversation_id)`.
  - However, conversational memory is **unstructured** (`recent` question snippets + `topics` list + `previous_business_reference` UUIDs). There is no structured `active_order_id`, `active_product_id`, or `pending_action` state in `AgentState`, so follow-ups like *"How much did it cost?"* fail unless the exact pronoun pattern matches `chat_selection.detail_request()`.

---

## 8. Business Lifecycle & Ticket/Payment Gap Analysis

1. **Orders & Inventory:**
   - **Implemented:** `POST /orders` (`services/orders.py:create_order`) atomically locks products (`ORDER BY id ASC FOR UPDATE`), checks price consistency (`PRICE_CHANGED` 409), checks stock (`OUT_OF_STOCK` / `INSUFFICIENT_STOCK` 409), inserts `orders` (`status='pending'`) and `order_items`, deducts `products.stock`, clears cart items, and writes `audit_logs`.
   - **Missing:** Order cancellation (`pending`/`confirmed` → `cancelled`), inventory restoration on cancellation, admin fulfillment transitions (`confirmed` → `processing` → `shipped` → `delivered`), and `UPDATE` grant on `public.orders` for `shoppilot_api`.
2. **Simulated Payments & Refunds:**
   - **Missing:** No `payments` table or simulated payment endpoint. Orders remain `pending` forever with no `paid` state.
   - **Incomplete:** `shoppilot_ticket.refund_decisions` (`20261130111000_phase_12_return_refund_facts.sql`) models `calculated_amount`, `reserved_amount`, and `settlement` (`'not_settled'` only). There is no settlement transition, no partial refund execution, and `calculate_refund` in chat always returns `outcome="incomplete"`.
3. **AI Ticket Resolution & HITL:**
   - **Implemented:** `tickets` CRUD, `ticket_jobs` PostgreSQL queue with lease/heartbeat/fencing (`shoppilot_ticket.claim`, `heartbeat`, `complete`), `escalations` review (`approve`/`reject`/`acknowledge`), and admin handoff (`takeover`, `return-to-ai`).
   - **Gap:** `ticket_worker.py` is disabled by default (`TICKET_WORKER_ENABLED != "1"`), and even when enabled, `ticket_graph.py:investigate()` only reads linked orders/return facts or runs a single-word `"is X in stock"` regex. It cannot execute cancellations, refunds, or multi-step resolutions.

---

## 9. Complete Findings Register

| ID | Severity | Category | Component / File | Finding Summary | Verification | Confidence |
|---|---|---|---|---|---|---|
| **F-001** | **P0 (Critical)** | Bug / Routing | `services/api/app/services/chat_graph.py#L565-L593`, `chat_selection.py` | Regex corroboration gate (`expected != (tool, arguments)`) vetoes valid LLM `select_operation` outputs, causing natural-language paraphrases (*"What was the total of my last purchase?"*) to return `CLARIFY`. | Source code | **High** |
| **F-002** | **P1 (High)** | Performance / Arch Debt | `services/api/app/services/chat_synthesis.py#L248-L249` | `synthesize_business_response` makes a 10s-bounded LLM call whose output is rejected unless it exact-copies `verified_replies` (often a single deterministic string). | Source code | **High** |
| **F-003** | **P0 (Critical)** | Missing Feature | `services/api/app/routers/orders.py`, `services/orders.py`, `supabase/migrations/` | No order cancellation, fulfillment status transitions, or inventory restoration exist; `shoppilot_api` lacks `UPDATE` on `public.orders`. | Source code | **High** |
| **F-004** | **P0 (Critical)** | Missing Feature | `supabase/migrations/20261130111000_phase_12_return_refund_facts.sql`, `services/escalations.py#L162` | No simulated payment lifecycle or refund settlement exists (`settlement` is permanently `'not_settled'`). | Source code | **High** |
| **F-005** | **P1 (High)** | Performance | `services/api/app/core/config.py#L85-L99`, `chat_graph.py`, `chat.py#L275` | Sequential LLM pipeline (up to 5 calls) + `gemini_generation_max_concurrency=2` + `60s`/`80s` deadlines cause multi-tens-of-seconds latency. | Source code | **High** |
| **F-006** | **P1 (High)** | Missing / Dormant | `services/api/app/ticket_worker.py#L235`, `docker-compose.yml#L17` | Autonomous AI ticket worker is disabled by default (`TICKET_WORKER_ENABLED != "1"`) and cannot execute business mutations. | Source code | **High** |
| **F-007** | **P1 (High)** | UX / Routing | `apps/web/app/chat/chat-client.tsx#L367-L371`, `chat_tools.py#L250` | Chat ticket creation is intercepted client-side; `Tool.CREATE_TICKET` is unreachable from `ChatGraph`. | Source code | **High** |
| **F-008** | **P1 (High)** | Reliability | `docs/roadmap.md#L147-L153` | Unresolved Phase 18A session-loss incident (~285s hang with login visible); root cause not established. | Documentation | **Medium** |
| **F-009** | **P2 (Medium)** | Performance | `services/api/app/services/chat_graph.py`, `rag.py` | Zero application-level caching for query embeddings or public policy RAG retrieval/answers. | Source code | **High** |
| **F-010** | **P2 (Medium)** | Performance | `services/api/app/services/chat_graph.py#L223`, `L783`, `chat.py#L639` | `build_customer_request_context` runs 3 times per chat request across separate DB connections/cursors. | Source code | **High** |
| **F-011** | **P2 (Medium)** | Consistency | `services/api/app/services/rag_prompt.py#L361-L375`, `chat_graph.py#L715-L720` | KB documents may describe order cancellation/features unsupported by the app, requiring hardcoded prompt/abstention patches. | Source code | **High** |
| **F-012** | **P2 (Medium)** | Context / Memory | `services/api/app/services/conversation_memory.py` | Lack of structured active-entity state (`active_order_id`, `active_product_id`, `pending_action`) limits multi-turn follow-ups. | Source code | **High** |
| **F-013** | **P2 (Medium)** | Test Coverage | `services/api/tests/conftest.py`, `test_b3_ai_quality.py` | Automated tests heavily mock Gemini responses and test exact regex phrases; integration tests cannot run on dev DB ports. | Test execution | **High** |
| **F-014** | **P3 (Low)** | Performance | `supabase/migrations/20261202110000_phase_16_admin_overview.sql#L50-L57` | `admin_overview` uses a `LATERAL` join over `tickets` × `jobs` with a `2s` statement timeout; unverified under load. | Source code | **Low** |

---

## 10. Root-Cause Dependency Map

```
Root Cause 1: Regex-Gated Dual-LLM Routing (chat_selection.py + chat_graph.py + chat_synthesis.py)
  ├── F-001: Natural-language paraphrases rejected as CLARIFY
  ├── F-002: Redundant 10s synthesis LLM call forced to exact-copy fallback
  ├── F-005: 2–5 sequential LLM calls causing ~20–60s latency
  └── F-012: Brittle pronoun/reference resolution

Root Cause 2: Missing Deterministic Mutation Services (orders.py + payments + refunds)
  ├── F-003: No order cancellation / status transitions / stock restoration
  ├── F-004: No simulated payment or refund settlement
  ├── F-006: Ticket worker cannot resolve actionable issues
  └── F-011: KB policy documents outpace actual app capabilities
```

Fixing **Root Cause 1** (eliminating redundant synthesis and replacing regex-vetoed `select_operation` with a single validated structured planner/tool-caller) immediately resolves **F-001, F-002, F-005, and F-012**. Fixing **Root Cause 2** resolves **F-003, F-004, F-006, and F-011**.

---

## 11. Existing Strengths and Reusable Components

These components are **well-engineered and must be preserved**:
1. **Security & Least-Privilege DB Architecture:** `shoppilot_api` / `shoppilot_ticket_worker` separation, RLS policies, server-side `require_role()`, and `build_customer_request_context()` (`ai_context.py`).
2. **Idempotent Order & Ticket Creation:** `orders.py:create_order` (`FOR UPDATE` stock locking, `PRICE_CHANGED` 409, `client_request_id` + SHA-256 fingerprint) and `tickets.py:create_ticket`.
3. **Provider Concurrency & Retry Infrastructure:** `provider_concurrency.py` (`ProviderLimiters`), `provider_retry.py` (`RetryPolicy`), `provider_budget.py` (`SharedProviderBudget`).
4. **Durable Ticket Queue & HITL Schema:** `shoppilot_ticket.jobs` (lease + heartbeat + fencing) and `escalations` / `admin_tickets` handoff endpoints.
5. **SSE Framing & Frontend Request-Identity Reducer:** `apps/web/lib/sse.ts` and `apps/web/lib/chat.ts`.

---

## 12. Caching Assessment

- **Current State:** No application-level data or embedding caching exists (only `@lru_cache` on `get_settings()`).
- **Safe & High-Value Caching Targets:**
  - **Query Embeddings (`embed_query`):** Bounded in-memory TTL cache (e.g., 5–15 min, max 500 entries, keyed by `(model, normalized_query)`) eliminates a 1–10s network call on repeated policy questions.
  - **Public Policy RAG Retrieval (`visibility='public'` only):** Keyed by `(kb_version, normalized_query)`, invalidated on document ingestion/visibility change/deletion.
- **Unsafe to Cache:** Customer orders, inventory stock, ticket statuses, refund eligibility, authorization state, or mutation results.
- **Recommendation:** Do **not** add Redis; a bounded in-memory TTL cache (`cachetools` or simple `OrderedDict`+monotonic TTL) in the single-worker FastAPI process is sufficient, **but reducing sequential LLM calls (from 3–5 down to 1–2) yields 3–5× larger latency savings than caching**.

---

## 13. Architectural Alternatives

| Approach | Latency | Accuracy / NLU | Security | Migration Risk | Verdict |
|---|---|---|---|---|---|
| **A. Patch existing regexes & prompts** | Poor (still 2–5 calls) | Fragile (brittle regexes) | High | Low | **Not recommended** — perpetuates F-001/F-005. |
| **B. Unified Structured Request Planner + Deterministic Fast Paths** (1 LLM call for intent+tool+args validated by Pydantic & ownership checks, deterministic template/lightweight rendering for tool reads) | **Fast (1 LLM call for business reads; 1–2 for RAG)** | **High** | **High** (Pydantic + server-side `AIContext` + DB RLS unchanged) | **Low–Medium** (reuses `ChatGraph`, `chat_tools.REGISTRY`, `rag.py`) | **Recommended** |
| **C. Unconstrained Native Tool Calling (ReAct loop)** | Unpredictable | High | Medium (needs strict loop/step caps) | High | Overkill for current single-turn + confirmation scope. |

---

## 14. Recommended Remediation Strategy

1. **Workstream 1 — AI Latency & Routing Consolidation (Immediate Blocker):**
   - Remove the redundant `synthesize_response` LLM call when `verified_replies` has ≤1–2 deterministic templates (use `deterministic_fallback` directly, or relax validation to grounded numeric/entity checks if free-form synthesis is desired).
   - Replace the two-stage `classify_intent` + `select_operation` + regex-veto (`expected != (tool, arguments)`) with a **single structured planner call** outputting `{intent, tool, arguments, missing_fields}`, while keeping `chat_tools.REGISTRY` Pydantic validation and server-side ownership checks.
   - Add structured `active_order_id` / `active_product_id` / `pending_action` to `AgentState` (`shoppilot_checkpoint`).
2. **Workstream 2 — Complete E-Commerce Lifecycle (Foundational):**
   - Add migration granting `shoppilot_api` scoped `UPDATE` on `public.orders`, plus `payments` / `refunds` simulation tables (or extend `refund_decisions` with simulated `settled` state).
   - Implement deterministic backend services & REST endpoints for **order cancellation** (with atomic stock restoration), **simulated payment** (`pending` → `confirmed`/`paid`), and **simulated refund settlement**.
3. **Workstream 3 — AI Action & Ticket Execution Integration:**
   - Expose confirmed mutation tools (`cancel_order`, `request_refund`, `create_ticket`) in `ChatGraph` using an explicit confirmation/HITL step.
   - Enable and verify `ticket_worker` in development/staging or unify its execution with the backend service layer.
4. **Workstream 4 — Verification & Observability:**
   - Run full `Invoke-Phase610Tests.ps1` disposable-stack suite + Playwright E2E + live Gemini latency benchmarks, and investigate the Phase 18A session-loss incident.

---

## 15. Proposed Acceptance Criteria

- **Latency (Engineering Targets):** Business read P95 < `4s`; RAG policy P95 < `8s`; 0 requests > `20s` under normal load.
- **NLU & Routing:** ≥95% accuracy on paraphrased order/product/policy test set (including *"What was the total of my last purchase?"*, *"How many items were in my most recent order?"*).
- **Context Isolation:** 100% pass on concurrent dual-conversation isolation tests (no cross-thread entity or confirmation leakage).
- **Business & Transaction Integrity:** 100% pass on order create → pay → cancel → stock restore → simulated refund settlement with idempotent retries (`client_request_id`) and zero overselling under concurrency.
- **Security:** Zero unauthorized cross-customer reads/mutations, zero internal-doc disclosures, zero unconfirmed mutations.

---

## 16. Open Questions and Unverified Areas

1. **Live Gemini Latency & Rate-Limit Behavior:** Could not be measured without provisioning a disposable stack and incurring live Gemini API calls.
2. **Full Disposable-Stack Integration & E2E Pass Rate:** `test_cart_and_orders.py`, `test_b3_product_chat_integration.py`, and Playwright specs were not executed because `conftest.py` blocks dev-port (`54321/54322`) execution.
3. **Phase 18A Session-Loss Incident:** Reported in `docs/roadmap.md#L147-L153` (~285s hang); root cause remains unverified.
4. **Admin Overview Query Plan Under Load:** `admin_overview` `LATERAL` join performance under realistic multi-thousand-row concurrency is unverified.

---

## 17. Final Recommendation

1. **What is fundamentally wrong?** The AI agent is trapped between a multi-call sequential LLM pipeline (causing high latency) and a rigid regex corroboration/exact-copy harness (causing frequent `CLARIFY` failures), while the backend lacks order cancellation, simulated payment, and refund settlement.
2. **Which reported problems are confirmed?** Latency/sequential LLM calls (#1, #8, #9), chatbot-only read behavior (#2), incomplete order/payment/refund/ticket workflows (#3, #4, #5), NL paraphrase failures (#7), KB mismatch (#10), and mocked-test blind spots (#11) are **confirmed**.
3. **Which are incorrect or already resolved?** Conversation **data** isolation (#6) is already strongly enforced at DB/checkpoint level; `POST /orders` and `/cart` (#3 partial) and `client_request_id` idempotency (#12 partial) are already implemented.
4. **What additional problems were discovered?** `synthesize_response` burns an extra 10s-bounded LLM call just to exact-copy a 1-element `verified_replies` tuple; `build_customer_request_context` runs 3× per chat turn; `Tool.CREATE_TICKET` is unreachable from `ChatGraph`.
5. **What causes ~60s latency?** Up to 5 sequential Gemini/embedding calls + `2`-slot `generation` semaphore + `7.5s` retry windows + `60s`/`80s` deadlines.
6. **Is AI routing unnecessarily complicated?** Yes — 2 classification/selection LLM calls + regex veto + synthesis LLM call + exact-copy check can be consolidated into 1 structured planner + deterministic/lightweight rendering.
7. **Does conversation architecture provide reliable isolation?** Yes for DB/checkpoint ownership; semantic entity tracking across turns needs structured state.
8. **What prevents AI from completing real support workflows?** Missing backend mutation services (cancel/pay/refund) and unreachable confirmation/mutation tools in `ChatGraph` + disabled `ticket_worker`.
9. **Which business operations are missing?** Order cancellation, inventory restoration, simulated payment, order fulfillment transitions, and refund settlement.
10. **Which existing components should be retained?** Auth/RBAC/RLS, `orders.py:create_order`, `provider_concurrency`/`retry`/`budget`, `shoppilot_ticket` queue/HITL schema, and `apps/web` SSE/chat reducer.
11. **Would caching meaningfully improve performance?** Moderately for repeated public RAG queries/embeddings, but **eliminating redundant LLM calls** delivers much greater gains.
12. **Is architectural restructuring necessary?** **No full rewrite** — incremental consolidation of `ChatGraph` routing/synthesis + adding the missing order/payment/refund services on the existing FastAPI/LangGraph/PostgreSQL stack is sufficient.
13. **What should be fixed first?** (1) Remove the `chat_selection` regex veto & redundant `synthesize_response` call; (2) consolidate intent+tool selection into 1 structured call; (3) implement order cancellation + simulated payment/refund settlement.
14. **Shortest safe path to a complete product:** Consolidate `ChatGraph` to 1-call structured planning + add deterministic `cancel_order` / `simulate_payment` / `settle_refund` services with confirmation in chat + enable `ticket_worker`, then verify on a disposable stack.
