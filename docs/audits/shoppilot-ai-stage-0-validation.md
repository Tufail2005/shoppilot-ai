# ShopPilot AI — Stage 0: Targeted Audit Validation, Runtime Baseline and Architectural Prerequisites

**Report Date:** 2026-12-09  
**Baseline Commit:** `10477ef` (`main`) + uncommitted Phase 18B & Shopping Cart / Order Creation working-tree changes  
**Scope:** Stage 0 engineering investigation only. No application source code, database migrations, persistent configurations, or roadmap files were modified.

---

## 1. Executive Summary

### What Was Independently Validated
1. **Core AI Routing & Synthesis Defects (F-001, F-002):** Confirmed by both source-code inspection and runtime reproduction. In `chat_graph.py`, `_business_or_template()` discards valid LLM `select_operation()` proposals whenever `chat_selection` regexes fail to match (`9/12` natural order paraphrases returned `CLARIFY_VETO` even with an ideal LLM response). In `chat_synthesis.py`, `synthesize_business_response()` executes a 10s-bounded LLM call whose output is rejected unless it exact-copies `verified_replies` (which has `1` element for `OrderDetail`, `TicketDetail`, `ReturnPolicy`, and `RefundBasis`), falling back to `deterministic_fallback()`.
2. **Missing E-Commerce Lifecycle & Financial Settlement (F-003, F-004):** Confirmed by source code and migrations. `POST /orders` and `/cart` are implemented with atomic `FOR UPDATE` stock locking, `PRICE_CHANGED` 409 checks, and `client_request_id` + SHA-256 fingerprint idempotency. However, no order cancellation, payment simulation, inventory restoration, or refund settlement exists, and `shoppilot_api` lacks `UPDATE` privileges on `public.orders`.
3. **Disposable Test Stack & Baseline Tests:** Verified that `Invoke-Phase610Tests.ps1` provisions an isolated disposable Supabase stack on ports `55321`/`55322`, applies all **32** migrations, and tears down cleanly with zero leftover Docker containers or volumes.
   - Frontend: `14` test files, `108` Vitest tests passed; `tsc --noEmit` passed.
   - Backend offline unit/reliability: `395` passed (`5.94s`).
   - Disposable-stack targeted run: `164` passed, `72` failed due to a multi-file `TestClient(app)` lifespan teardown closing the shared `auth`/`db_pool` mid-process (`503 Service Unavailable` / `PoolClosed` on later test modules).
   - `admin_overview` benchmark (F-014): Executed at **2.4 ms** even with `1,200` tickets and `96,000` terminal jobs (well under the `2,000 ms` timeout).

### What Remains Uncertain
- **Live Gemini API Latency & Concurrency Queuing (F-005):** Not executed to avoid unbudgeted external provider calls; multi-tens-of-seconds latency (~60s) is **supported by source code** (up to 5 sequential calls, `gemini_generation_max_concurrency=2`, `60s`/`80s` deadlines) but **not reproduced live**.
- **Phase 18A Session-Loss Incident (F-008):** The historical ~285s hang reported in `docs/roadmap.md#L147-L153` was not reproduced; `proxy.ts` now returns `503` on transient auth errors without clearing session cookies, and `AccountBoundary` redirects on `session?.user.id !== accountId`.
- **Deployed Knowledge Base Content (F-011):** Versioned eval corpus (`corpus-v1.json`) contains 10 synthetic documents and **none** advertise order cancellation. Live/dev KB PDFs are uploaded dynamically at runtime via `POST /admin/documents` and were not inspected.

### Readiness for Target Architecture Specification
**Ready** for Target Architecture Specification for AI routing/synthesis consolidation, conversation state, commerce lifecycle (payment/cancellation/refund settlement), and ticket-worker shared-service integration—subject to business-rule sign-off on pending-order expiry and refund approval thresholds.

---

## 2. Repository Baseline

| Item | Previous Audit | Current Stage 0 Verification |
|---|---|---|
| **Branch** | `main` | `main` (`main...origin/main`) |
| **Commit** | `10477ef` | `10477ef` (`feat(web): complete Phase 18A interactive frontend redesign`) |
| **Working-Tree Status** | Dirty (Phase 18B + Cart/Orders) | Dirty — same uncommitted Phase 18B + Shopping Cart & Order Creation changes, plus `docs/audits/` |
| **Migrations Count** | Reported as `33` | **32** `.sql` files in `supabase/migrations/` (correction from previous audit) |
| **File References** | `chat_graph.py`, `chat_selection.py`, `chat_synthesis.py`, etc. | Verified accurate against current working tree |
| **Resolved Since Audit** | None | None — no findings were resolved since the previous audit |

---

## 3. Findings Validation Matrix

| Finding ID | Original Assessment | Current Evidence | Runtime Reproduction | Corrected Severity | Confidence | Remaining Uncertainty |
|---|---|---|---|---|---|---|
| **F-001** | P0 (Critical) | Confirmed by source code (`chat_graph.py#L565-L593`, `chat_selection.py`) | **Confirmed by runtime reproduction** (`9/12` natural order paraphrases returned `CLARIFY_VETO`) | **P0 (Critical)** | High | Live Gemini `select_operation` accuracy on paraphrases unmeasured |
| **F-002** | P1 (High) | Confirmed by source code (`chat_synthesis.py#L248-L249`, `L383-L419`) | **Confirmed by runtime reproduction** (1 provider call rejected via `ValueError`, fell back to `deterministic_fallback`) | **P1 (High)** | High | None |
| **F-003** | P0 (Critical) | Confirmed by source code (`orders.py`, `20261208100000_shopping_cart_and_order_creation.sql#L100-L103`) | Confirmed `POST /orders` passes tests; cancellation/update endpoints absent | **P0 (Critical)** | High | None |
| **F-004** | P0 (Critical) | Confirmed by source code (`20261130111000_phase_12_return_refund_facts.sql`, `escalations.py#L162`) | Confirmed `settlement` is constrained to `'not_settled'` | **P0 (Critical)** | High | Business rule for simulated payment & refund settlement threshold |
| **F-005** | P1 (High) | Confirmed by source code (`config.py#L85-L99`, `chat.py#L275`, `chat_graph.py`) | **Supported but not reproduced** (mocked in-process `agent/scenario` median `0.175s`, P95 `0.612s`; live Gemini not run) | **P1 (High)** | High (calls) / Medium (wall-clock) | Live Gemini P50/P95 wall-clock latency & semaphore queuing |
| **F-006** | P1 (High) | Confirmed by source code (`ticket_worker.py#L235`, `docker-compose.yml#L17`, `ticket_graph.py#L146-L197`) | Intentional default-off deployment config; functional mutation gap confirmed in `ticket_graph.py` | **P1 (High)** | High | Worker end-to-end throughput with live Gemini key |
| **F-007** | P1 (High) | Confirmed by source code (`chat-client.tsx#L367-L371`, `chat_tools.py#L250`) | Confirmed `Tool.CREATE_TICKET` has `entry="confirmation"` and is unreachable from `ChatGraph` | **P1 (High)** | High | None |
| **F-008** | P1 (High) | Supported by documentation (`docs/roadmap.md#L147-L153`); inspected `proxy.ts`, `account-boundary.tsx` | **Not reproduced** (~285s hang) | **P1 (High)** | Low–Medium | Root cause of historical 285s hang remains unestablished |
| **F-009** | P2 (Medium) | Confirmed by source code (`rag.py`, `embeddings.py`, `config.py`) | Not benchmarked live | **P2 (Medium)** | High | Cache hit-rate under real traffic |
| **F-010** | P2 (Medium) | Confirmed by source code (`chat.py` `prepare_chat`, `chat_graph.py#L783`, `chat_graph.py#L223`) | Confirmed 3 calls to `build_customer_request_context` per turn | **P2 (Medium)** | High | Exact DB roundtrip ms contribution per call |
| **F-011** | P2 (Medium) | **Partially confirmed**: `rag_prompt.py#L361-L375` is a general boundary; `chat_graph.py#L715-L720` is a defensive patch; `corpus-v1.json` has **no** cancellation docs | Not reproduced against live uploaded PDFs | **P2 (Medium)** | Medium | Contents of runtime admin-uploaded PDFs in dev/prod |
| **F-012** | P2 (Medium) | Confirmed by source code (`chat_graph.py#L54-L58`, `conversation_memory.py#L20-L29`) | Confirmed by trace (`"How much did it cost?"` -> `Ref=False`, `Corrob=none`) | **P2 (Medium)** | High | None |
| **F-013** | P2 (Medium) | Confirmed by source code (`conftest.py#L118-L132`, `phase15-final/summary.md`) | Confirmed (`395` unit tests pass offline; dev-port DB tests guarded) | **P2 (Medium)** | High | None |
| **F-014** | P3 (Low) | **Partially disproven under 96k-row benchmark**: `20261202110000_phase_16_admin_overview.sql` | **Reproduced via `test_admin_overview.py`**: `2.4 ms` at `1,200` tickets / `96,000` terminal jobs | **P3 (Low) / Informational** | High | Concurrent multi-user load interaction |

---

## 4. Runtime Verification Environment

### Disposable Stack Configuration
- **Entrypoint:** `services/api/tests/Invoke-Phase610Tests.ps1`
- **Isolation Guards (`services/api/tests/conftest.py`):**
  - Blocks `TEST_SUPABASE_DB_PORT=54322` and `TEST_SUPABASE_HTTP_PORT=54321` (development ports).
  - Requires `TEST_STACK_ID` matching `shoppilot_phase610_[0-9a-f]{12}`, matching `pg_database` `shobj_description` comment, restricted `shoppilot_api` DB role, and empty RAG corpus check before/after corpus-dependent tests.
- **Provisioned Ports:** Loopback `127.0.0.1:55321` (HTTP/Auth/Storage) and `127.0.0.1:55322` (PostgreSQL), `PortOffset = 1000`.
- **Teardown Verification:** Verified `supabase stop --no-backup` removed all disposable containers and volumes (`shoppilot_phase610_48da8dccfbc2`).

### Test & Benchmark Commands Executed
1. **Frontend Unit & Typecheck (`apps/web`):**
   - `npm test` (`vitest run`): **14 test files, 108 tests passed** (`3.97s`).
   - `npx tsc --noEmit`: **Passed (exit 0)**.
2. **Backend Offline Unit & Reliability (`services/api`):**
   - `uv run pytest tests\test_config_units.py tests\test_rag_prompt_units.py tests\test_response_synthesis.py tests\test_b3_ai_quality.py tests\test_ai_reliability_recovery.py -q`: **395 passed in 5.94s**.
3. **Disposable-Stack Targeted Integration:**
   - `powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "& .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -TestPath @('tests/test_cart_and_orders.py','tests/test_b3_product_chat_integration.py','tests/test_phase_9_memory.py','tests/test_phase_10_graph.py','tests/test_phase_12_queue.py','tests/test_admin_overview.py','tests/test_phase_13_escalation_review.py','tests/test_phase_13_human_decisions.py')"`
   - **Result:** `164 passed, 72 failed` (`114.08s`). `test_cart_and_orders.py` and `test_admin_overview.py` benchmark passed (`2.4 ms` at `96k` jobs); `test_phase_9_memory.py`, `test_phase_12_queue.py`, and `test_phase_13_*` failed with `503` (`JWT verification refused: shutdown in progress` / `PoolClosed`) due to an earlier module's `TestClient(app)` lifespan teardown closing the shared app state within the same pytest process.
4. **Temporary Diagnostic Scripts (Outside Source Tree, in `scratch/`):**
   - `stage0_repro.py`: Reproduced F-001 (`9/12` paraphrases vetoed) and F-002 (synthesis exact-copy rejection).
   - `stage0_bench.py`: Traced Category 1–6 routing/fast-path/corroboration behavior across `34` representative inputs.

### Blockers
- **Live Gemini Benchmarks:** Not run (no authorized live-provider cost budget; `GEMINI_API_KEY` intentionally cleared in `-Offline` mode).
- **Full Playwright E2E Suite:** Not run in this Stage 0 pass.

---

## 5. Performance Baseline

### Environment Separation
1. **Mocked-Provider / Offline Application Baseline (`phase15-final/summary.md` + Stage 0 trace):**
   - `agent/scenario` (`n=68`): median `0.175s`, P95 `0.612s`.
   - `rag/in_process_request` (`n=52`): median `0.026s`, P95 `0.116s`.
   - `agent/tool_execution` (`n=28`): median `0.0024s`, P95 `0.0046s`.
   - `rag/retrieval` (`n=50`): median `0.0033s`, P95 `0.0066s`.
   - *Note:* Reflects in-process Python + PostgreSQL compute only, not Gemini network latency.
2. **Local Database (`admin_overview` Benchmark):**
   - `0` tickets / `0` jobs: `1.277 ms`.
   - `1,000` tickets / `3,000` jobs: `2.663 ms`.
   - `1,200` tickets / `96,000` terminal jobs: `2.400 ms`.
3. **Live-Provider Execution:** **Not measured** (blocked on live quota/budget authorization).

### Category 1–6 Workload & Provider-Call Analysis (`n=34` traced inputs)

| Category | Input Example | Fast-Path Hit? | Corroboration Hit? | Expected Provider Calls (Code-Verified) | Actual Outcome (Mocked/Traced) |
|---|---|---|---|---|---|
| **Cat 1: Conversational** | `"Hello."`, `"Thank you."` | `social` | N/A | **0** | `ReplyTemplate.GREETING` / `THANKS` |
| **Cat 1: Conversational** | `"What can you help me with?"` | `none` | N/A | **1** (`classify_intent`) | `chitchat` / `clarify` |
| **Cat 2: Product** | `"What is the price of Classic Black T-Shirt?"` | `prod_name` | N/A | **1** (`synthesize_response` only) | `search_products` → synthesized/fallback |
| **Cat 2: Product** | `"Is Classic Black T-Shirt in stock?"` | `none` | N/A | **2** (`classify_intent` + `synthesize_response`) | `search_products` → synthesized/fallback |
| **Cat 3: Order** | `"Show me my orders."`, `"What is my latest order?"` | `none` | `list_orders` / `detail:latest` | **2** (`classify_intent` + `synthesize_response`) | `list_orders` / `get_order` |
| **Cat 3: Order** | `"What was the total of my last purchase?"`, `"How many items were in my most recent order?"` | `none` | `none` | **2** (`classify_intent` + `select_operation`) | **`ReplyTemplate.CLARIFY` (F-001 Veto)** |
| **Cat 4: Context** | `"How much did it cost?"`, `"When did I place it?"` | `none` | `none` (`Ref=False`) | **2** (`classify_intent` + `select_operation`) | **`ReplyTemplate.CLARIFY` (F-001 Veto)** |
| **Cat 4: Context** | `"Has it shipped?"` | `none` | `detail:reference` | **2** (`classify_intent` + `synthesize_response`) | `get_order(selector=reference)` if prior order |
| **Cat 4: Context** | `"How much does it cost?"` (Product) | `prod_gen` | N/A | **0–1** | `search_products(limit=1)` if `selected_product_id` set, else `PRODUCT_TARGET` |
| **Cat 5: Knowledge** | `"What is the return policy?"` | `none` | N/A | **3** (`classify_intent` + `embed_query` + `rag.generate`) | Grounded RAG answer |
| **Cat 5: Knowledge** | `"What about after ten days?"` | `none` | `none` (`Ref=False`!) | **3–5** (`classify` + optional `summarize` + `reformulate` + `embed` + `generate`) | Note: `is_referential()` returned `False` for `"What about after ten days?"` |
| **Cat 6: Support** | `"I want to create a support ticket."` | `none` | `Action=ticket` | **0** (client `ticketIntent` intercepts) or **1** (API `classify` -> `ReplyTemplate.TICKET`) | Manual ticket form (UI) / `ReplyTemplate.TICKET` (API) |
| **Cat 6: Support** | `"I want to cancel my latest order."` | `none` | `Action=order` | **1** (`classify_intent` -> `Action=order`) | `ReplyTemplate.ORDER` (unsupported) |

### Stage-Level Instrumentation Gaps
- **Available via logs/evals:** `chat_stream` total, `classify_intent`, `select_operation`, `response_synthesis`, `rag.retrieval`, `agent/tool_execution`.
- **Unavailable without code changes:** `TTF-SSE` (time to first SSE event), `TTFT` (time to first user-visible token), per-stage semaphore wait time (`provider_admission_wait`), and per-request DB query counts.

### Performance Conclusions
- **Zero-call paths:** Exact greetings/thanks (`social_reply`) and `generic_product_question` without `selected_product_id`.
- **One-call paths:** Explicit `SKU` or `"what is the price of <name>"` (fast-path skips `classify_intent`, still pays `synthesize_response`).
- **Two-to-five-call paths:** Unmatched product/order queries (2–3 calls) and referential RAG follow-ups (up to 5 calls: `classify` + `summarize` + `reformulate` + `embed_query` + `generate`).
- **Redundant work:** `synthesize_business_response` adds a 10s-bounded LLM call for `OrderDetail`/`TicketDetail`/`ReturnPolicy`/`RefundBasis` where `verified_replies` has only **1** entry; `build_customer_request_context` runs **3×** per chat turn (`prepare_chat`, `ChatGraph.run`, `load_verified_memory`).
- **~60s latency cause (source-code hypothesis):** Compounding sequential calls + `gemini_generation_max_concurrency = 2` + `RetryPolicy(max_attempts=2, retry_window_seconds=7.5)` + `60s`/`80s` outer deadlines.

---

## 6. Routing Safeguard Analysis (Task D)

In `chat_graph.py#L565-L593`, `_business_or_template()` computes `expected = _corroborated_business(execution, indirect=True)` and rejects any `select_operation()` proposal where `expected != (tool, arguments)` with `ReplyTemplate.CLARIFY`.

### Safeguard Matrix

| Existing Guarantee | Current Enforcement | Independently Enforced Elsewhere? | Impact of Removing Regex Gate | Replacement Requirement |
|---|---|---|---|---|
| **Correct operation selection** | `chat_selection` regex + `select_operation` | Partially (`StrictToolModel` schema) | Allows paraphrased queries to succeed | Unified structured planner with strict tool/arg schema |
| **No hallucinated order/ticket IDs** | `chat_selection` + `chat_tools.corroborates()` | **Yes:** `chat_tools.corroborates()` checks UUID presence in `question`, plus `ownership.require_order` | **None** if `corroborates()` is retained | Keep `corroborates()` UUID check + server-side ownership |
| **No hallucinated product IDs/filters** | `chat_selection` + `chat_tools.corroborates()` | **Yes:** `chat_intent.parse_decision()` + `chat_tools.corroborates()` + `products` DB query | **None** | Keep `corroborates()` + typed `ProductSearch` validation |
| **Ambiguity / mixed-request rejection** | `conflicting_request()` + `select_operation` | **Yes:** `conflicting_request()` runs independently in `classify_intent` | Low if `conflicting_request()` & planner `missing_fields` remain | Retain `conflicting_request()` + explicit `clarify` / `missing_fields` |
| **Unauthorized operations / Cross-customer access** | `AIContext` + `ownership.py` + PostgreSQL RLS | **Yes:** `_require(execution, AICapability)` + `ownership.commerce_owner` + RLS | **None** (regex is not an auth boundary) | Preserve `AIContext`, `ownership.py`, and RLS unchanged |
| **Prompt injection resistance** | Untrusted-data framing + `StrictToolModel` + `corroborates()` | **Yes:** Pydantic `extra="forbid"`, `REGISTRY` allowlist, read-only adapters | **None** | Keep untrusted-data framing + `StrictToolModel` + `REGISTRY` |
| **Unconfirmed mutations** | `ChatGraph` only calls `execute_read`; `CREATE_TICKET` has `entry="confirmation"` | **Yes:** `chat_tools.REGISTRY` entry mode + `unsupported_action()` | **None** | Explicit server-bound confirmation state before any mutation |

### Replacement Requirements for Unified Planner
A future unified planner must remain an **untrusted proposal** validated deterministically for: allowed intents/operations (`REGISTRY`), typed Pydantic parameters, explicit vs. contextual entity selectors (`active_order_id`/`active_product_id`), missing required fields, ambiguity, tool compatibility, ownership, authorization (`AICapability`), confirmation state, and current DB resource state.

---

## 7. Response Synthesis Analysis (Task E)

### `verified_replies` Inventory (`chat_synthesis.py#L383-L419`)

| Response Category | `verified_replies` Count | Provider Call Required? | Existing Fallback | Security Guarantee | Candidate Optimization |
|---|---|---|---|---|---|
| `NoData` (empty/error) | N/A (returns early at L435) | **No** (0 calls) | `deterministic_fallback` | No raw DB leakage | Already optimal |
| `OrderDetail` | **1** (`(fallback,)`) | **No** (currently wastes 1 call) | `deterministic_fallback` | Exact numeric/date/status facts | **Return `fallback` directly (0 calls)** |
| `TicketDetail` | **1** (`(fallback,)`) | **No** (currently wastes 1 call) | `deterministic_fallback` | Excerpt-bounded messages | **Return `fallback` directly (0 calls)** |
| `TicketCreated` | **1** (`(fallback,)`) | **No** (currently wastes 1 call) | `deterministic_fallback` | Accurate status/disposition | **Return `fallback` directly (0 calls)** |
| `ReturnPolicy` | **1** (`(fallback,)`) | **No** (currently wastes 1 call) | `deterministic_fallback` | Abstains on unverified facts | **Return `fallback` directly (0 calls)** |
| `RefundBasis` | **1** (`(fallback,)`) | **No** (currently wastes 1 call) | `deterministic_fallback` | Marks refundable amount undetermined | **Return `fallback` directly (0 calls)** |
| `Records[Product]` (multi) | **1** (`(fallback,)`) | **No** (currently wastes 1 call) | `deterministic_fallback` | Grounded prices/stock | **Return `fallback` directly (0 calls)** |
| `Records[Product]` (1 row) | **1–2** (`(alternate, fallback)`) | **No** (minor phrasing variant) | `deterministic_fallback` | Grounded price/stock | Deterministic template selection |
| `Records[Order]` / `Records[Ticket]` | **1–2** | **No** | `deterministic_fallback` | Grounded count/list | Deterministic template selection |
| Knowledge RAG (`rag.py`) | N/A (uses `rag_output.py` citation quote validation) | **Yes** (1 generation call) | `INSUFFICIENT_EVIDENCE_MESSAGE` | Citation anchor + `rag_policy` checks | Keep grounded RAG generation |

### Deterministic Rendering vs. Grounded Synthesis
- Returning `deterministic_fallback()` directly when `len(verified_replies) == 1` has **zero** impact on response content, grounding, audit logs, SSE framing, or message persistence, while eliminating up to `10s` of latency and 1 `generation` semaphore slot per business read.
- Genuine LLM synthesis adds value only for **multi-tool / multi-fact explanations** (e.g., combining policy eligibility + order state + refund settlement status). Any future synthesis contract must validate not just numbers and IDs, but **business status, action outcome (executed vs. pending approval vs. failed), eligibility, policy conditions, citations, and explicit limitations**.

---

## 8. Conversation-State Assessment (Task F)

- **Existing `AgentState` (`chat_graph.py#L54-L58`):** Contains only `schema_version`, `user_message_id`, `attempt_id`, `stage`.
- **Existing Memory (`conversation_memory.py`):** Stores `recent` turns, `older` turns, `topics` summary, and `previous_business_reference` `(kind, ids)` in DB. `is_referential()` uses narrow regexes that miss follow-ups like `"How much did it cost?"` and `"What about after ten days?"`.
- **Isolation & Concurrency:**
  - **Isolation:** Cryptographically/DB-enforced per `(customer_id, conversation_id)` via `checkpoints.owned_thread` and `build_customer_request_context`.
  - **Concurrency:** `ChatAdmissionRegistry` + `admit_attempt` + `ChatLease` serialize/bound active sends per conversation, preventing overlapping graph corruption.
- **Structured State Prerequisites:**
  - **LangGraph Checkpoints (`shoppilot_checkpoint`):** `active_topic`, `active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities`, `conversation_summary` (all treated as **hints**, revalidated against DB ownership/state before use).
  - **Durable Operation Persistence (PostgreSQL):** `pending_operation`, `pending_confirmation` (bound to `customer_id`, `conversation_id`, `operation_type`, `target_resource_id`, `parameters_hash`, `expires_at`, `consumed_at` for replay prevention and stale-state detection).

---

## 9. Commerce Architecture Assessment (Task G)

- **Order Creation (`services/orders.py:create_order`, `20261208100000_shopping_cart_and_order_creation.sql`):**
  - Both `/cart` checkout and Buy Now invoke `POST /orders` → `orders.create_order()`.
  - Enforces: `role == 'customer'`, `client_request_id` + SHA-256 `creation_fingerprint` idempotency (409 on mismatch), `lock_products_for_update` (`ORDER BY id ASC FOR UPDATE`), `PRICE_CHANGED` (409), `OUT_OF_STOCK` / `INSUFFICIENT_STOCK` (409), atomic `orders` (`status='pending'`) + `order_items` + `products.stock` deduction + cart clearing + `audit_logs` write.
- **Pending-Order Inventory Risk:**
  - Orders are created as `status='pending'` with **immediate** `products.stock` deduction.
  - **Verified Gaps:** Pending orders never expire, abandoned orders never release stock, no cleanup worker exists, and customers can repeatedly create pending orders to exhaust stock (bounded only by general rate limits).
  - **Simpler Alternative:** Atomic simulated checkout (paying immediately or within a short TTL with a controlled expiry sweep) is simpler than a separate inventory reservation table.
- **Database Authority & Permissions:**
  - `shoppilot_api` currently has `INSERT` on `orders`/`order_items`, `UPDATE (stock, updated_at)` on `products`, and `SELECT/INSERT/UPDATE/DELETE` on `cart_items`—**no `UPDATE` on `public.orders`**.
  - **Recommended Pattern:** **Dedicated backend transaction services + restricted transactional PostgreSQL functions (`SECURITY DEFINER` or column-scoped grants)** to preserve least privilege (`shoppilot_api` cannot arbitrarily rewrite `orders.total` or `customer_id`).

---

## 10. Business-State and Transaction Requirements (Task H)

### Current Implemented State Machines
- **Orders (`public.order_status`):** Enum has `pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`. Only `pending` is written by `POST /orders`; no transition endpoints or functions exist.
- **Tickets (`public.ticket_status`):** `open`, `in_progress`, `waiting_customer`, `escalated`, `resolved`, `closed`. Managed via `tickets.py`, `admin_tickets.py`, and `shoppilot_ticket.*`.
- **Escalations (`public.escalation_status`):** `pending`, `approved`, `rejected`, `acknowledged`, `superseded`, `resolved`.
- **Refund Decisions (`shoppilot_ticket.refund_decisions`):** `disposition` (`pending_review`, `internally_approved`, `rejected`), `settlement` constrained to **`'not_settled'`** only. `return_policies.auto_approval_limit` is configurable per synthetic policy row (`> 0` or `NULL`).

### Proposed Transaction-Boundary Prerequisites (Not Yet Implemented)
1. **Simulated Payment (`pending` → `confirmed`/`paid`):** Read/lock `orders` (`FOR UPDATE`), verify `customer_id` + `status == 'pending'`, check `client_request_id` idempotency in `payments` ledger, insert `payments` row (`succeeded`/`failed`), update `orders.status`, write `audit_logs`.
2. **Order Cancellation (`pending`/`confirmed` → `cancelled`):** Lock `orders` (`FOR UPDATE`) + `products` (`ORDER BY id ASC FOR UPDATE`), reject if `shipped`/`delivered`/`cancelled`/`refunded`, restore `products.stock` **exactly once**, initiate refund if paid, update `orders.status`, write `audit_logs`.
3. **Refund Settlement:** Lock `orders` + `refund_decisions` (`FOR UPDATE`), verify cumulative settled refunds ≤ eligible paid amount, record settlement ledger entry, transition `settlement` from `'not_settled'` → `'settled'`, write `audit_logs`.

---

## 11. Ticket-Worker and Approval Assessment (Task I)

- **Worker Status:** `ticket_worker.py` is intentionally disabled by default (`TICKET_WORKER_ENABLED != "1"`, Docker Compose profile `ticket-worker`, requires `TICKET_WORKER_DATABASE_URL` and `TICKET_GEMINI_API_KEY`).
- **Functional Pipeline:** `Customer creates ticket` → `ticket_jobs` row queued → `shoppilot_ticket.claim()` (lease + heartbeat + fencing token) → `TicketGraph` (`load` → `classify` → `investigate`) → `shoppilot_ticket.complete()`.
- **Actual Capabilities & Gaps:**
  - `TicketGraph.investigate()` is **read-only / calculation-only**: reads linked order (`read_linked_order`), reads return facts (`read_return_facts`), runs a single regex `is (.+) in stock` (`search_product`), or retrieves 1 public RAG chunk (`retrieve_public`).
  - Ticket resolution currently produces **informational/recommendation outcomes or `'not_settled'` reservations**, **not** verified business mutations or settled refunds.
- **Human Approval (`escalations.py`):** `POST /admin/escalations/{id}/approve` revalidates admin role and evidence fingerprint, transitions escalation/refund decision disposition, and **never** executes payment/refund settlement (`financial_execution_available` is gated on `financial_mode_enabled` and `settlement` remains `'not_settled'`).
- **Integration Prerequisite:** Keep `ChatGraph` (interactive) and `TicketGraph` (async queue) as **separate graphs** while having both invoke the **same shared deterministic business services** for cancellation, payment, and refund settlement.

---

## 12. Reliability and Knowledge-Base Findings (Tasks J & K)

- **Auth & Session Loss (Task J):** `apps/web/proxy.ts` returns `503` on transient Supabase Auth fetch errors (`isAuthRetryableFetchError`, 429, 5xx) without clearing cookies, and `AccountBoundary` (`account-boundary.tsx`) reloads/redirects on `session?.user.id !== accountId`. The historical ~285s hang (`docs/roadmap.md#L147-L153`) has no confirmed root cause in current code.
- **SSE & Interrupted Execution (Task J):** `chat.py:stream_chat` persists `assistant_message` **before** emitting `assistant_message`/`done` SSE events and uses `ChatLease.settle_graph(task)` on client disconnect, preserving committed history on reload.
- **Feedback (Task J):** `set_feedback` (`chat.py#L876-L925`) enforces message ownership, `role == 'assistant'`, and atomic `upsert_feedback`.
- **Admin Analytics (Task J):** Phase 17 historical analytics is deferred. Enabled `shoppilot_ticket.admin_overview()` ran in **2.4 ms** at `96,000` terminal jobs, posing no observed contention risk.
- **Knowledge Base Capability Consistency (Task K):** Versioned eval corpus (`corpus-v1.json`) contains 10 synthetic documents (none advertising cancellation). A future **application-capability contract** must separate: (1) Business Policy (KB docs), (2) Application Capability (tool/API registry), (3) Customer Eligibility (DB facts), and (4) Verified Action Outcome (committed DB receipt).

---

## 13. Architectural Alternatives (Task L)

| Dimension | Alt A: Retain & Patch Regexes | Alt B: Unified Structured Request Planner | Alt C: Constrained Native Tool Calling | Alt D: Hybrid (Fast-Path + Structured Planner + Deterministic Services + Selective Synthesis) |
|---|---|---|---|---|
| **Provider Calls** | 2–5 | 1–2 | 1–3+ | **0–1 (fast-path/reads), 1–2 (RAG/complex)** |
| **Latency Impact** | Poor | Good | Moderate | **Best** |
| **NL Flexibility** | Low (brittle) | High | High | **High** |
| **Security & Grounding** | High | High (if validated) | Medium–High (needs strict caps) | **High** (`StrictToolModel` + `AIContext` + deterministic templates) |
| **Multi-Part / Confirmation** | Poor | Good | Good | **Best** (explicit confirmation state + durable ops) |
| **Code Reuse & Migration** | High / Low | High / Medium | Medium / High | **High / Low–Medium** (reuses `ChatGraph`, `REGISTRY`, `rag.py`) |

**Preliminary Recommendation:** **Alternative D (Hybrid Architecture)** — keep deterministic fast-paths for greetings/explicit SKU/price reads, replace `classify_intent` + `select_operation` + `chat_selection` regex veto with **one structured planner call** validated by `StrictToolModel` + `corroborates()` + `AIContext`, return deterministic templates directly when `len(verified_replies) == 1`, and use shared deterministic transaction services with bound confirmation state for mutations.

---

## 14. Architectural Invariants (Task M)

1. LLM interprets intent/arguments as untrusted proposals; `AIContext` + `ownership.py` + RLS authorize all access.
2. LLM never determines authoritative payment, cancellation, or refund outcomes.
3. All customer resource access validates ownership server-side.
4. Business actions use allowlisted `chat_tools.REGISTRY` operations with strict Pydantic validation.
5. All business-state transitions (orders, payments, refunds, tickets) are enforced deterministically in services/DB.
6. Customer confirmations are bound to `(customer_id, conversation_id, operation, target_resource_id, params_hash)` with expiry and single-use consumption.
7. Resource state is revalidated (`FOR UPDATE`) immediately before any mutation.
8. Mutations use durable `client_request_id` + SHA-256 fingerprint idempotency.
9. Retried operations cannot duplicate committed effects or stock deductions/restorations.
10. Refund settlement cannot exceed eligible paid amounts.
11. Approval (`escalations`) is distinct from execution (`settlement`).
12. AI responses never claim unverified action outcomes; tickets are never resolved solely on LLM claims.
13. Retrieved KB documents are untrusted data and cannot authorize unsupported actions.
14. Conversation state remains isolated per `(customer_id, conversation_id)`.
15. Least-privilege DB roles (`shoppilot_api`, `shoppilot_ticket_worker`) and audit logging remain intact.
16. Frontend, chat, and ticket worker share the same authoritative business services.

---

## 15. Recommended Architecture Direction

Proceed with **Alternative D (Hybrid Architecture)** in two coordinated tracks:
1. **Track 1 (AI Pipeline Consolidation):** Eliminate redundant `synthesize_business_response` calls on deterministic single-reply outputs; replace `classify_intent` + `select_operation` + regex corroboration veto with a single structured planner + `AgentState` entity tracking (`active_order_id`, `active_product_id`, `pending_confirmation`); cache query embeddings and public RAG retrieval safely.
2. **Track 2 (Commerce & Support Mutation Services):** Implement deterministic `orders`/`payments`/`refunds` services (simulated payment, cancellation with atomic stock restoration, refund settlement, pending-order expiry) behind scoped DB functions/grants, and expose them to both REST endpoints, confirmed AI chat tools, and `ticket_worker`.

---

## 16. Acceptance Gates (Targets for Future Implementation)

*Note: These are proposed engineering targets, not yet satisfied.*

- **AI Performance:** Business reads ≤ `1` LLM call (0 for fast-path); P95 < `4s` (business read), < `8s` (RAG); `0` requests > `20s` under normal load.
- **NLU & Routing:** ≥ `95%` accuracy on paraphrased order/product/policy suite (including all 9 previously vetoed D.1 paraphrases); `0%` uncorroborated ID hallucinations.
- **Business Correctness:** `100%` pass on `create → pay → cancel → restore stock → refund settle` with idempotent retries (`client_request_id`) and zero overselling under concurrency.
- **Autonomous Support:** `100%` pass on ticket claim → investigate → verified mutation/escalation → approval → settlement attribution.
- **Security:** `0` unauthorized reads/mutations, `0` cross-conversation leaks, `0` confirmation replays, `0` internal-doc disclosures, `0` false action claims.

---

## 17. Outstanding Blockers and Uncertainties

1. **Live Gemini Latency Baseline:** Requires an authorized live-provider run (`Invoke-Phase610Tests.ps1 -Mode AgentEvalLive` / `RagEvalLive` with `PHASE15_EVAL_GEMINI_KEY`).
2. **Multi-File Disposable Test Teardown:** Isolate why `TestClient(app)` lifespan teardown in `test_admin_overview.py` / `test_phase_10_graph.py` closes shared pools for subsequent modules in the same pytest process.
3. **Phase 18A Session-Loss Root Cause:** Requires targeted Playwright stress/network-fault reproduction if it recurs.
4. **Business-Rule Decisions:** Pending-order expiry TTL, simulated payment failure modes, and refund auto-approval limits require product sign-off.

---

## 18. Readiness Assessment

| Workstream | Classification |
|---|---|
| **AI Routing & Synthesis Consolidation (F-001, F-002, F-005, F-012)** | **Ready for architectural specification** |
| **Simulated Payment & Order Cancellation (F-003, F-004)** | **Ready for architectural specification** (pending TTL/rule sign-off) |
| **Pending-Order Expiry / Cleanup** | **Blocked by business-rule decisions** (TTL duration & UX) |
| **Ticket Worker & HITL Settlement Integration (F-006, F-007)** | **Dependent on another workstream** (shared commerce/refund services) |
| **Live Gemini Latency & Phase 18A Session-Loss Root Cause (F-005, F-008)** | **Requires further targeted investigation** |

---

## 19. Recommended Next Step

**Target Architecture Specification** — proceed to designing the unified hybrid AI planner, structured conversation/confirmation state, and shared deterministic commerce/refund mutation services, while scheduling a small, budgeted live-Gemini latency baseline run in parallel.
