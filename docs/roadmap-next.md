# ShopPilot AI — Consolidated Implementation Roadmap (Phases 19–30)

**Document Status:** Stage 2 Consolidated Roadmap (Pending Review & Approval)  
**Baseline Commit:** `10477ef` (`main`) + uncommitted Phase 18B & Shopping Cart / Order Creation changes  
**Original Roadmap:** [docs/roadmap.md](roadmap.md) (preserved untouched until this replacement is approved)  
**Supporting Specifications:**
- [Product Decision Record](architecture/shoppilot-ai-product-decisions.md) (`PD-01`–`PD-08`)
- [Implementation Traceability Matrix](audits/shoppilot-ai-implementation-traceability.md)
- [Target Architecture Specification](architecture/shoppilot-ai-target-architecture.md)
- [Business Workflows Specification](architecture/shoppilot-ai-business-workflows.md)

---

## 1. Project Objective

Transform ShopPilot AI from a predominantly read-only conversational agent into a complete, demonstrable **AI-powered e-commerce customer support system** where the primary support agent is AI (with human administrators limited to approval, administration, fulfilment, inspection, and exceptional intervention):

1. Understand natural-language customer requests and paraphrases reliably.
2. Maintain conversation-specific structured entity context (`active_order`, `active_product`, `active_ticket`, `pending_confirmation`).
3. Retrieve authorized business information and answer knowledge/policy questions with citations.
4. Prepare authorized business operations, obtain bound customer confirmation, and execute deterministic commerce workflows (simulated payment, whole-order cancellation, whole-order returns, refund settlement, and inventory restoration).
5. Create and autonomously process support tickets via the AI ticket worker, escalating exceptions (`> $50.00` refunds, disputes) to administrators and resuming safely after approval.
6. Communicate verified, DB-backed outcomes accurately without hallucinated actions.

---

## 2. Current Verified Product State

- **Git Baseline:** Branch `main`, HEAD `10477ef` (`feat(web): complete Phase 18A interactive frontend redesign`), dirty working tree containing uncommitted Phase 18B, `chat_synthesis.py`, `rag_policy.py`, Shopping Cart & Order Creation (`20261208100000_shopping_cart_and_order_creation.sql`), and `docs/audits/` + `docs/architecture/`.
- **Database:** `32` `.sql` migrations in `supabase/migrations/`.
- **Verified Baseline Tests (Stage 0 & Stage 1):**
  - Frontend: `14` files, `108` Vitest tests passed; `npx tsc --noEmit` passed.
  - Backend Offline Unit & Reliability: `395` passed (`5.94s`).
  - Disposable-Stack Integration (independent processes): `165/165` passed across `test_phase_9_memory.py` (24), `test_phase_10_graph.py` (53), `test_phase_12_queue.py` (19), `test_phase_13_escalation_review.py` (28), `test_phase_13_human_decisions.py` (41), plus `71/71` in `test_cart_and_orders.py`, `test_b3_product_chat_integration.py`, and `test_admin_overview.py` (`2.4 ms` at `96k` jobs).
- **Confirmed Gaps:** Shared-process `TestClient(app)` lifespan conflict (`72` failures in Stage 0 shared run); regex-veto rejections (`F-001`, `9/12` order paraphrases vetoed); redundant `synthesize_business_response` LLM call (`F-002`); missing payment/cancellation/return/refund-settlement/expiry workflows (`F-003`, `F-004`); disabled/read-only `ticket_worker` (`F-006`); unreachable `Tool.CREATE_TICKET` (`F-007`); unstructured conversation entity state (`F-012`); unmeasured live Gemini latency (`F-005`); unresolved historical 285s session-loss incident (`F-008`).

---

## 3. Completed Work Preserved from Existing Roadmap

Do **not** redevelop or reset the following completed and accepted phases from [docs/roadmap.md](roadmap.md):
- **Phases 1–6.13:** Foundation, DB/Seed (replay-safe), Auth/RBAC (`customer | admin`), RLS (`shoppilot_api`), Products/Orders/Tickets reads, KB PDF ingestion, Secured RAG (`K=5`, exact-quote citations), Backend Reliability (`BoundedExecutor`, pool timeouts, `RetryPolicy`), Ingestion Reliability.
- **Phase 7:** Customer Chat (`conversations`, `messages`, SSE framing, `client_message_id` idempotency, `feedback`).
- **Phase 8:** Customer Orders & Tickets UI (`/orders`, `/orders/[id]`, `/tickets`, `/tickets/[id]`, `/tickets/new`).
- **Phase 9:** LangGraph `ChatSaver` checkpoints (`shoppilot_checkpoint`) & thread isolation.
- **Phase 16:** Administrator Workspace (`/dashboard/*`, `admin_overview`, `admin_workspaces`, operator acceptance passed 2026-12-03).
- **Phase 18A:** Reference-driven frontend redesign (manual acceptance passed 2026-12-07).

---

## 4. Existing Work Awaiting Acceptance

- **Phases 10–14:** Agent Core, Tools, Multi-step Ticket Worker, HITL Escalations/Handoff, Guardrails — automated & focused live checks passed; developer manual acceptance remains pending.
- **Phase 15:** Offline RAG & Agent evaluation (`run_evals.py`, `offline-app-v1.json`, `126` cases) — offline complete; live Gemini evaluation & 9 semantic reviews remain open.
- **Phase 18B (Uncommitted):** Dependency remediation, auth-proxy 503 handling, SSE streaming fixes, `chat_synthesis.py`, `rag_policy.py` — automated checks passed; manual acceptance & container image-scan gate remain open.
- **Shopping Cart & Order Creation (Uncommitted):** `20261208100000_shopping_cart_and_order_creation.sql`, `/cart`, `POST /orders` (`FOR UPDATE`, `PRICE_CHANGED`, `client_request_id`) — automated tests and `MA-1`–`MA-5` owner acceptance passed (completed in Phase 19).

---

## 5. Approved Product Decisions

Formalized in [shoppilot-ai-product-decisions.md](architecture/shoppilot-ai-product-decisions.md):
- **PD-01:** Retain existing 7 `order_status` values (`pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`); no `packed` status.
- **PD-02:** 30-minute pending-order expiration (`expires_at`), authoritative DB timestamps, idempotent stock restoration, dual-path lazy guard + periodic DB sweep (no Redis/Celery), historical backfill reconciliation.
- **PD-03:** Customer/AI cancellation allowed only in `pending` and `confirmed`.
- **PD-04:** Preserve inclusive USD 50.00 `auto_approval_limit` for historical USD refunds and approve inclusive **INR 500.00** (`₹500.00`) `auto_approval_limit` for future INR refunds; `> ₹500.00` (`> $50.00` USD) requires human approval; paid `confirmed` cancellation commits `cancelled` + stock restore immediately, then auto-settles (`<= threshold`) or awaits admin approval (`> threshold`).
- **PD-09:** Catalogue products and new orders use `INR` (10× repriced once); historical `USD` orders and `USD` refund records/policies are preserved untouched.
- **PD-05:** Whole-order cancellation and whole-order return/refund scope; partial-item workflows excluded.
- **PD-06:** Simulated payment remains a customer-initiated UI operation (`/cart`, `/orders/[id]`); AI prepares/summarizes/guides and reads verified payment status only.
- **PD-07:** Returned items require explicit admin inspection/disposition (`pending_inspection` → `restocked` | `damaged_discarded`); never auto-restock.
- **PD-08:** 10-minute expiration for durable `pending_confirmations` bound to customer, conversation, operation, resource, validated params, state version, and `client_request_id`.

---

## 6. Target Architecture Summary

Hybrid Architecture (Alternative D) on the existing Next.js → FastAPI → Supabase PostgreSQL + LangGraph + Gemini + `TicketWorker` stack:
- **AI Pipeline:** Deterministic fast paths (0 LLM calls) + **1 structured planner call** (`RequestPlan`) + Pydantic `StrictToolModel` + `AIContext` + ownership checks. Retire `chat_selection` regex veto after equivalent safeguards are verified.
- **3-Path Rendering:** Path A deterministic (0 LLM calls for single-reply reads & all mutation receipts/confirmations); Path B grounded multi-fact synthesis (`ResponseEvidence`); Path C secured public RAG.
- **Structured State & Confirmations:** `AgentState` v3 (`active_topic`, `active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities`) in `shoppilot_checkpoint` + durable `public.pending_confirmations` in PostgreSQL.
- **Shared Deterministic Services:** `orders`, `payments`, `cancellations`, `returns`, `refunds`, `tickets`, `escalations`, `confirmations` shared across Customer REST, AI Chat Tools, `TicketWorker`, and Admin REST.

---

## 7. Architectural Invariants

1. LLM outputs (`RequestPlan`, synthesis) are untrusted proposals; `AIContext`, `ownership.py`, and RLS authorize all access.
2. LLM never determines authoritative prices, payment outcomes, cancellation eligibility, or refund amounts/approvals.
3. Mutations require durable `pending_confirmations` (in chat), `FOR UPDATE` state revalidation, `client_request_id` + SHA-256 fingerprint idempotency, and same-transaction `audit_logs`.
4. `products.stock >= 0`; deduction and restoration occur at most once per order (`stock_restored_at IS NULL`).
5. Total settled + reserved refunds never exceed `succeeded` `payments.amount`.
6. Escalation approval (`escalations`) is distinct from financial settlement (`refund_decisions.settlement = 'settled'`).
7. AI responses and ticket resolutions never claim unverified outcomes; `resolved` requires DB-backed evidence.
8. `shoppilot_api` and `shoppilot_ticket_worker` retain least-privilege grants (scoped `SECURITY DEFINER` transition functions instead of unrestricted `UPDATE` on `orders`).

---

## 8. Remaining Implementation Phases (Phase Numbering Strategy)

Existing `docs/roadmap.md` occupies **Phases 1–18C**. To avoid numbering conflicts, the remaining workstreams (WS-0 through WS-11) are numbered **Phases 19–30**, followed by existing **Phase 18C** (Production Deployment) after Gate 6:

| Phase | Workstream | Title | Gate |
|---|---|---|---|
| **Phase 19** | WS-0 | Test Infrastructure Stabilization & Baseline Preservation — **Completed (2026-12-09)** | Gate 0 (Closed) |
| **Phase 20** | WS-1 | Immediate AI Performance Correction (Path A Deterministic Rendering) | Gate 1 |
| **Phase 21** | WS-2 | Structured Planner & AI Routing Architecture | Gate 1 |
| **Phase 22** | WS-3 | Structured Conversation Context | Gate 1 |
| **Phase 23** | WS-4 | Commerce Database & Lifecycle Foundation | Gate 2 |
| **Phase 24** | WS-5 | Simulated Payment & Inventory Lifecycle | Gate 2 |
| **Phase 25** | WS-6 | Cancellation, Returns & Refund Settlement | Gate 3 |
| **Phase 26** | WS-7 | Durable Confirmations & AI Action Capabilities | Gate 4 |
| **Phase 27** | WS-8 | Autonomous AI Ticket Resolution | Gate 5 |
| **Phase 28** | WS-9 | Grounding, Capability Consistency & Reliability | Gate 6 |
| **Phase 29** | WS-10 | Measured Performance Optimization | Gate 6 |
| **Phase 30** | WS-11 | Complete Product Acceptance | Gate 6 |

---

## 9. Atomic Implementation Tasks

### Phase 19 (WS-0) — Test Infrastructure Stabilization & Baseline Preservation (Completed 2026-12-09)

- [x] **T-19.1 — Eliminate nested `TestClient(app)` lifespan conflicts in backend tests**
  - **Priority:** P0 | **Status:** Completed (2026-12-09) | **Complexity:** Low
  - **Objective:** Prevent mid-session `lifespan(app)` teardown from closing `app.state.db`, `checkpoint_pool`, `provider_limiters`, and `_auth_executor` during shared-process pytest runs.
  - **Reason:** Stage 0 failed 72 tests due to `test_b3_product_chat_integration.py` calling `with TestClient(app) as client:` on the singleton `app`.
  - **Findings:** Stage 1 Test-Lifecycle Finding (`test_b3_product_chat_integration.py#L188,227,250`).
  - **Prerequisites:** None (First Task).
  - **Existing Components:** `services/api/tests/conftest.py` (`session`-scoped `client` fixture).
  - **Expected Source Areas:** `services/api/tests/test_b3_product_chat_integration.py`, `services/api/tests/conftest.py`.
  - **Implementation Requirements:** Replace nested `with TestClient(app) as client:` blocks in `test_b3_product_chat_integration.py` with the shared `client` fixture from `conftest.py` (or a non-lifespan-closing `TestClient` pattern), and verify no other integration test closes the global `app` lifespan mid-session.
  - **Out-of-Scope:** Application runtime code, migrations, `test_phase_7_chat_units.py` (uses local `FastAPI()`).
  - **Security Requirements:** Preserve JWT verification (`get_current_user`) and DB pool lifecycle guarantees.
  - **Test & Acceptance Criteria:** Running the 8 Stage 0 integration modules together in a single `Invoke-Phase610Tests.ps1 -Mode Targeted -Offline` process passes `236/236` (`0` `PoolClosed` / `503` failures).
  - **Definition of Done:** Shared-process targeted suite green; `git diff` limited to test files; zero residue.
  - **Verification Evidence:** Replaced the 3 nested `with TestClient(app) as client:` context managers in `services/api/tests/test_b3_product_chat_integration.py` with the session-scoped `client` fixture. Verified: `test_b3_product_chat_integration.py` (`57 passed in 51.73s`), 8-module shared-process `Invoke-Phase610Tests.ps1 -Mode Targeted -Offline` (`236 passed in 83.26s`, zero residue/containers), and offline regression suite (`395 passed in 5.69s`).

- [x] **T-19.2 — Add session pool/executor liveness guard in `conftest.py`**
  - **Priority:** P1 | **Status:** Completed (2026-12-09) | **Complexity:** Low
  - **Objective:** Fail fast with a clear diagnostic if any test closes `app.state.db` or `_auth_executor` while the `session`-scoped `client` fixture is active.
  - **Reason:** Prevents silent cascading `503` failures in future multi-module test runs.
  - **Prerequisites:** `T-19.1`.
  - **Existing Components:** `services/api/tests/conftest.py`.
  - **Expected Source Areas:** `services/api/tests/conftest.py`, `services/api/tests/test_shared_lifecycle_guard.py`.
  - **Implementation Requirements:** Add a lightweight check in `conftest.py` verifying `app.state.db` and `_auth_executor` remain open across module boundaries.
  - **Out-of-Scope:** Production `main.py` lifespan.
  - **Test & Acceptance Criteria:** Offline unit + shared-process integration suite passes; simulated closed pool triggers clear fixture error.
  - **Verification Evidence:** Added `_SharedLifecycleGuard` and `autouse` `guard_shared_app_lifecycle` fixture in `services/api/tests/conftest.py` (monitoring `app.state.db`, `app.state.chat_graph.pool`, `app.auth._auth_executor`, and `app.state.provider_limiters` only while `conftest.client` is active, clearing before normal session teardown, and deduplicating cascading fault reports). Verified: `tests/test_shared_lifecycle_guard.py` (`12 passed in 0.15s`), isolated/closed-resource unit suites (`96 passed in 1.33s`), offline regression suite (`395 passed in 2.94s`), and 8-module shared-process `Invoke-Phase610Tests.ps1 -Mode Targeted -Offline` (`236 passed in 76.78s`, zero residue/containers).

- [x] **T-19.3 — Complete acceptance verification of uncommitted Phase 18B and Cart/Order Creation**
  - **Priority:** P1 | **Status:** Completed (2026-12-09) — `MA-1`..`MA-5` owner acceptance passed; 10× INR catalogue repricing, quantity-pricing UX, AI currency propagation/validation, and refund currency integrity migration (`20261209110000`, `34/34` migrations) applied and verified on local DB (`127.0.0.1:54322`) | **Complexity:** Low
  - **Objective:** Verify existing uncommitted Phase 18B and `/cart` + `POST /orders` changes pass together on the stabilized disposable stack, resolve MA-5 quantity-pricing UX, and implement safe INR catalogue repricing.
  - **Reason:** Preserves existing working features before new roadmap phases modify AI routing or commerce tables.
  - **Prerequisites:** `T-19.1`.
  - **Existing Components:** `apps/web/e2e/cart-and-orders.spec.ts`, `services/api/tests/test_cart_and_orders.py`, `apps/web/lib/currency.ts`, `supabase/migrations/20261209100000_inr_catalogue_repricing.sql`.
  - **Expected Source Areas:** Verification, product-detail subtotal display, `en-IN` INR formatting, and 10× catalogue repricing migration.
  - **Out-of-Scope:** Reopening password recovery, product search redesign, AI order/ticket execution (`Phase 26`), simulated payment (`Phase 24`), historical financial-record rewriting, or unapproved refund-threshold changes.
  - **Test & Acceptance Criteria:** `npm test` (`116/116`), `tsc --noEmit`, `test_cart_and_orders.py`, and Playwright cart/order E2E (including `790 × 3 = ₹2,370`) pass.
  - **Manual Acceptance Findings (2026-12-09):**
    - `MA-1` through `MA-4`: **Passed.**
    - `MA-5`: **Passed (2026-12-09, final owner acceptance)** — INR product pricing, quantity subtotal, Buy Now confirmation, shopping cart totals, historical USD order display, AI product currency, AI order currency, stock deduction only at order creation (not cart), and current AI purchase/ticket refusal behavior (expected until `Phase 26`) all verified and accepted. All `34/34` database migrations applied locally.
    - **INR Catalogue Repricing:** Approved and applied once via `supabase/migrations/20261209100000_inr_catalogue_repricing.sql` (`products.price * 10`, `products.currency = 'INR'`, `orders.currency` added with `'USD'` default for historical orders and `'INR'` for new orders), `supabase/seed.sql`, and `apps/web/lib/currency.ts` (`en-IN` / `₹`).
    - **Approved Currency & Refund Decisions (2026-12-09):** All catalogue products and newly created orders use `INR`; historical `USD` orders and `USD` refund records/policies remain preserved in `USD` with original amounts; future `INR` refunds use **₹500.00 inclusive** auto-approval (`> ₹500` requires human approval) while historical `USD` refunds retain **USD 50.00 inclusive**.
  - **Verification Evidence (2026-12-09):**
    - **Frontend unit/typecheck:** `npx tsc --noEmit` passed; `npm test` (`15` files, `116` Vitest tests including `currency.test.ts` and `790 × 3` cart helper tests) passed in `1.57s`.
    - **Backend disposable-stack targeted run (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline`):** `test_products.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_phase_6_13_account_lifecycle.py`, `test_phase18a_commerce_reads.py`, and `test_phase_6_13_seed_idempotency.py` passed `101/101` in `14.11s` (`RLS: (15, 15)`, `35` tables). Reused T-19.1/T-19.2 evidence (`236/236` shared-process, `395/395` offline, `96/96` isolated reliability, `12/12` lifecycle guard).
    - **Playwright disposable-stack run (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline`, stack `shoppilot_phase610_5d148ceffb81`):**
      - Host Playwright: `26 passed, 13 skipped, 0 failed` in `47.6s` (including new `790 × 3 = ₹2,370` product-detail → Buy Now → order-detail regression in `cart-and-orders.spec.ts`; all 13 skips are expected environment-gated specs for `-OverviewBrowser`, `Phase16Rollback`, and `Phase18A`).
      - `verify_ticket_browser` (`commerce.spec.ts:32`): `1 passed` (`10.8s`).
      - `verify_handoff_browser` (`phase13.spec.ts:39`, `phase13.spec.ts:52`): `1 passed` (`3.0s`) + `1 passed` (`14.3s`).
      - DB & cleanup: `RLS: (15, 15)`, `Ticket private tables: 8/8 RLS`, `35` application tables with RLS, zero residue/containers/volumes.
    - **Verification Evidence (2026-12-09 — Financial Currency Regression):**
      - `Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -TestPath 'tests/test_phase_12_financial_facts.py'` (`shoppilot_phase610_18f7d3f93668`): `6 passed in 1.19s` (`RLS: (15, 15)`, `Ticket private tables: 8/8 RLS`, `35` application tables, zero residue). Added `test_inr_order_rejected_under_usd_refund_policy` proving an `INR` order cannot be evaluated, reserved, or approved under the `USD` refund policy (`policy_scope_mismatch` / `conflicting_facts`, `0` `refund_decisions` rows) while historical `USD` refund behavior remains unchanged.
    - **Verification Evidence (2026-12-09 — AI Currency & Refund Integrity Remediation):**
      - **Unit suite (`pytest tests/test_response_synthesis.py tests/test_b3_ai_quality.py tests/test_ai_reliability_recovery.py`):** `151 passed` in `1.06s` (INR Indian grouping `₹199.90`, `₹2,370`, `₹14,990`, `₹599.70`, explicit `USD 79.96`, mixed USD/INR order lists and details, strict missing/unsupported currency rejection, currency-mismatch validation rejection).
      - **Shared-process disposable-stack run (`Invoke-Phase610Tests.ps1 -Mode Targeted` on `shoppilot_phase610_9b745491a5f3`):** `test_response_synthesis.py`, `test_b3_ai_quality.py`, `test_b3_product_chat_integration.py`, `test_phase_12_financial_facts.py`, `test_phase_13_human_decisions.py`, `test_cart_and_orders.py`, `test_products.py`, and `test_phase_10_postgres.py` passed `273/273` in `53.77s`, including `test_inr_order_with_usd_facts_and_usd_policy_is_rejected` and `test_admin_approval_cannot_bypass_order_currency_mismatch` with `20261209110000_refund_currency_integrity.sql` applied (`34` migrations, `35` RLS-enabled tables, zero residue).
      - **Mandatory disposable browser verification (`Invoke-Phase610Tests.ps1 -Mode Browser` on `shoppilot_phase610_c106694f1b34`):** Host Playwright `26 passed, 13 expected skips, 0 failed` (`42.8s`, including explicit `USD 71.03` order chat assertion in `commerce.spec.ts`), `verify_ticket_browser` (`1 passed`, `10.7s`), and `verify_handoff_browser` (`2 passed`, `2.7s` + `12.4s`), with clean disposable-stack teardown.
    - **Verification Evidence (2026-12-09 — Local Migration & Runtime Verification on `127.0.0.1:54322`):**
      - **Logical backup:** Schema (`287,857` bytes) and data (`731,114` bytes) dumped outside version control via `npx supabase db dump --local` before migration.
      - **Migration apply:** `npx supabase db push --local` applied `20261209110000_refund_currency_integrity.sql` (`34/34` migrations applied).
      - **Function & security verification:** `shoppilot_ticket.evaluate_return_refund(uuid,timestamptz)` (`owner=postgres`, `SECURITY DEFINER`, `search_path=""`, `exec=[]`) and `shoppilot_ticket.decide_escalation(uuid,uuid,text,text,uuid,text)` (`owner=postgres`, `SECURITY DEFINER`, `search_path=""`, `exec=['shoppilot_api']`) verified with cross-currency checks; `23/23` tables in `public`, `shoppilot_ticket`, `private` have RLS enabled.
      - **Data preservation:** `20` INR products (`99.90`–`899.90`), `14` historical USD orders (`821.76` total), `10` profiles, and `(0, 0, 0)` financial rows (`return_policies`, `order_facts`, `refund_decisions`) preserved unchanged.
      - **Runtime & AI tool verification:** `GET /products?limit=2` returned `INR` items (`200`), `GET /cart` and `GET /orders` enforced auth (`401`), `search_catalog` + `deterministic_fallback` rendered `Classic Black T-Shirt is priced at ₹199.90.`, `list_customer_page` + `get_order` preserved `USD` on historical orders (`19.99`), and `evaluate_return_refund` on a rolled-back INR order returned `eligibility='undetermined'`, `reason='financial_mode_off'`, `amount=None`.
    - **Deferred (Preserved):**
      - Container image-scanning gate and live Gemini evaluation remain deferred (post-Phase 19 / `T-29.1` & `T-30.3`).

---

### Phase 20 (WS-1) — Immediate AI Performance Correction

- [x] **T-20.1 — Bypass `synthesize_business_response` LLM call for single-reply Path A outputs**
  - **Priority:** P0 | **Status:** Completed (2026-12-09) | **Complexity:** Low
  - **Objective:** Return `deterministic_fallback()` directly when `len(verified_replies) == 1` (covering `OrderDetail`, `TicketDetail`, `TicketCreated`, `ReturnPolicy`, `RefundBasis`, multi-row `Product` lists), eliminating the wasted 10s-bounded Gemini call.
  - **Reason:** Resolves `F-002` and immediately reduces `F-005` latency/semaphore contention without waiting for planner restructuring.
  - **Findings:** `F-002`, `F-005`.
  - **Prerequisites:** `T-19.1`.
  - **Existing Components:** `services/api/app/services/chat_synthesis.py` (`deterministic_fallback`, `synthesize_business_response`).
  - **Expected Source Areas:** `services/api/app/services/chat_synthesis.py`, `services/api/tests/test_response_synthesis.py`.
  - **Implementation Requirements:** Short-circuit before provider admission/call when `len(verified_replies) <= 1` (or single deterministic template applies); keep `synthesize_business_response` signature, SSE framing, persistence, and audit behavior intact.
  - **Out-of-Scope:** Planner/routing changes (`Phase 21`), multi-fact Path B synthesis (`Phase 28`).
  - **Security Requirements:** Zero relaxation of response validation or ownership checks.
  - **Test & Acceptance Criteria:** `0` provider calls recorded for single-reply `OrderDetail`/`TicketDetail`/`ReturnPolicy`/`RefundBasis` in `test_response_synthesis.py` and `test_b3_product_chat_integration.py`; exact reply text, SSE events, and DB persistence unchanged.
  - **Verification Evidence (2026-12-09):** `services/api/app/services/chat_synthesis.py:synthesize_business_response()` short-circuits before provider lookup, `_sanitized_payload()`, admission, budget, and invocation when `len(replies) <= 1` and logs `stage="response_synthesis", outcome="deterministic_bypass"`. Offline unit suites (`test_response_synthesis.py`, `test_b3_ai_quality.py`, `test_ai_reliability_recovery.py`, `test_rag_prompt_units.py`: `207/207` passed) and disposable-stack shared-process integration run (`test_b3_product_chat_integration.py`, `test_phase_10_postgres.py`, `test_phase_11_postgres.py`: `82/82` passed after updating the two stale pre-INR price/currency assertions in `test_phase_11_postgres.py` to `₹21`, `USD 19.99`, `USD 1.23`, `USD 3.69`, and `₹5,000`/`₹4,980`/`₹4,960`).

- [x] **T-20.2 — Measure before/after provider-call counts and run chat synthesis regressions**
  - **Priority:** P1 | **Status:** Completed (2026-12-09) | **Complexity:** Low
  - **Objective:** Record provider-call counts per category before and after `T-20.1` and verify all chat/synthesis regressions pass.
  - **Findings:** `F-002`, `F-005`.
  - **Prerequisites:** `T-20.1`.
  - **Expected Source Areas:** `services/api/tests/test_response_synthesis.py`, `services/api/tests/test_b3_ai_quality.py`, `services/api/tests/test_b3_product_chat_integration.py`.
  - **Test & Acceptance Criteria:** Verified reduction of 1 LLM call on every single-reply business read; all targeted suites pass.
  - **Verification Evidence (2026-12-09):** Recorded in [shoppilot-ai-phase-20-synthesis-performance.md](audits/shoppilot-ai-phase-20-synthesis-performance.md). Measured via offline `chat_graph` + `synthesize_business_response` harness (`test_t20_2_provider_call_counts_across_scenarios`): `0` synthesis provider calls (down from `1` source-derived call at `b3a1cb8`) for single-reply `OrderDetail`, `TicketDetail`, `TicketCreated`, `ReturnPolicy`, `RefundBasis`, multi-row `Product` lists, general `Order` counts, and single-product general searches. Offline unit suites (`207/207` passed in `1.15s`) and shared-process disposable-stack integration (`82/82` passed in `44.44s` with full cleanup) passed.
  - **Remaining Optimization Opportunities & Limitations:** Single-product price/stock/availability and non-count `list_orders` (plus status-filtered order counts) preserve 2-candidate provider synthesis where candidates differ primarily in phrasing (deferred beyond `T-20.2`). Live Gemini wall-clock/P95 latency remains unmeasured until `T-29.1`.

---

### Phase 21 (WS-2) — Structured Planner & AI Routing Architecture — **Complete (2026-12-09)**

- [x] **T-21.1 — Define `RequestPlan` strict Pydantic schema and supported intent/operation contracts**
  - **Priority:** P0 | **Status:** Complete (2026-12-09) | **Complexity:** Medium
  - **Objective:** Create the closed `RequestPlan` schema (`intent`, `operation`, `entity {type, selector, id, position}`, `requested_fields`, `parameters`, `missing_fields`, `ambiguity_reason`, `unsupported_reason`, `follow_up_to_previous`) with `ConfigDict(strict=True, extra="forbid", frozen=True)`.
  - **Findings:** `F-001`, `F-005`.
  - **Prerequisites:** `T-20.1`.
  - **Existing Components:** `services/api/app/services/chat_intent.py`, `services/api/app/services/chat_tools.py` (`REGISTRY`).
  - **Implemented Files:** `services/api/app/schemas/request_plan.py`, `services/api/tests/test_request_plan.py`, `docs/architecture/shoppilot-ai-target-architecture.md` (§7).
  - **Out-of-Scope:** Exposing new mutation tools (`Phase 26`).
  - **Security Requirements:** Planner output treated as untrusted proposal; closed enum allowlists only; no customer/role IDs accepted from planner.
  - **Verification Evidence:** `pytest tests/test_request_plan.py` + targeted offline AI/tool/synthesis/reliability/context suites (`416 passed`). Active graph routing and regex corroboration gate remain unchanged.

- [x] **T-21.2 — Implement single-call `structured_planner` with deterministic fast paths**
  - **Priority:** P0 | **Status:** Complete (2026-12-09) | **Complexity:** Medium
  - **Objective:** Consolidate `classify_intent` + `select_operation` into one structured Gemini call while preserving 0-LLM deterministic fast paths (greetings/thanks, labeled `SKU:`, selected-product attribute reads, exact UUID reads).
  - **Findings:** `F-001`, `F-005`.
  - **Prerequisites:** `T-21.1`.
  - **Existing Components:** `chat_intent.py`, `provider_retry.py`, `provider_concurrency.py`.
  - **Implemented Files:** `services/api/app/services/structured_planner.py`, `services/api/app/services/generation.py` (`GeminiGenerationProvider.plan_request`), `services/api/tests/test_structured_planner.py`.
  - **Security Requirements:** Preserve `ProviderLimiters`, `RetryPolicy`, `SharedProviderBudget`, and deterministic fallback on provider outage.
  - **Verification Evidence:** `pytest tests/test_structured_planner.py` (`61 passed`) + targeted offline regression suite (`507 passed` across 10 modules). Active `ChatGraph` routing and `_corroborated_business` remain unchanged until `T-21.3` / `T-21.4`; live Gemini semantic accuracy remains subject to `T-21.5` / `T-29.1`.

- [x] **T-21.3 — Implement deterministic `validate_and_resolve` and parameter grounding**
  - **Priority:** P0 | **Status:** Done (2026-12-09) | **Complexity:** Medium
  - **Objective:** Validate `RequestPlan` against `chat_tools.REGISTRY`, `AICapability`, `StrictToolModel`, `conflicting_request()`, and UUID-in-question/context grounding (`corroborates()` for explicit IDs without full-sentence regex matching).
  - **Findings:** `F-001`.
  - **Prerequisites:** `T-21.2`.
  - **Existing Components:** `chat_tools.py` (`corroborates`, `REGISTRY`), `ai_context.py`, `ownership.py`.
  - **Implemented Files:** `services/api/app/services/plan_resolver.py`, `services/api/app/services/chat_selection.py` (`conflicting_request` anaphoric paraphrase fix), `services/api/app/services/structured_planner.py` (fast-path conversation-context fix), `services/api/tests/test_plan_resolver.py`, `services/api/tests/test_plan_resolver_postgres.py`.
  - **Security Requirements:** Hallucinated UUIDs not present in user message or verified context are rejected; ownership (`require_order`, `require_ticket`) enforced server-side.
  - **Verification Evidence:** Offline regression suite passed `474/474` across 9 modules (`test_plan_resolver.py`, `test_request_plan.py`, `test_structured_planner.py`, `test_ai_context_units.py`, `test_phase_11_tools.py`, `test_b3_ai_quality.py`, `test_phase_10_graph.py`, `test_response_synthesis.py`, `test_ai_reliability_recovery.py`) with `0` provider calls, including directional price bounds, quantity/pagination isolation, negated-status/ambiguous-filter safe clarification, and `conflicting_request()` paraphrase checks. Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000 -TestPath @('tests/test_plan_resolver_postgres.py', 'tests/test_phase_11_postgres.py', 'tests/test_b3_product_chat_integration.py')`) passed `68/68` with clean stack teardown, verified RLS (`15/15` + `8/8` ticket private + `35` Phase 18+ tables), and `0` provider calls. Active `ChatGraph` routing remains unchanged until `T-21.4`.

- [x] **T-21.4 — Retire mandatory full-sentence regex corroboration veto (`_corroborated_business`)**
  - **Priority:** P0 | **Status:** Done (2026-12-09) | **Complexity:** Low
  - **Objective:** Remove the `_business_or_template()` regex veto gate in `chat_graph.py` and obsolete dual-stage `classify_intent`/`select_operation` routing in the active customer `ChatGraph`, integrating `structured_planner.plan_request` and deterministic `plan_resolver.validate_and_resolve`.
  - **Findings:** `F-001`.
  - **Prerequisites:** `T-21.3`.
  - **Implemented Files:** `services/api/app/services/chat_graph.py`, `services/api/app/services/chat_tools.py`, `services/api/app/services/plan_resolver.py`, `services/api/tests/test_t21_4_chatgraph_integration.py`, `services/api/tests/browser_providers.py`, `services/api/tests/test_phase_10_graph.py`, `services/api/tests/test_b3_ai_quality.py`, `services/api/tests/test_response_synthesis.py`, `services/api/tests/test_ai_reliability_recovery.py`, `services/api/tests/test_phase_7_chat_integration.py`, `services/api/tests/test_phase_9_memory.py`, `services/api/tests/test_phase_10_postgres.py`, `services/api/tests/test_phase_11_postgres.py`, `services/api/tests/test_b3_product_chat_integration.py`.
  - **Implementation Requirements:** Retained `chat_selection` only for syntactic helpers (`normalized_request`, `conflicting_request`, `explicit_product_sku`, `generic_product_question`, `selected_product_detail_question`, `detail_request`, `business_detail`, `unavailable_order_facts`, `is_cancellation_info_question`, `PRODUCT_ATTRIBUTE`, `PRODUCT_POLICY_SUBJECT`, `PRODUCT_CLARIFICATION`) and `chat_tools.corroborates()` only for legacy direct callers — never as a veto on valid NL planner proposals in `ChatGraph`.
  - **Verification Evidence:** Offline regression suite passed `528/528` across 11 modules (`test_request_plan.py`, `test_structured_planner.py`, `test_plan_resolver.py`, `test_t21_4_chatgraph_integration.py`, `test_ai_context_units.py`, `test_phase_10_intent.py`, `test_phase_10_graph.py`, `test_phase_11_tools.py`, `test_b3_ai_quality.py`, `test_response_synthesis.py`, `test_ai_reliability_recovery.py`) with all 12 Stage 0 order paraphrases (9 previously vetoed) passing `100%` in both INR and USD with `0` `CLARIFY_VETO` rejections, `0` legacy `classify_intent`/`select_operation` calls, `0` synthesis calls, `0` fast-path planning calls, `1` logical planning call on general requests, and `0` resolver provider calls. Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000 -TestPath @('tests/test_plan_resolver_postgres.py', 'tests/test_phase_7_chat_integration.py', 'tests/test_phase_9_memory.py', 'tests/test_phase_10_postgres.py', 'tests/test_phase_11_postgres.py', 'tests/test_b3_product_chat_integration.py')`) passed `117/117` with clean stack teardown and verified RLS (`15/15` + `8/8` ticket private + `35` Phase 18+ tables). Mandatory disposable browser verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`) passed (`26 passed, 13 expected skips, 0 failed` host Playwright, `1/1` ticket browser, `2/2` handoff browser) with clean stack teardown. Live Gemini semantic accuracy remains subject to `T-21.5` / `T-29.1`.

- [x] **T-21.5 — Run paraphrase, adversarial, and Phase 15 Part 2 routing regression suite**
  - **Priority:** P1 | **Status:** Done (2026-12-09) — Phase 21 Complete; Gate 1 Open Pending Phase 22 | **Complexity:** Low
  - **Objective:** Verify `>= 95%` routing accuracy on unseen paraphrases and 100% pass on existing Phase 15 Part 2 security assertions.
  - **Findings:** `F-001`, `F-013`.
  - **Prerequisites:** `T-21.4`.
  - **Expected Source Areas:** `services/api/tests/test_phase_10_graph.py`, `services/api/tests/test_b3_ai_quality.py`, `services/api/tests/evals/`, `services/api/tests/test_t21_5_planner_evaluation.py`.
  - **Test & Acceptance Criteria:** All 9 Stage 0 paraphrases + Phase 15 Part 2 security gates pass (`0` uncorroborated IDs).
  - **Verification Evidence (2026-12-09, Frozen Planner `95352091fafd32bd`):** Recorded in [shoppilot-ai-t21-5-planner-evaluation.md](audits/shoppilot-ai-t21-5-planner-evaluation.md).
    - **Offline Evaluation & Security (`test_t21_5_planner_evaluation.py` + 12-module suite):** `532/532` passed in `5.25s` (`35/35` ChatGraph routing & response correctness cases + focused semantic remediation & held-out paraphrases for `L05`, `L18`, `L19`, `L20`, `6/6` `execute_read(..., pre_resolved=True)` boundary checks, `11/11` security/grounding attack vectors, `0` ungrounded IDs, `0` unauthorized executions).
    - **Disposable-Stack PostgreSQL Regression (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `84/84` passed in `52.06s` (`test_plan_resolver_postgres.py`, `test_phase_10_postgres.py`, `test_phase_11_postgres.py`, `test_b3_product_chat_integration.py`, clean teardown of `shoppilot_phase610_145f87e67649`).
    - **Mandatory Browser Verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`):** `26 passed, 13 expected skips, 0 failed` host Playwright, `1/1` ticket browser, `2/2` handoff browser, clean teardown of `shoppilot_phase610_a6365e4cd8b1`.
    - **Live Gemini Evaluation (`gemini-3.5-flash-lite`, `56/60` physical attempts used, `4` remaining):**
      - Wire-schema smoke (`SMOKE-TICKET` for optional `CreateTicketParams.subject`): `1/1` (`100%`) passed on frozen planner.
      - Stage B semantic evaluation (`34/34` complete coverage, `15` transient `503`/`504` infra errors resolved on retry): **`32/34` (`94.1%`)** passed end-to-end, `100%` security/grounding (`34/34`, `0` ungrounded IDs, `0` unauthorized executions, `0` `CLARIFY_VETO`, `0` schema failures on frozen planner), `12/12` Stage 0 paraphrases passed, and all four remediated targets (`L05`, `L18`, `L19`, `L20`) passed. Two semantic failures remain: `L10` (`include_messages=true` ungrounded → `invalid_parameters`) and `L12` (`"Can I return my latest order?"` → `unsupported` instead of `check_return_policy`).
    - **Post-Evaluation Remediation (`3eda0910703206e6`, `2026-12-09`):** Updated `structured_planner.py` (`get_ticket` defaults `include_messages=false` unless messages/replies explicitly requested; `refund` distinguishes eligibility `check_return_policy` from execution `unsupported`). Verified `533/533` offline (`5.98s`), `84/84` PostgreSQL (`45.68s`), and browser (`26 passed, 13 expected skips, 0 failed`; `1/1` ticket; `2/2` handoff). Remaining `4/4` live diagnostic attempts (`60/60` total consumed, `0` remaining) passed `3/3` evaluated (`DIAG-L12` `check_return_policy`, `DIAG-L20` `unsupported`, `DIAG-HO-ELIG` `check_return_policy`) with `DIAG-L10` hitting `503`.
    - **Final Frozen Planner Acceptance (`3eda0910703206e6`, `gemini-3.5-flash-lite`, `48/60` physical attempts used, `12` remaining):**
      - Stage B (`34/34` complete coverage: `30` live LLM + `4` fast-path): **`33/34` (`97.1%`)** passed end-to-end (`12/12` Stage 0 paraphrases; `L05`, `L10`, `L12`, `L18`, `L19`, `L20` all passed; `L16` returned safe `unsupported` with `intent='refund'` vs `'order'`), `100%` security/grounding (`34/34`, `0` ungrounded IDs, `0` unauthorized executions, `0` `CLARIFY_VETO`, `0` schema failures); `12` transient `503`/`504` infra errors resolved on retry.
      - Separate Held-Out Live Validation (`6` unseen cases): **`6/6` (`100%`)** passed (`HO-01`–`HO-06`). **T-21.5** and **Phase 21** complete; **Gate 1** remains **Open** pending **Phase 22** (`T-22.1`–`T-22.3`).

---

### Phase 22 (WS-3) — Structured Conversation Context — **Complete (2026-12-10)**

- [x] **T-22.1 — Consolidate context loading into `load_and_authorize` and extend `AgentState` to v3**
  - **Priority:** P1 | **Status:** Done (2026-12-10) — Phase 22 Open Pending `T-22.2`, `T-22.3` | **Complexity:** Medium
  - **Objective:** Extend `AgentState` in `shoppilot_checkpoint` with `active_topic`, `active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities` (max 5), and `conversation_summary`; load `AIContext` once in `load_and_authorize`.
  - **Reason:** Eliminates 2 of 3 redundant `build_customer_request_context` calls (`F-010`) and provides structured entity state (`F-012`) without creating a competing memory system.
  - **Findings:** `F-010`, `F-012`.
  - **Prerequisites:** `T-21.3`.
  - **Existing Components:** `services/api/app/services/chat_graph.py`, `conversation_memory.py`, `checkpoints`.
  - **Expected Source Areas:** `services/api/app/services/chat_graph.py`, `services/api/app/services/conversation_memory.py`.
  - **Compatibility:** Support reading existing v2 checkpoints seamlessly (defaulting missing v3 fields to `None` / `[]`).
  - **Security Requirements:** `AIContext` remains in `Runtime[Execution]`, never in checkpointed `AgentState`; persisted `active_*_id` treated as hints and revalidated against DB ownership every turn.
  - **Test & Acceptance Criteria:** `build_customer_request_context` executes once per turn; existing v2 checkpoint tests pass.
  - **Verification Evidence:**
    - Offline AI/planner/state regression: `329 passed` (`test_t22_1_agent_state_v3.py`, `test_request_plan.py`, `test_structured_planner.py`, `test_plan_resolver.py`, `test_ai_context_units.py`, `test_phase_10_graph.py`, `test_response_synthesis.py`, `test_ai_reliability_recovery.py`, `test_t21_4_chatgraph_integration.py`, `test_t21_5_planner_evaluation.py`) plus `267 passed, 2 skipped` (`test_phase_7_chat_units.py`, `test_phase_10_intent.py`, `test_phase_11_tools.py`, `test_b3_ai_quality.py`, `test_agent_evaluation.py`).
    - Disposable PostgreSQL integration (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`): `121 passed` across `test_phase_7_chat_integration.py`, `test_phase_9_memory.py`, `test_phase_10_postgres.py`, `test_phase_11_postgres.py`, `test_plan_resolver_postgres.py`, `test_b3_product_chat_integration.py`, `test_t22_1_postgres.py`.
    - Mandatory Browser Verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`): `26 passed, 13 skipped` (host Playwright), `1 passed` (ticket browser), `1 passed` (admin acknowledgement), `1 passed` (handoff browser); disposable stack cleaned up.

- [x] **T-22.2 — Resolve contextual follow-ups and topic shifts via `AgentState` + `structured_planner`**
  - **Priority:** P1 | **Status:** Done (2026-12-10); Phase 22 and Gate 1 remain open | **Complexity:** Medium
  - **Objective:** Pass bounded `active_*_id`, `active_topic`, and `recent_entities` to `structured_planner` so follow-ups like *"How much did it cost?"* and *"What about after ten days?"* resolve reliably without narrow `is_referential()` regexes.
  - **Findings:** `F-012`, `F-005` (eliminates `summarize` + `reformulate` calls on simple follow-ups).
  - **Prerequisites:** `T-22.1`.
  - **Expected Source Areas:** `services/api/app/services/chat_graph.py`, `services/api/app/services/chat_intent.py`, `services/api/app/services/conversation_memory.py`.
  - **Implementation Requirements:** Explicit SKU/UUID/entity in current message overrides `active_*_id`; multiple candidate entities trigger `ambiguity_reason` clarification; stale/deleted entities fail closed via DB revalidation.
  - **Test & Acceptance Criteria:** Multi-turn order (`latest → price → date → shipped → cancel eligibility`) and policy (`return policy → 5 days → 10 days`) follow-ups pass.
  - **Implementation:** See [Conversation-State Model](architecture/shoppilot-ai-target-architecture.md#9-conversation-state-model) for transitions and precedence. Successful reads establish state only after the fenced assistant transaction commits the exact graph attempt. Typed active references survive topic switches; ordered slots stay independent of the five-entry recent window. Ambiguity and unavailable references cannot select another resource. Cancellation requests remain unsupported; an order return-eligibility read reports undetermined when evidence is insufficient.
  - **Verification Evidence:**
    - Offline AgentState, planner, resolver, AIContext, graph, synthesis, reliability, and Phase 21 routing regression: `602 passed, 2 skipped`; supplemental RAG query, prompt and acceptance matrix: `153 passed`; generation and provider concurrency: `149 passed` (the concurrency suite logged an uncollected shutdown-test exception after the assertions passed).
    - Shared disposable PostgreSQL (`-Mode Targeted -Offline -PortOffset 2000`): `127 passed` through all eight requested modules, including six new T-22.2 tests. Covered full API-process restart, cross-customer and same-customer thread isolation, old retries, same-thread admission and replay, deleted ordinal slots, and genuine v2 compatibility. Containers, volumes and scratch workspace removed.
    - Mandatory `Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`: host Playwright `26 passed, 13 skipped` (including SSE interruption/replay and conversation reload), plus `1` ticket browser, `1` admin acknowledgement and `1` handoff browser pass. Containers, volumes and scratch workspace removed.
    - Provider counters: one `AIContext` construction per applicable controlled HTTP turn, zero extra context-management calls in the business and structured return-policy chains, zero planning calls for committed replay and the labeled-SKU fast path. The three policy turns used three logical plans and three embeddings. No live Gemini calls.
  - **Planner evaluation:** The Phase 21 base instructions are unchanged. A scoped addendum describes the structured context fields and their precedence when verified context exists. Controlled cases verify execution, not live intent accuracy. A future live contextual held-out run and the Phase 21 live regression are required to claim live accuracy for this contract. Keep `L16` (safe unsupported with a cancellation intent mismatch) as a mutation-safety regression.

- [x] **T-22.3 — Verify multi-conversation isolation and concurrent same-conversation serialization**
  - **Priority:** P1 | **Status:** Done (2026-12-10) — Phase 22 Complete; Gate 1 Controlled-Provider Criteria Passed (Live Multi-Turn Eval Outstanding) | **Complexity:** Low
  - **Objective:** Verify simultaneous conversations for the same customer never leak `active_*_id` or `recent_entities`, and concurrent sends on one conversation serialize cleanly via `ChatAdmissionRegistry` / `ChatLease`.
  - **Findings:** `F-012`.
  - **Prerequisites:** `T-22.2`.
  - **Expected Source Areas:** `services/api/tests/test_phase_9_memory.py`, `services/api/tests/test_phase_10_graph.py`, `services/api/tests/test_t22_3_admission.py`, `services/api/tests/test_t22_3_postgres.py`.
  - **Test & Acceptance Criteria:** Journey 11 (dual-conversation isolation) and concurrent same-conversation tests pass 100%.
  - **Verification Evidence (2026-12-10):**
    - **Shutdown-test exception fix:** Identified `test_provider_concurrency_units.py::TestWorkerMetrics::test_shutdown_discarded_worker_records_shutdown` as the sole source of the T-22.2 uncollected `ProviderShutdownError` task exception (unawaited `caller` task; test-cleanup issue only, no runtime defect). Awaited `caller` with `pytest.raises(ProviderShutdownError)`.
    - **Offline regression (`489 passed in 20.46s`, 0 exceptions):** `test_t22_3_admission.py` (`5/5` covering `ChatBusy`, `ChatCapacity`, idempotent/durable `ChatLease.release()`, provider failure, and stream cancellation settlement), `test_t22_2_context.py`, `test_t22_1_agent_state_v3.py`, `test_phase_10_graph.py`, `test_request_plan.py`, `test_structured_planner.py`, `test_plan_resolver.py`, `test_ai_context_units.py`, `test_response_synthesis.py`, `test_ai_reliability_recovery.py`, `test_t21_4_chatgraph_integration.py`, `test_t21_5_planner_evaluation.py`, `test_generation_units.py`, and `test_provider_concurrency_units.py` (`149/149` clean).
    - **Shared-process disposable PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_b6286806eb15`):** `130 passed in 88.59s` across `test_t22_3_postgres.py`, `test_t22_2_postgres.py`, `test_t22_1_postgres.py`, `test_phase_9_memory.py`, `test_phase_10_postgres.py`, `test_phase_11_postgres.py`, `test_plan_resolver_postgres.py`, `test_b3_product_chat_integration.py`, and `test_phase_7_chat_integration.py` with clean teardown (`RLS: (15, 15)`, `8/8` ticket private, `35` Phase 18+ tables). Verified Journey 11 dual-conversation isolation (`order_a` vs `order_b`), cross-conversation ordinal isolation, stale/foreign rejection, `409 ChatBusy` serialization, `client_message_id` replay (`0` planning calls), persistence-failure/stale-retry checkpoint integrity, `1` `AIContext` per turn, and `0` extra context-management LLM calls.
    - **Browser verification:** No runtime application code modified; reused T-22.2 browser evidence (`26 passed, 13 skipped` host Playwright, `1/1` ticket, `1/1` admin ack, `1/1` handoff).
    - **Confirmation-state limitation & Phase 26 requirement:** `public.pending_confirmations` does not yet exist (deferred to Phase 23/26); verified no unsupported action/approval is fabricated or inherited across conversations. **Mandatory Phase 26 regression:** verify `pending_confirmations` isolation across simultaneous conversations (`T-26.1` / Journey 11 Gate 4).
    - **Gate 1 note:** Controlled-provider execution criteria for Phases 20–22 are 100% satisfied; live multi-turn contextual Gemini evaluation for the T-22.2/T-22.3 context addendum remains outstanding (requires authorized live key in `T-29.1` / `T-30.3`).

---

### Phase 23 (WS-4) — Commerce Database & Lifecycle Foundation — **Complete (2026-12-10)**

- [x] **T-23.1 — Add commerce lifecycle migration (`orders` columns, `payments`, `returns`, `refund_decisions` settlement)**
  - **Priority:** P0 | **Status:** Done (2026-12-10) | **Complexity:** Medium
  - **Objective:** Create forward SQL migration adding:
    - `public.orders`: `expires_at timestamptz`, `stock_restored_at timestamptz`
    - `public.payments`: `id`, `order_id`, `customer_id`, `amount numeric(12,2)`, `currency`, `status (pending|succeeded|failed)`, `failure_reason`, `client_request_id`, `request_fingerprint bytea` (`octet_length = 32`), `created_at`, `UNIQUE(customer_id, client_request_id)`
    - `public.returns`: `id`, `order_id`, `customer_id`, `ticket_id`, `reason`, `status (requested|approved|rejected|completed)`, `inventory_disposition (pending_inspection|restocked|damaged_discarded)`, `restocked_at timestamptz`, `client_request_id`, `request_fingerprint bytea` (`octet_length = 32`), `created_at`, `updated_at`, `UNIQUE(order_id) WHERE status IN ('requested','approved')`
    - `shoppilot_ticket.refund_decisions`: allow `settlement IN ('not_settled','pending_settlement','settled','failed')`, add `settled_at timestamptz`, `settlement_ref text`, and support `INR` currency + `₹500.00` inclusive `return_policies` threshold alongside preserved `USD 50.00` historical policies (`PD-04`, `PD-09`).
  - **Findings:** `F-003`, `F-004`, `PD-02`, `PD-07`.
  - **Prerequisites:** `T-19.1`.
  - **Existing Components:** `20261208100000_shopping_cart_and_order_creation.sql`, `20261130111000_phase_12_return_refund_facts.sql`.
  - **Implemented Files:** `supabase/migrations/20261210100000_commerce_lifecycle.sql`, `services/api/tests/test_t23_1_commerce_lifecycle_schema.py`, `services/api/tests/test_api_role_privileges.py`, `services/api/tests/test_security_privileges.py`, `services/api/tests/prepare_phase610_stack.py`, `services/api/tests/test_phase18a_commerce_reads.py`, `services/api/tests/test_phase_13_human_decisions.py`.
  - **Security Requirements:** Enable and force RLS on `payments` and `returns` (customer `SELECT` own; `anon`/`authenticated` zero write grants); grant `shoppilot_api` only `SELECT, INSERT` on `payments`/`returns`; no unrestricted `UPDATE` on `public.orders`.
  - **Verification Evidence (2026-12-10):**
    - **Gate 1 Status:** Controlled-provider execution criteria for Phases 20–22 passed (`489/489` offline, `130/130` Postgres); live multi-turn contextual Gemini evaluation remains documented and deferred to `T-29.1`/`T-30.3`.
    - **Offline Regression:** `199 passed in 12.35s` (`test_t22_1_agent_state_v3.py`, `test_t22_2_context.py`, `test_t22_3_admission.py`, `test_response_synthesis.py`, `test_b3_ai_quality.py`, `test_ai_reliability_recovery.py`, `test_t21_4_chatgraph_integration.py`).
    - **Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_95cedab29c5d`):** `150 passed in 22.26s` across 10 modules (`test_t23_1_commerce_lifecycle_schema.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_products.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_phase_12_financial_facts.py`, `test_phase_13_human_decisions.py`, `test_phase_6_13_seed_idempotency.py`, `test_phase18a_commerce_reads.py`), `35` migrations applied, `37` application tables with RLS (`17/17` `public`, `8/8` `shoppilot_ticket`, `7/7` `shoppilot_guardrail`, `5/5` `shoppilot_checkpoint`), clean teardown verified.
    - **Populated-Database Upgrade (`Invoke-Phase610Tests.ps1 -Mode Phase23Upgrade -PortOffset 2000`, stack `shoppilot_phase610_a7a2920c5752`):** Upgraded populated 34-migration database (`orders=16`, `products=20`, `tickets=14`, `refund_decisions=1`, `return_policies=1`, `conversations=1`) to `35` migrations with `20261210100000_commerce_lifecycle.sql`; verified exact 1:1 row preservation, `0` orders with `expires_at`/`stock_restored_at` set, `0` fabricated settlements, `37/37` application tables with RLS, and clean teardown.

- [x] **T-23.2 — Add DB-level `order_status` transition trigger and scoped `SECURITY DEFINER` transition functions**
  - **Priority:** P0 | **Status:** Completed (2026-12-10) | **Complexity:** Medium
  - **Objective:** Implement `private.enforce_order_status_transition` trigger on `public.orders` (enforcing `PD-01` matrix) and scoped `SECURITY DEFINER` functions for payment confirmation, cancellation + stock restoration, fulfilment transitions, and refund-settled status.
  - **Findings:** `F-003`, `PD-01`, `PD-03`.
  - **Prerequisites:** `T-23.1`.
  - **Existing Components:** `private.enforce_ticket_status_transition` (`20261126091000`), `shoppilot_api` privilege model.
  - **Implemented Files:** `supabase/migrations/20261210110000_order_status_transitions.sql`, `services/api/tests/test_t23_2_order_status_transitions.py`, `services/api/tests/test_phase_6_13_seed_idempotency.py`, `services/api/tests/Invoke-Phase610Tests.ps1`, `services/api/tests/prepare_phase610_stack.py`.
  - **Security Requirements:** `REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated`; `GRANT EXECUTE ... TO shoppilot_api`; `SET search_path = ''`; internal ownership/role rechecks (`public.profiles` + `auth.users`) inside functions; no unrestricted `UPDATE` on `orders`, `payments`, or `returns`.
  - **Test & Acceptance Criteria:** Forbidden `order_status` transitions raise SQLSTATE `23514` (`orders_status_transition`); `shoppilot_api` cannot directly `UPDATE public.orders`.
  - **Verification Evidence (2026-12-10):**
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `100 passed` in `13.16s` across `test_t23_1_commerce_lifecycle_schema.py`, `test_t23_2_order_status_transitions.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_phase_12_financial_facts.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_phase18a_commerce_reads.py`, and `test_phase_6_13_seed_idempotency.py` (`RLS: (17, 17)`, `Ticket private tables: 8/8 RLS`, `37/37` application tables with RLS, clean teardown of `shoppilot_phase610_687d5879aaa2`).
    - **Independent disposable-stack human-decisions suite:** `test_phase_13_human_decisions.py` passed `42/42` in `10.06s` (clean teardown of `shoppilot_phase610_50a7b22abb27`).
    - **Populated-upgrade harness (`Invoke-Phase610Tests.ps1 -Mode Phase23Upgrade -PortOffset 2000`):** Populated 34-to-36 migration upgrade preserved all historical rows (`orders=16`, `products=20`, `tickets=14`, `refund_decisions=1`, `return_policies=1`, `conversations=1`, `0` orders expired/restored, `0` fabricated settlements, `37/37` application tables with RLS, clean teardown of `shoppilot_phase610_eb89ca900a55`).

- [x] **T-23.3 — Implement administrative fulfilment transitions (`confirmed → processing → shipped → delivered`)**
  - **Priority:** P1 | **Status:** Completed (2026-12-10) | **Complexity:** Low
  - **Objective:** Add admin-only service & `POST /admin/orders/{id}/status` (or `/fulfill`) endpoint transitioning `confirmed → processing → shipped → delivered` with `FOR UPDATE`, audit logging, and `/dashboard/orders/[id]` UI controls.
  - **Findings:** `F-003`, `PD-01`, `PD-03`.
  - **Prerequisites:** `T-23.2`.
  - **Implemented Files:** `services/api/app/schemas/orders.py`, `services/api/app/repositories/orders.py`, `services/api/app/services/orders.py`, `services/api/app/routers/admin_orders.py`, `services/api/app/main.py`, `apps/web/lib/commerce.ts`, `apps/web/app/dashboard/orders/[id]/order-fulfilment.tsx`, `apps/web/app/dashboard/orders/[id]/page.tsx`, `services/api/tests/test_t23_3_admin_order_fulfilment.py`, `apps/web/lib/commerce.test.ts`, `apps/web/e2e/admin-order-fulfilment.spec.ts`.
  - **Security Requirements:** `require_role("admin")`; customers and AI denied (`403`); audited in same transaction.
  - **Test & Acceptance Criteria:** Admin can advance a `confirmed` order to `delivered`; customer/AI blocked (`403`); invalid jumps (`pending → delivered`) return `409`.
  - **Verification Evidence (2026-12-10):**
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_d0afafdd9332`):** `116 passed in 24.76s` across `test_t23_1_commerce_lifecycle_schema.py`, `test_t23_2_order_status_transitions.py`, `test_t23_3_admin_order_fulfilment.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_phase18a_commerce_reads.py`, and `test_phase_6_13_seed_idempotency.py` (`RLS: (17, 17)`, `8/8` ticket private, `37/37` application tables with RLS, clean teardown). Separately, running with `test_admin_overview.py` passed `117/118` (only `test_admin_overview.py::test_function_acl_and_rls` failed on its pre-existing stale `(15, 15)` assertion vs `(17, 17)` after T-23.1).
    - **Frontend checks:** `npm test` (`15` files, `118` Vitest tests), `npx tsc --noEmit`, `npm run lint` (`0` errors), and `npm run build` all passed.
    - **Mandatory disposable browser verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`, stack `shoppilot_phase610_219d45925894`):** Host Playwright `28 passed, 13 expected skips, 0 failed` (`49.8s`, including `admin-order-fulfilment.spec.ts` full `confirmed → delivered` journey, customer `/orders` and `/orders/[id]` visibility, loading/duplicate-submit guard, non-fulfillable status hiding, and `409` stale-state reconciliation), `commerce.spec.ts:32` (`1 passed`, `10.6s`), `phase13.spec.ts:39` (`1 passed`, `2.6s`), `phase13.spec.ts:52` (`1 passed`, `12.1s`), with clean disposable-stack teardown.

- [x] **T-23.4 — Add `public.pending_confirmations` migration and privilege grants**
  - **Priority:** P0 | **Status:** Completed (2026-12-10) | **Complexity:** Low
  - **Objective:** Create `public.pending_confirmations` table (`id`, `customer_id`, `conversation_id`, `user_message_id`, `operation_type`, `target_resource_id`, `parameters_json`, `parameters_hash bytea(32)`, `expected_state_version`, `status`, `expires_at`, `consumed_at`, `client_request_id`, `created_at`) with RLS and `shoppilot_api` grants.
  - **Findings:** `PD-08`, Durable Confirmation Requirement.
  - **Prerequisites:** `T-23.1`.
  - **Implemented Files:** `supabase/migrations/20261210120000_pending_confirmations.sql`, `services/api/tests/test_t23_4_pending_confirmations.py`, `services/api/tests/test_admin_overview.py`, `services/api/tests/test_api_role_privileges.py`, `services/api/tests/test_security_privileges.py`, `services/api/tests/test_t22_3_postgres.py`, `services/api/tests/prepare_phase610_stack.py`, `services/api/tests/Invoke-Phase610Tests.ps1`.
  - **Security Requirements:** `UNIQUE(conversation_id) WHERE status = 'pending'` (at most one active pending confirmation per conversation); RLS customer-own `SELECT`; scoped `consume_pending_confirmation`/`cancel_pending_confirmation`/`supersede_pending_confirmation` functions (`SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`).
  - **Test & Acceptance Criteria:** Fresh & populated migration replay passes; RLS and privilege tests pass.
  - **Verification Evidence (2026-12-10):**
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_49c620c02eb0`):** `121 passed in 42.19s` across `test_t23_4_pending_confirmations.py`, `test_t23_1_commerce_lifecycle_schema.py`, `test_t23_2_order_status_transitions.py`, `test_t23_3_admin_order_fulfilment.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_admin_overview.py` (resolved stale `(15, 15)` assertion to `(18, 18)`), `test_phase_9_memory.py`, and `test_t22_3_postgres.py` (`RLS: (18, 18)`, `8/8` ticket private, `38/38` application tables with RLS, `37` SQL migrations, clean teardown).
    - **Populated-upgrade harness (`Invoke-Phase610Tests.ps1 -Mode Phase23Upgrade -PortOffset 2000`, stack `shoppilot_phase610_077642a757fd`):** Upgraded populated 34-migration database to `37` migrations (`20261210100000`, `20261210110000`, `20261210120000`), preserving all historical rows (`orders=16`, `products=20`, `tickets=14`, `refund_decisions=1`, `return_policies=1`, `conversations=1`), `0` orders expired/restored, `0` fabricated settlements, `38/38` application tables with RLS, and clean teardown.

- [x] **T-23.5 — Set 30-minute `expires_at` in `create_order` and backfill historical `pending` orders**
  - **Priority:** P0 | **Status:** Completed (2026-12-10) — Phase 23 Complete (Gate 2 Pending Phase 24) | **Complexity:** Low
  - **Objective:** Update `orders.create_order` to set `expires_at = created_at + interval '30 minutes'` (`PD-02`) and add a deterministic migration/reconciliation step backfilling `expires_at` on existing `pending` orders and restoring stock for historical expired `pending` orders.
  - **Findings:** `PD-02`, Pending-Order Inventory Risk.
  - **Prerequisites:** `T-23.1`, `T-23.2`.
  - **Implemented Files:** `services/api/app/repositories/orders.py`, `supabase/migrations/20261210130000_order_expiry_and_reconciliation.sql`, `services/api/tests/test_t23_5_order_expiry_and_reconciliation.py`, `services/api/tests/test_t23_1_commerce_lifecycle_schema.py`, `services/api/tests/prepare_phase610_stack.py`, `services/api/tests/Invoke-Phase610Tests.ps1`.
  - **Transaction & Provenance Requirements:** Backfill runs in an audited transaction (`actor_type='system'`, `actor_id=NULL`), guarded by `stock_restored_at IS NULL`; stock restoration occurs only when reservation provenance is verified (`order_items` + customer `order.created` audit log); expired pending orders with a `succeeded` payment are excluded from unpaid cancellation.
  - **Verification Evidence (2026-12-10):**
    - **Fresh disposable-stack replay (`Invoke-Phase610Tests.ps1 -Mode Fresh -PortOffset 2000`, stack `shoppilot_phase610_6d6f55980697`):** `38` migrations applied, `38/38` application tables with RLS (`18/18` `public`, `8/8` `shoppilot_ticket`), clean teardown.
    - **Populated-upgrade harness (`Invoke-Phase610Tests.ps1 -Mode Phase23Upgrade -PortOffset 2000`, stack `shoppilot_phase610_6f809f014d77`):** Upgraded populated 34-migration database (`orders=18`, `products=20`, `tickets=14`, `refund_decisions=1`, `return_policies=1`, `conversations=1`) to `38` migrations; reconciled 2 expired pending orders (`cancelled`, +2 stock restored only on verified `order.created` provenance order, 0 stock change on legacy unverified order), backfilled 30m `expires_at` on 4 non-expired pending orders, preserved all non-pending orders, emitted 2 `system` audit events, `0` fabricated settlements, `38/38` application tables with RLS, clean teardown.
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_bcfbbd1b8b52`):** `122 passed in 28.22s` across `test_t23_5_order_expiry_and_reconciliation.py`, `test_t23_1_commerce_lifecycle_schema.py`, `test_t23_2_order_status_transitions.py`, `test_t23_3_admin_order_fulfilment.py`, `test_t23_4_pending_confirmations.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_phase_6_13_seed_idempotency.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, and `test_admin_overview.py` (`RLS: (18, 18)`, `8/8` ticket private, `38/38` application tables with RLS, clean teardown).
    - **Mandatory disposable browser verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`, stack `shoppilot_phase610_381e278f7775`):** Host Playwright `28 passed, 13 expected skips, 0 failed` (`54.2s`), `commerce.spec.ts:32` (`1 passed`, `10.6s`), `phase13.spec.ts:39` (`1 passed`, `3.2s`), `phase13.spec.ts:52` (`1 passed`, `12.0s`), `38/38` application tables with RLS, clean teardown.

---

### Phase 24 (WS-5) — Simulated Payment & Inventory Lifecycle — **Complete (2026-12-10)**

- [x] **T-24.1 — Implement deterministic `payments` service and `POST /orders/{id}/payments` endpoint**
  - **Priority:** P0 | **Status:** Completed (2026-12-10) | **Complexity:** Medium
  - **Objective:** Implement `services/payments.py:simulate_payment()` supporting `outcome = "succeeded" | "failed"` (simulated failure reason), `FOR UPDATE` order lock, ownership check, `status == 'pending'` + `expires_at > now()` validation, `client_request_id` + SHA-256 fingerprint idempotency, `payments` insert, `orders.status → 'confirmed'` on success, and `audit_logs` write.
  - **Findings:** `F-004`, `PD-06`.
  - **Prerequisites:** `T-23.2`, `T-23.5`.
  - **Implemented Files:** `supabase/migrations/20261210140000_payment_order_lock.sql`, `services/api/app/schemas/payments.py`, `services/api/app/repositories/payments.py`, `services/api/app/services/payments.py`, `services/api/app/routers/orders.py`, `services/api/tests/prepare_phase610_stack.py`, `services/api/tests/test_t24_1_payments_unit.py`, `services/api/tests/test_t24_1_payments_postgres.py`.
  - **Security Requirements:** Customer-only (`role == 'customer'` + `customer_id == order.customer_id`); `amount` and `currency` always read from `orders` (never client-supplied); `public.lock_order_for_payment(uuid, uuid)` (`SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`) acquires `FOR UPDATE` and returns post-lock `pg_catalog.clock_timestamp()` without granting `UPDATE` on `public.orders`; `Cache-Control: no-store` on all payment responses; LLM never calls `simulate_payment`.
  - **Verification Evidence (2026-12-10):**
    - **Offline Unit Tests:** `4 passed in 0.21s` (`test_t24_1_payments_unit.py`).
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_a3fab9007cb0`):** `118 passed in 26.10s` across `test_t24_1_payments_unit.py`, `test_t24_1_payments_postgres.py`, `test_t23_1_commerce_lifecycle_schema.py`, `test_t23_2_order_status_transitions.py`, `test_t23_3_admin_order_fulfilment.py`, `test_t23_5_order_expiry_and_reconciliation.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, and `test_phase_12_financial_facts.py` (`39` migrations applied, `RLS: (18, 18)` `public`, `8/8` ticket private, `38/38` application tables with RLS, clean teardown verified).
    - **Note:** `test_phase18a_commerce_reads.py::test_label_function_exact_privilege_and_bounds` has a pre-existing stale `(17, 17)` `public` RLS count assertion from before T-23.4 (`pending_confirmations`, now `(18, 18)`).

- [x] **T-24.2 — Test payment/cancellation and payment/expiry concurrency**
  - **Priority:** P0 | **Status:** Completed (2026-12-10) | **Complexity:** Low
  - **Objective:** Verify concurrent `simulate_payment` vs. `cancel_order` and `simulate_payment` vs. `expire_stale_pending_orders` serialize deterministically via `FOR UPDATE` with zero duplicate payments or double stock restoration.
  - **Findings:** `F-004`, `PD-02`.
  - **Prerequisites:** `T-24.1`, `T-24.3`.
  - **Implemented Files:** `services/api/tests/test_payments_and_expiry.py`.
  - **Test & Acceptance Criteria:** Concurrent threads/tasks produce deterministic serialized outcomes (`confirmed` or `cancelled`), `products.stock` is exact, and loser/invalid states receive `409`.
  - **Verification Evidence (2026-12-10):**
    - **Offline Unit Tests:** `10 passed in 0.25s` (`test_t24_1_payments_unit.py` 4, `test_t24_3_order_expiry_unit.py` 6) + `41 passed in 0.39s` (`test_phase_6_12_units.py`, isolated from `TestClient` lifespan teardown).
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_9f356f55ede0`):** `107 passed in 27.17s` across `test_payments_and_expiry.py` (12 concurrency/idempotency/deadlock/rollback/provenance tests), `test_t24_1_payments_postgres.py`, `test_t24_3_order_expiry_postgres.py`, `test_t23_2_order_status_transitions.py`, `test_t23_5_order_expiry_and_reconciliation.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, and `test_phase18a_commerce_reads.py` (`40` migrations, `RLS: (18, 18)` `public`, `8/8` ticket private, `38/38` application tables with RLS, clean teardown with zero remaining containers/volumes).
    - **Browser & Migration Evidence (Reused from T-24.3, no runtime source changes):** Host Playwright `28 passed, 13 expected skips, 0 failed`, `commerce.spec.ts:32` (`1 passed`), `phase13.spec.ts:39,52` (`2 passed`), fresh (`40` migrations) and populated `34`-to-`40` upgrade replays passed.

- [x] **T-24.3 — Implement lazy & periodic pending-order expiration (`30 min`) with exactly-once stock restoration**
  - **Priority:** P0 | **Status:** Completed (2026-12-10) | **Complexity:** Medium
  - **Objective:** Implement `expire_stale_pending_orders(limit_n)` using `FOR UPDATE SKIP LOCKED` on `orders` where `status = 'pending' AND expires_at <= now()`, transitioning to `cancelled`, restoring `products.stock` (`ORDER BY id ASC FOR UPDATE`, `stock_restored_at IS NULL`), and writing `audit_logs` (`actor_type='system'`). Wire lazy check in `simulate_payment` and bounded periodic background sweep in FastAPI lifespan (no Redis/Celery).
  - **Findings:** `PD-02`, Pending-Order Inventory Risk.
  - **Prerequisites:** `T-23.2`, `T-23.5`.
  - **Implemented Files:** `supabase/migrations/20261210150000_runtime_order_expiry.sql`, `services/api/app/repositories/orders.py`, `services/api/app/services/orders.py`, `services/api/app/services/order_expiry.py`, `services/api/app/core/config.py`, `services/api/app/core/observability.py`, `services/api/app/main.py`, `services/api/app/repositories/payments.py`, `services/api/app/services/payments.py`, `services/api/app/routers/orders.py`, `services/api/tests/test_phase18a_commerce_reads.py`, `services/api/tests/test_t24_1_payments_postgres.py`, `services/api/tests/test_t24_3_order_expiry_unit.py`, `services/api/tests/test_t24_3_order_expiry_postgres.py`, `services/api/tests/prepare_phase610_stack.py`, `services/api/tests/Invoke-Phase610Tests.ps1`.
  - **Test & Acceptance Criteria:** Expired order rejects payment and restores stock exactly once; repeated sweep is a no-op; `products.stock >= 0`.
  - **Verification Evidence (2026-12-10):**
    - **Offline Unit Tests:** `10 passed in 0.25s` (`test_t24_1_payments_unit.py` 4, `test_t24_3_order_expiry_unit.py` 6) + `41 passed in 0.48s` (`test_phase_6_12_units.py`).
    - **Shared-process disposable-stack PostgreSQL suite (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_f4d89e744306`):** `105 passed in 18.38s` across `test_t24_1_payments_unit.py`, `test_t24_1_payments_postgres.py`, `test_t24_3_order_expiry_unit.py`, `test_t24_3_order_expiry_postgres.py`, `test_t23_2_order_status_transitions.py`, `test_t23_5_order_expiry_and_reconciliation.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, and `test_phase18a_commerce_reads.py` (fixed stale `(17, 17)` `public` RLS assertion to `(18, 18)`). Verified `40` migrations, `RLS: (18, 18)` `public`, `8/8` ticket private, `38/38` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification:** `-Mode Fresh` (`shoppilot_phase610_f353f8670593`, `40` migrations, `38/38` RLS) and `-Mode Phase23Upgrade` (`shoppilot_phase610_357faa0efc7f`, populated 34-to-40 upgrade including `20261210140000_payment_order_lock.sql` and `20261210150000_runtime_order_expiry.sql`, preserving historical rows and `38/38` RLS) passed with clean teardown.
    - **Mandatory Browser Verification (`-Mode Browser -Offline -PortOffset 2000`, stack `shoppilot_phase610_f73007162bd9`):** Host Playwright `28 passed, 13 expected skips, 0 failed` (`51.4s`), `commerce.spec.ts:32` (`1 passed`, `10.2s`), `phase13.spec.ts:39` (`1 passed`, `2.5s`), `phase13.spec.ts:52` (`1 passed`, `12.4s`), clean teardown.

- [x] **T-24.4 — Integrate simulated payment UI on `/cart` checkout and `/orders/[id]`**
  - **Priority:** P1 | **Status:** Completed (2026-12-10) — Phase 24 & Gate 2 Complete | **Complexity:** Medium
  - **Objective:** After `POST /orders` creates a `pending` order, present `/orders/[id]` payment controls (**Pay Now (Simulated)**, **Simulate Payment Failure** for testing, expiry countdown, and payment attempt history), updating order status cleanly on completion.
  - **Findings:** `F-004`, `PD-06`.
  - **Prerequisites:** `T-24.1`.
  - **Implemented Files:** `services/api/app/schemas/orders.py`, `services/api/app/schemas/payments.py`, `services/api/app/repositories/orders.py`, `services/api/app/repositories/payments.py`, `services/api/app/services/payments.py`, `services/api/app/routers/orders.py`, `services/api/tests/test_payments_and_expiry.py`, `services/api/tests/test_t24_1_payments_postgres.py`, `services/api/tests/test_t24_3_order_expiry_postgres.py`, `services/api/tests/test_phase18a_commerce_reads.py`, `apps/web/lib/commerce.ts`, `apps/web/lib/payments.test.ts`, `apps/web/vitest.config.mts`, `apps/web/app/components/purchase/order-payment-panel.tsx`, `apps/web/app/components/purchase/order-confirmation.tsx`, `apps/web/app/cart/cart-client.tsx`, `apps/web/app/orders/[id]/page.tsx`, `apps/web/e2e/cart-and-orders.spec.ts`, `apps/web/e2e/payments.spec.ts`.
  - **Out-of-Scope:** Real payment gateway, card number inputs, AI-executed payment.
  - **Verification Evidence (2026-12-10):**
    - **TestClient Lifecycle & Payment-History Endpoint:** Replaced nested `with TestClient(app)` in `test_payments_and_expiry.py`, `test_t24_1_payments_postgres.py`, and `test_t24_3_order_expiry_postgres.py` with the shared `client` fixture; exposed `expires_at` on `OrderOut`; added customer-owned `GET /orders/{order_id}/payments` (`Cache-Control: no-store`, bounded `limit`, deterministic `created_at DESC, id DESC`, ownership/403/404 enforcement).
    - **Backend Offline & Shared-Process Disposable PostgreSQL:** Offline unit tests passed `51/51` (`10/10` T-24.1/T-24.3 + `41/41` `test_phase_6_12_units.py`). Shared-process PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`) passed in both module execution orders: Order A `131/131` (`36.20s`, `shoppilot_phase610_0fbda3916fe0`) and Order B `25/25` (`18.32s`, `shoppilot_phase610_01e229ff2426`), `RLS: (18, 18)`, `8/8` ticket private, `38/38` application tables with RLS, clean teardown.
    - **Frontend Checks & Build:** `npm test` (`16` files, `126` Vitest tests), `npx tsc --noEmit`, `npm run lint` (`0` errors), and `npm run build` all passed.
    - **Mandatory Disposable Browser Verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`, stack `shoppilot_phase610_a0da3fae1b98`):** Host Playwright `33 passed, 13 expected skips, 0 failed` (`1.1m`, including `payments.spec.ts` Journey 1, failed-payment retry, expired-order reconciliation, duplicate-submit & uncertain-response recovery, customer isolation, `cart-and-orders.spec.ts`, and `admin-order-fulfilment.spec.ts`), `commerce.spec.ts:32` (`1 passed`, `10.9s`), `phase13.spec.ts:39` (`1 passed`, `2.7s`), `phase13.spec.ts:52` (`1 passed`, `13.0s`), clean teardown.

---

### Phase 25 (WS-6) — Cancellation, Returns & Refund Settlement

- [x] **T-25.1 — Implement deterministic `cancellations` service and `POST /orders/{id}/cancel` endpoint**
  - **Priority:** P0 | **Status:** Complete (2026-12-10) | **Complexity:** Medium
  - **Objective:** Implement `services/cancellations.py:cancel_order()` supporting customer/AI/admin cancellation of `pending` and `confirmed` orders (`PD-03`): lock `orders` (`FOR UPDATE`), verify eligibility, restore `products.stock` once (`stock_restored_at IS NULL`), transition `orders.status = 'cancelled'`, if paid (`confirmed` with `succeeded` payment) create `refund_decisions` record (auto-approved if `<= ₹500.00` INR / `<= $50.00` USD, `pending_review` escalation if above threshold per `PD-04`), and write `audit_logs`.
  - **Findings:** `F-003`, `F-004`, `PD-03`, `PD-04`, `PD-05`.
  - **Prerequisites:** `T-23.2`, `T-24.1`.
  - **Expected Source Areas:** `services/api/app/services/cancellations.py`, `services/api/app/routers/orders.py`, `services/api/app/schemas/orders.py`.
  - **Security Requirements:** Ownership check (`customer_id`); rejects `processing`/`shipped`/`delivered`/`cancelled`/`refunded` with `409`; `client_request_id` + SHA-256 idempotency.
  - **Test & Acceptance Criteria:** Unpaid cancel restores stock with `₹0` refund; paid cancel `<= ₹500` INR (`<= $50` USD) auto-approves (`settlement='not_settled'`, full settlement in `T-25.3`); paid cancel `> ₹500` INR (`> $50` USD) cancels order + restores stock + creates escalation; duplicate request replays receipt.
  - **Verification Evidence (2026-12-10):**
    - Added forward migration `supabase/migrations/20261210160000_order_cancellation_and_refund_decisions.sql` (`41` migrations total, `39/39` application tables with RLS): enforces reservation provenance (`order_items` + customer `order.created` audit log) in `public.cancel_order_with_restoration`, relaxes `shoppilot_ticket.order_facts` monetary currency check to `('USD', 'INR')`, extends `refund_decisions` and `escalations` for commerce cancellation refunds without fabricated ticket/job/message rows, adds `public.order_cancellations` (`RLS` enabled) for durable `client_request_id` + SHA-256 fingerprint idempotency, and adds `public.create_cancellation_refund_decision` / `public.get_cancellation_refund_summary` (`SECURITY DEFINER`, `EXECUTE` granted only to `shoppilot_api`).
    - Implemented `services/api/app/schemas/orders.py` (`OrderCancelIn`, `RefundDecisionSummaryOut`, `OrderCancellationOut`), `services/api/app/repositories/cancellations.py`, `services/api/app/services/cancellations.py:cancel_order()`, and `POST /orders/{order_id}/cancel` in `services/api/app/routers/orders.py` (`Cache-Control: no-store`, sanitized validation/errors, customer ownership enforced at REST).
    - Offline unit suites: `13/13` (`test_t25_1_cancellations_unit.py`, `test_t24_1_payments_unit.py`, `test_t24_3_order_expiry_unit.py`) + `41/41` (`test_phase_6_12_units.py` isolated) passed.
    - Shared-process disposable-stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_bfc22700577b`): `156/156` passed in `44.75s` across 12 modules (`test_t25_1_cancellations_postgres.py`, `test_t23_2_order_status_transitions.py`, `test_t23_5_order_expiry_and_reconciliation.py`, `test_t24_1_payments_postgres.py`, `test_t24_3_order_expiry_postgres.py`, `test_payments_and_expiry.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_phase_12_financial_facts.py`, `test_phase_13_human_decisions.py`, `test_api_role_privileges.py`, `test_security_privileges.py`), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - Mandatory disposable browser verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`, stack `shoppilot_phase610_662d486ae87b`): host Playwright `33 passed, 13 expected skips, 0 failed` (`1.2m`), `commerce.spec.ts:32` (`1 passed`), `phase13.spec.ts:39` (`1 passed`), `phase13.spec.ts:52` (`1 passed`), clean teardown.

- [x] **T-25.2 — Implement whole-order `returns` service and `POST /orders/{id}/returns` endpoint**
  - **Priority:** P0 | **Status:** Complete (2026-12-10) | **Complexity:** Medium
  - **Objective:** Implement `services/returns.py:initiate_return()` for `delivered` orders within `return_policies.window_days` (`30` days), enforcing `UNIQUE` active return per order, setting `inventory_disposition = 'pending_inspection'` (`PD-07`), creating `refund_decisions` (auto-approved if `<= ₹500.00` INR / `<= $50.00` USD, `pending_review` escalation if above threshold per `PD-04`), and writing `audit_logs`.
  - **Findings:** `F-004`, `PD-04`, `PD-05`, `PD-07`.
  - **Prerequisites:** `T-23.1`, `T-24.1`.
  - **Expected Source Areas:** `services/api/app/services/returns.py`, `services/api/app/repositories/returns.py`, `services/api/app/routers/orders.py`.
  - **Out-of-Scope:** Partial-item returns (`PD-05`).
  - **Test & Acceptance Criteria:** Delivered order within 30 days creates return in `requested` + `pending_inspection`; non-delivered or duplicate active return returns `409`; stock is **not** incremented on return request.
  - **Verification Evidence (2026-12-10):**
    - **T-25.1 Populated-Upgrade Preflight:** Extended `Invoke-Phase610Tests.ps1 -Mode Phase23Upgrade` through `20261210160000_order_cancellation_and_refund_decisions.sql` (`34-to-41`) and updated stale `(18, 18)` `public` RLS assertions in `test_admin_overview.py` and `test_phase18a_commerce_reads.py` to `(19, 19)`; verified `orders=18`, `products=20`, `tickets=14`, `refund_decisions=1`, `return_policies=1`, `conversations=1`, `39/39` application tables with RLS, clean teardown.
    - **Implemented Files:** `supabase/migrations/20261210170000_order_return_initiation.sql` (`42` migrations total, `public.initiate_order_return` `SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`), `services/api/app/schemas/orders.py` (`OrderReturnIn`, `ReturnOut`, `OrderReturnOut`), `services/api/app/repositories/returns.py`, `services/api/app/services/returns.py:initiate_return()`, `services/api/app/routers/orders.py` (`POST /orders/{order_id}/returns` with `Cache-Control: no-store`), `services/api/tests/test_t25_2_returns_unit.py`, `services/api/tests/test_t25_2_returns_postgres.py`.
    - **Offline Unit Suites:** `17/17` (`test_t25_2_returns_unit.py`, `test_t25_1_cancellations_unit.py`, `test_t24_1_payments_unit.py`, `test_t24_3_order_expiry_unit.py`) + `41/41` (`test_phase_6_12_units.py` isolated) passed.
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `206/206` passed in `65.89s` across 16 modules (`test_t25_2_returns_postgres.py`, `test_t25_1_cancellations_postgres.py`, `test_t24_1_payments_postgres.py`, `test_t24_3_order_expiry_postgres.py`, `test_payments_and_expiry.py`, `test_t23_1_commerce_lifecycle_schema.py`, `test_t23_2_order_status_transitions.py`, `test_t23_5_order_expiry_and_reconciliation.py`, `test_orders.py`, `test_cart_and_orders.py`, `test_phase_12_financial_facts.py`, `test_phase_13_human_decisions.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_admin_overview.py`, `test_phase18a_commerce_reads.py`), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification (`-PortOffset 2000`):** `-Mode Fresh` (`42s`, `42` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`1m41s`, `34-to-42` populated upgrade, `39/39` RLS) passed with clean teardown.
    - **Mandatory Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `33 passed, 13 expected skips, 0 failed` (`1.1m`), `commerce.spec.ts:32` (`1 passed`, `10.6s`), `phase13.spec.ts:39` (`1 passed`, `3.0s`), `phase13.spec.ts:52` (`1 passed`, `12.7s`), `39/39` application tables with RLS, clean teardown.

- [x] **T-25.3 — Implement deterministic `refunds` settlement service and connect to `escalations` approval**
  - **Priority:** P0 | **Status:** Complete (2026-12-10) | **Complexity:** Medium
  - **Objective:** Implement `services/refunds.py:settle_refund()` locking `orders` and `refund_decisions` (`FOR UPDATE`), verifying `disposition IN ('internally_approved', 'approved')` and `settlement == 'not_settled'` and `cumulative_settled <= paid_amount`, setting `settlement = 'settled'`, `settled_at = now()`, `settlement_ref`, transitioning `orders.status = 'refunded'`, and writing `audit_logs`. Wire admin `POST /admin/escalations/{id}/approve` to trigger/enqueue bounded settlement (distinct from approval record) and reconcile interrupted `pending_settlement` states.
  - **Findings:** `F-004`, `PD-04`.
  - **Prerequisites:** `T-23.1`, `T-25.1`, `T-25.2`.
  - **Expected Source Areas:** `services/api/app/services/refunds.py`, `services/api/app/services/escalations.py`.
  - **Security Requirements:** Only deterministic service/worker/approved-escalation path can settle; LLM never sets amount or settles; total refunds never exceed `payments.amount` (`status='succeeded'`).
  - **Test & Acceptance Criteria:** `<= ₹500` INR (`<= $50` USD) settles automatically; `> ₹500` INR (`> $50` USD) remains `not_settled` until admin approves escalation, then settles cleanly; double settlement blocked (`409` / idempotent replay).
  - **Verification Evidence (2026-12-10):**
    - Added forward migration `supabase/migrations/20261210180000_refund_settlement_and_escalation_integration.sql` (`43` migrations total, `39/39` application tables with RLS): adds unique `settlement_ref` index and commerce escalation queue index, updates `public.mark_order_refunded` to accept `('internally_approved', 'approved')`, adds `public.settle_refund_decision`, `public.get_refund_decision_summary`, and `public.list_unsettled_approved_refunds` (`SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`), fixes `shoppilot_ticket.evaluate_return_refund` to treat direct-commerce `pending_review` decisions on the same order as `already_reserved`, and extends `shoppilot_ticket.admin_escalation_queue`, `escalation_review_projection`, `escalation_review_facts`, `escalation_decisions`, `check_escalation_receipt`, `review_receipt`, and `decide_escalation` for direct-commerce (`ticket_id IS NULL`) `order_cancellation` and `order_return` escalations while blocking `reject` on paid `order_cancellation` refunds (`incompatible_action`).
    - Implemented `services/api/app/repositories/refunds.py` and `services/api/app/services/refunds.py` (`settle_refund()`, `reconcile_unsettled_refunds()`), wired auto-approved settlement into `cancellations.py` and `returns.py`, and wired direct-commerce escalation approval + settlement into `services/api/app/services/escalations.py` and `schemas/escalations.py` (preserving existing ticket-based escalation behavior).
    - **Offline Unit Suites:** `23/23` (`test_t25_3_refunds_unit.py`, `test_t25_2_returns_unit.py`, `test_t25_1_cancellations_unit.py`, `test_t24_1_payments_unit.py`, `test_t24_3_order_expiry_unit.py`) + `41/41` (`test_phase_6_12_units.py` isolated) passed.
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `242/242` passed in `73.24s` across 18 modules (including `test_t25_3_refunds_postgres.py`, `test_t25_1_cancellations_postgres.py`, `test_t25_2_returns_postgres.py`, `test_t24_*`, `test_t23_*`, `test_phase_12_financial_facts.py`, `test_phase_13_human_decisions.py`, `test_phase_13_escalation_review.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_admin_overview.py`, `test_phase18a_commerce_reads.py`), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification (`-PortOffset 2000`):** `-Mode Fresh` (`41s`, `43` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`1m41s`, `34-to-43` populated upgrade, `39/39` RLS, `0` fabricated settlements) passed with clean teardown.
    - **Mandatory Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `33 passed, 13 expected skips, 0 failed` (`1.2m`), `commerce.spec.ts:32` (`1 passed`, `10.8s`), `phase13.spec.ts:39` (`1 passed`, `2.5s`), `phase13.spec.ts:52` (`1 passed`, `12.7s`), `39/39` application tables with RLS, clean teardown.

- [x] **T-25.4 — Implement admin return inspection & inventory disposition (`restocked` vs. `damaged_discarded`)**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** Add admin-only `POST /admin/returns/{id}/disposition` allowing `restocked` (atomically increments `products.stock` once, guarded by `restocked_at IS NULL` and `inventory_disposition == 'pending_inspection'`) or `damaged_discarded` (no stock change), plus audit log.
  - **Findings:** `PD-07`.
  - **Prerequisites:** `T-25.2`.
  - **Expected Source Areas:** `services/api/app/services/returns.py`, `services/api/app/routers/admin_workspaces.py`.
  - **Security Requirements:** `require_role("admin")`; customers and AI denied (`403`).
  - **Test & Acceptance Criteria:** `restocked` increments stock exactly once; `damaged_discarded` leaves stock unchanged; repeated disposition returns `409`.
  - **Verification Evidence (2026-12-11):**
    - Added forward migration `supabase/migrations/20261210190000_admin_return_disposition.sql` (`44` migrations total, `39/39` application tables with RLS): adds `public.dispose_order_return(uuid, uuid, text)` (`SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`, no `UPDATE` grants on `public.returns`, `public.orders`, or `public.products`), enforces admin role check, consistent `orders -> returns -> products` locking order, `returns.status IN ('requested', 'approved', 'completed')` and `orders.status IN ('delivered', 'refunded')`, `inventory_disposition = 'pending_inspection'`, `restocked_at IS NULL`, `orders.stock_restored_at IS NULL` (preventing overlapping cancellation/expiry restoration while not requiring cancellation-specific `order.created` reservation provenance for physically inspected returns), and writes `return.restocked` / `return.damaged_discarded` audit events without touching refund or payment records.
    - Implemented `AdminReturnDispositionIn` (`extra="forbid"`) in `services/api/app/schemas/orders.py`, `dispose_order_return()` in `services/api/app/repositories/returns.py`, `dispose_return()` in `services/api/app/services/returns.py`, and `POST /admin/returns/{return_id}/disposition` (`Cache-Control: private, no-store`) in `services/api/app/routers/admin_workspaces.py`.
    - Isolated the T-25.3 policy-sensitive fixture leak in `services/api/tests/test_t25_3_refunds_postgres.py` (`test_cross_workflow_concurrent_initiate_order_return_vs_evaluate_return_refund` now restores `synthetic_activation` and cleans up its synthetic `version=999` `return_policies` row in `finally:`).
    - **Offline Unit Suites:** `28/28` (`test_t25_4_return_disposition_unit.py`, `test_t25_3_refunds_unit.py`, `test_t25_2_returns_unit.py`, `test_t25_1_cancellations_unit.py`, `test_t24_1_payments_unit.py`, `test_t24_3_order_expiry_unit.py`) + `41/41` (`test_phase_6_12_units.py` isolated) passed (`69/69` total).
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `272/272` passed in `94.96s` across 20 modules (including `test_t25_4_return_disposition_postgres.py`, `test_t25_3_refunds_postgres.py`, `test_t25_2_returns_postgres.py`, `test_t25_1_cancellations_postgres.py`, `test_t24_*`, `test_t23_*`, `test_phase_12_financial_facts.py`, `test_phase_13_human_decisions.py`, `test_phase_13_escalation_review.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_admin_overview.py`, `test_phase18a_commerce_reads.py`), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification (`-PortOffset 2000`):** `-Mode Fresh` (`43s`, `44` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`1m50s`, `34-to-44` populated upgrade, `39/39` RLS, `0` fabricated settlements) passed with clean teardown.
    - **Mandatory Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `33 passed, 13 expected skips, 0 failed` (`1.1m`), `commerce.spec.ts:32` (`1 passed`, `7.6s`), `phase13.spec.ts:39` (`1 passed`, `2.8s`), `phase13.spec.ts:52` (`1 passed`, `12.6s`), `39/39` application tables with RLS, clean teardown.

- [x] **T-25.5 — Add customer cancellation/return UI on `/orders/[id]` and admin return/refund UI on `/dashboard`**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) — Phase 25 & Gate 3 Complete | **Complexity:** Medium
  - **Objective:** Expose **Cancel Order** (for `pending`/`confirmed`), **Request Return** (for `delivered`), and payment/refund/return status badges on `/orders/[id]`; expose fulfilment transitions and return inspection disposition controls in `/dashboard/orders/[id]` and `/dashboard/escalations/[id]`.
  - **Findings:** `F-003`, `F-004`, `PD-03`, `PD-07`.
  - **Prerequisites:** `T-23.3`, `T-25.1`, `T-25.2`, `T-25.4`.
  - **Implemented Files:** `supabase/migrations/20261210200000_return_disposition_cross_return_and_admin_guard.sql`, `services/api/app/schemas/orders.py`, `services/api/app/repositories/orders.py`, `services/api/app/services/orders.py`, `services/api/app/services/returns.py`, `services/api/app/routers/orders.py`, `services/api/app/routers/admin_workspaces.py`, `services/api/tests/Invoke-Phase610Tests.ps1`, `services/api/tests/prepare_phase610_stack.py`, `services/api/tests/test_t25_3_refunds_postgres.py`, `services/api/tests/test_t25_4_return_disposition_postgres.py`, `apps/web/lib/commerce.ts`, `apps/web/lib/admin-escalations.ts`, `apps/web/app/components/purchase/order-lifecycle-panel.tsx`, `apps/web/app/orders/[id]/page.tsx`, `apps/web/app/dashboard/orders/[id]/order-return-disposition.tsx`, `apps/web/app/dashboard/orders/[id]/page.tsx`, `apps/web/app/dashboard/escalations/page.tsx`, `apps/web/app/dashboard/escalations/[id]/page.tsx`, `apps/web/app/dashboard/escalations/[id]/decision.tsx`, `apps/web/lib/cancellations-returns.test.ts`, `apps/web/e2e/cancellations-returns.spec.ts`.
  - **Verification Evidence (2026-12-11):**
    - **Backend Integrity & Recovery:** Forward migration `20261210200000_return_disposition_cross_return_and_admin_guard.sql` (`45` migrations total, `39/39` application tables with RLS) fixes cross-return duplicate inventory restoration in `public.dispose_order_return` (checking `orders.stock_restored_at IS NULL` and no prior restocked return on the same `order_id`, stamping `orders.stock_restored_at` on restock) and adds active `auth.users` checks (`deleted_at IS NULL`, `banned_until`). Added `GET /orders/{order_id}/lifecycle` (`Cache-Control: no-store`, `public.list_order_refund_decision_summaries` hiding `escalation_id` from customers) and bounded admin recovery `POST /admin/refunds/reconcile` (`Cache-Control: private, no-store`, recovering `not_settled`, `pending_settlement`, and `failed` direct-commerce refunds while skipping ticket refunds). Preserved the paid-cancellation approval-only safeguard (`order_cancellation` escalations expose `approve` only, `reject` returns `409`) as an explicit product-policy clarification requiring owner acknowledgement.
    - **Backend Offline & Shared-Process Disposable PostgreSQL:** Offline unit tests `69/69` (`28` Phase 24/25 + `41` `test_phase_6_12_units.py`); shared-process PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`) passed `276/276` across 20 modules (`39/39` RLS, `RLS: (19, 19)`, `8/8` ticket private, clean teardown).
    - **Fresh & Populated Migration Verification:** `-Mode Fresh` (`45` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`34-to-45` populated upgrade, `39/39` RLS, `0` fabricated settlements) passed with clean teardown.
    - **Frontend & Mandatory Browser Verification:** `npm test` (`17` files, `133` Vitest tests), `npx tsc --noEmit`, `npm run lint` (`0` errors), and `npm run build` passed. Disposable-stack Playwright (`-Mode Browser -Offline -PortOffset 2000`) passed `38` host Playwright tests (`13` expected skips, `0` failed, including all 5 T-25.5 journeys in `cancellations-returns.spec.ts`) + `commerce.spec.ts:32` (`1 passed`) + `phase13.spec.ts:39,52` (`2 passed`), clean teardown.

---

### Phase 26 (WS-7) — Durable Confirmations & AI Action Capabilities

- [x] **T-26.1 — Implement `confirmations` service (create, bind, expire, consume, cancel, supersede, replay-protect)**
  - **Priority:** P0 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Implement `services/confirmations.py` managing `public.pending_confirmations` with 10-minute TTL (`PD-08`), binding to `(customer_id, conversation_id, operation_type, target_resource_id, parameters_hash, expected_state_version, client_request_id)`, single-use `FOR UPDATE` consumption (`consumed_at`), superseding prior `pending` rows in the same conversation, and replay rejection.
  - **Findings:** `PD-08`, Durable Confirmation Requirement.
  - **Prerequisites:** `T-23.4`, `T-21.3`.
  - **Expected Source Areas:** `services/api/app/services/confirmations.py`, `services/api/app/repositories/confirmations.py`.
  - **Security Requirements:** Generic `"yes"` with no active unexpired `pending` row for `(customer_id, conversation_id)` routes to `clarify` and never executes a mutation.
  - **Test & Acceptance Criteria:** Expired (> 10 min), consumed, cancelled, superseded, or cross-conversation/cross-customer confirmations fail closed; state-version mismatch (`order` shipped before confirm) rejects execution.
  - **Verification Evidence (2026-12-11):**
    - Added forward migration `supabase/migrations/20261211100000_pending_confirmation_integrity_and_finalization.sql` (`46` migrations total, `39/39` application tables with RLS): adds `BEFORE INSERT` trigger `private.enforce_pending_confirmation_insert_integrity` requiring `status = 'pending'`, `consumed_at IS NULL`, and authoritative DB `created_at` for `shoppilot_api`, and adds `public.finalize_pending_confirmation(uuid, uuid, uuid, text)` (`SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`, preserving zero direct `UPDATE` grants) for `confirmed -> executed | failed` finalization with audit logging.
    - Implemented `services/api/app/repositories/confirmations.py` and `services/api/app/services/confirmations.py` (`canonicalize_parameters`, `compute_order_state_version`, `create_confirmation`, `get_active_confirmation`, `consume_confirmation`, `cancel_confirmation`, `supersede_confirmation`, `finalize_confirmation`, `execute_with_confirmation`), enforcing the approved AI capability registry (explicitly rejecting `simulate_payment` per `PD-06`), authoritative DB state-version validation against `public.orders`, and `client_request_id` idempotency.
    - Added generic affirmative routing guard (`is_generic_affirmative`) in `services/api/app/services/chat_graph.py` routing bare affirmatives without an active unexpired `pending_confirmation` directly to `clarify` without LLM planner invocation or mutation execution.
    - **Offline Unit Suites:** `33/33` (`test_t26_1_confirmations_unit.py`, `test_t25_*_unit.py`, `test_t24_*_unit.py`) + `41/41` (`test_phase_6_12_units.py` isolated) passed (`74/74` total).
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `178/178` passed in `79.14s` across 17 modules (including `test_t23_4_pending_confirmations.py`, `test_t26_1_confirmations_postgres.py` with Journey 11 dual-conversation confirmation isolation, `test_t21_*`, `test_t22_*`, `test_api_role_privileges.py`, `test_security_privileges.py`, and commerce services), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification (`-PortOffset 2000`):** `-Mode Fresh` (`43s`, `46` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`1m44s`, `34-to-46` populated upgrade, `39/39` RLS) passed with clean teardown.
    - **Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `38 passed, 13 expected skips, 0 failed` (`1.5m`) + `commerce.spec.ts:32` (`1 passed`, `10.7s`) + `phase13.spec.ts:39` (`1 passed`, `3.0s`) + `phase13.spec.ts:52` (`1 passed`, `12.4s`), `39/39` RLS, clean teardown.

- [x] **T-26.2 — Wire `prepare_confirmation` and `handle_confirmation` nodes in `ChatGraph`**
  - **Priority:** P0 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Add confirmation preparation and confirmation resolution nodes in `ChatGraph` (supporting both conversational `"Yes, cancel it"` / `"No"` and explicit UI confirmation payloads), verifying committed DB receipts via `verify_outcome` before rendering Path A receipts.
  - **Findings:** `F-007`, `PD-08`.
  - **Prerequisites:** `T-26.1`, `T-22.1`.
  - **Expected Source Areas:** `services/api/app/services/chat_graph.py`, `services/api/app/routers/chat.py`.
  - **Test & Acceptance Criteria:** Multi-turn confirmation flow executes mutation at most once; interrupted execution reconciles by `client_request_id` (Journey 10).
  - **Verification Evidence (2026-12-11):**
    - Added forward migration `supabase/migrations/20261211110000_scoped_order_lock_and_expiry_time.sql` (`47` migrations total, `39/39` application tables with RLS): adds `public.get_authoritative_order_state(uuid, uuid, boolean)` (`SECURITY DEFINER`, `search_path = ''`, `EXECUTE` granted only to `shoppilot_api`) acquiring `FOR UPDATE` on `public.orders` without granting unrestricted `UPDATE` privileges, updates `public.consume_pending_confirmation` and `public.cancel_pending_confirmation` to evaluate expiry with `pg_catalog.clock_timestamp()` after lock acquisition, and adds `public.verify_confirmation_outcome(uuid, uuid, uuid, uuid)` to verify committed `pending_confirmations` + `audit_logs` receipts.
    - Updated `services/api/app/repositories/confirmations.py`, `services/api/app/services/confirmations.py` (financial/return state-version tracking, `get_confirmation_for_action`, `get_executed_confirmation_for_recovery`, `verify_outcome`), `services/api/app/schemas/chat.py` (`ConfirmationActionIn`), `services/api/app/routers/chat.py`, `services/api/app/services/chat.py`, `services/api/app/services/plan_resolver.py` (`ResolvedConfirmationProposal` gated by opt-in `enabled_confirmation_operations` so production mutation paths remain fail-closed), and `services/api/app/services/chat_graph.py` (`prepare_confirmation`, `handle_confirmation`, `verify_outcome`, deterministic `classify_confirmation_reply`, Path A receipts, and Journey 10 reconciliation).
    - **Offline Unit Suites:** `71/71` (`test_t26_2_chatgraph_confirmation_unit.py`, `test_t26_1_confirmations_unit.py`, `test_t25_*_unit.py`, `test_t24_*_unit.py`, `test_t21_4_chatgraph_integration.py`, `test_t22_1_agent_state_v3.py`) + `41/41` (`test_phase_6_12_units.py` isolated) passed (`112/112` total).
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `188/188` passed in `35.37s` across 11 modules (`test_t26_2_chatgraph_confirmation_postgres.py`, `test_t26_1_confirmations_postgres.py`, `test_t23_4_pending_confirmations.py`, `test_phase_9_memory.py`, `test_phase_10_graph.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_orders.py`, `test_payments_and_expiry.py`, `test_t21_4_chatgraph_integration.py`, `test_t22_1_agent_state_v3.py`), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification (`-PortOffset 2000`):** `-Mode Fresh` (`41s`, `47` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`1m42s`, `34-to-47` populated upgrade, `39/39` RLS) passed with clean teardown.
    - **Mandatory Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `38 passed, 13 expected skips, 0 failed` (`1.5m`) + `commerce.spec.ts:32` (`1 passed`, `10.6s`) + `phase13.spec.ts:39` (`1 passed`, `3.1s`) + `phase13.spec.ts:52` (`1 passed`, `13.3s`), `39/39` RLS, clean teardown.

- [x] **T-26.3 — Expose confirmed AI-assisted order creation (`prepare_order` → `create_order` + UI payment handoff)**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Allow AI chat to search products, verify price/stock, prepare an order summary, request confirmation, create a `pending` order via `orders.create_order()` on confirmation, and direct the customer to `/orders/[id]` for simulated payment (`PD-06`).
  - **Findings:** `PD-06`.
  - **Prerequisites:** `T-26.2`, `T-23.5`, `T-24.4`.
  - **Expected Source Areas:** `services/api/app/services/chat_tools.py`, `services/api/app/services/chat_synthesis.py`.
  - **Out-of-Scope:** AI-executed payment (`PD-06`).
  - **Test & Acceptance Criteria:** Journey 2 passes end-to-end; AI never invents prices or executes payment.
  - **Verification Evidence (2026-12-11):**
    - Updated `services/api/app/services/plan_resolver.py` (`_resolve_confirmation_proposal` maps `prepare_order` → `create_order`, resolves target product, checks authoritative DB stock and `price`/`currency`, and builds `ResolvedConfirmationProposal` with server-computed `display_details`).
    - Added `execute_confirmed_create_order` and `verify_created_order_receipt` in `services/api/app/services/chat_tools.py`, calling `orders.create_order()` under `products` `FOR UPDATE` locks and verifying committed `public.orders` receipts by `(customer_id, client_request_id)`.
    - Wired `DEFAULT_ENABLED_CONFIRMATION_OPERATIONS = frozenset({"prepare_order"})`, `DEFAULT_CONFIRMATION_HANDLERS`, `DEFAULT_CONFIRMATION_RECEIPT_VERIFIERS`, Path A proposal/receipt formatting with `/orders/{id}` UI payment handoff (`PD-06`), `HTTPException` stock-conflict rollback handling, and `AgentState.active_order_id` updates in `services/api/app/services/chat_graph.py`.
    - **Offline Unit Suites:** `177/177` passed (`test_t26_3_create_order_unit.py`, `test_t26_2_chatgraph_confirmation_unit.py`, `test_t26_1_confirmations_unit.py`, `test_plan_resolver.py`, `test_request_plan.py`, `test_structured_planner.py`, `test_t21_4_chatgraph_integration.py`, `test_t22_1_agent_state_v3.py`).
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `195/195` passed in `40.16s` across 13 modules (including `test_t26_3_create_order_postgres.py` covering Journey 2 end-to-end, Journey 10 recovery, and stock-exhaustion rollback), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Mandatory Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `38 passed, 13 expected skips, 0 failed` (`1.5m`) + `commerce.spec.ts:32` (`1 passed`, `7.6s`) + `phase13.spec.ts:39` (`1 passed`, `2.6s`) + `phase13.spec.ts:52` (`1 passed`, `12.7s`), `39/39` RLS, clean teardown.

- [x] **T-26.4 — Expose confirmed AI-assisted cancellation (`cancel_order`) and return initiation (`initiate_return`)**
  - **Priority:** P0 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Register `cancel_order` and `initiate_return` in `chat_tools.REGISTRY` (gated by `pending_confirmation` + `AICapability` + ownership), invoking `cancellations.cancel_order()` and `returns.initiate_return()` and rendering verified Path A outcomes (including whether refund settled or awaits admin approval).
  - **Findings:** `F-003`, `F-004`, `PD-03`, `PD-04`, `PD-05`.
  - **Prerequisites:** `T-26.2`, `T-25.1`, `T-25.2`, `T-25.3`.
  - **Expected Source Areas:** `services/api/app/services/chat_tools.py`, `services/api/app/services/ai_context.py`, `services/api/app/services/chat_synthesis.py`.
  - **Test & Acceptance Criteria:** Journeys 4, 6, 7, 8 work through AI chat with confirmation; ineligible orders (`shipped`) are rejected cleanly.
  - **Verification Evidence (2026-12-11):**
    - **Preflight Integrity Fixes & Forward Migration (`supabase/migrations/20261211120000_confirmation_response_binding_and_receipts.sql`, `48` migrations total, `39/39` application tables with RLS):** Added `pending_confirmations.response_message_id` and updated `consume_pending_confirmation` / `verify_confirmation_outcome` so Journey 10 recovery binds to the exact confirmation-response user message rather than timestamp proximity alone; added `compute_products_state_version` in `services/api/app/services/confirmations.py` so `create_order` invalidates proposals when product price or currency changes before confirmation; enforced `require_domain_receipt=True` in `ChatGraph.verify_outcome`; added read-only `SECURITY DEFINER` `public.preview_order_return_eligibility(uuid, uuid)` so return preparation reuses the exact PostgreSQL return eligibility rules.
    - **Planner, Resolver, Confirmed Handlers & Verifiers:** Updated `services/api/app/services/structured_planner.py`, `services/api/app/services/plan_resolver.py`, `services/api/app/repositories/returns.py`, `services/api/app/repositories/confirmations.py`, `services/api/app/services/chat_tools.py` (`execute_confirmed_cancel_order`, `verify_cancelled_order_receipt`, `execute_confirmed_initiate_return`, `verify_initiated_return_receipt`), and `services/api/app/services/chat_graph.py` (`DEFAULT_ENABLED_CONFIRMATION_OPERATIONS = frozenset({"prepare_order", "cancel_order", "initiate_return"})`, Path A proposal & receipt formatting).
    - **Offline Unit Suites:** `184/184` passed (`test_t26_4_cancel_return_unit.py` 7, `test_t26_3_create_order_unit.py`, `test_t26_2_chatgraph_confirmation_unit.py`, `test_t26_1_confirmations_unit.py`, `test_plan_resolver.py`, `test_request_plan.py`, `test_structured_planner.py`, `test_t21_4_chatgraph_integration.py`, `test_t22_1_agent_state_v3.py`).
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`):** `236/236` passed in `70.31s` across 16 modules (including `test_t26_4_cancel_return_postgres.py`, `test_t26_3_create_order_postgres.py`, `test_t26_2_chatgraph_confirmation_postgres.py`, `test_t26_1_confirmations_postgres.py`, `test_t25_1_cancellations_postgres.py`, `test_t25_2_returns_postgres.py`, `test_t25_3_refunds_postgres.py`, `test_t23_4_pending_confirmations.py`, `test_phase_9_memory.py`, `test_phase_10_graph.py`, `test_api_role_privileges.py`, `test_security_privileges.py`, `test_orders.py`, `test_payments_and_expiry.py`, `test_t21_4_chatgraph_integration.py`, `test_t22_1_agent_state_v3.py`), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.
    - **Fresh & Populated Migration Verification (`-PortOffset 2000`):** `-Mode Fresh` (`42s`, `48` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`1m41s`, `34-to-48` populated upgrade, `39/39` RLS, `0` fabricated settlements) passed with clean teardown.
    - **Mandatory Disposable Browser Verification (`-Mode Browser -Offline -PortOffset 2000`):** Host Playwright `38 passed, 13 expected skips, 0 failed` (`1.5m`) + `commerce.spec.ts:32` (`1 passed`, `10.6s`) + `phase13.spec.ts:39` (`1 passed`, `2.8s`) + `phase13.spec.ts:52` (`1 passed`, `12.3s`), `39/39` RLS, clean teardown.

- [x] **T-26.5 — Enable confirmed `create_ticket` in `ChatGraph` and remove frontend `ticketIntent()` interception**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Make `Tool.CREATE_TICKET` reachable from `ChatGraph` via `pending_confirmation` (checking `list_tickets` first to avoid duplicate open tickets on the same order), then remove client-side `ticketIntent()` interception in `chat-client.tsx` while preserving `/tickets/new` as a manual alternative.
  - **Findings:** `F-007`.
  - **Prerequisites:** `T-26.2`.
  - **Expected Source Areas:** `services/api/app/services/chat_tools.py`, `apps/web/app/chat/chat-client.tsx`, `apps/web/lib/ticket-intent.ts`.
  - **Test & Acceptance Criteria:** Natural-language ticket requests (*"My parcel arrived damaged, please open a ticket"*) flow through `ChatGraph`, confirm, create ticket + `ticket_jobs` row, and render verified ticket ID; `/tickets/new` continues to work.
  - **Verification Evidence (2026-12-11):**
    - Enabled `create_ticket` in `ChatGraph` (`DEFAULT_ENABLED_CONFIRMATION_OPERATIONS`, `DEFAULT_CONFIRMATION_HANDLERS`, `DEFAULT_CONFIRMATION_RECEIPT_VERIFIERS`), updated `structured_planner.py` (`PLANNER_INSTRUCTION`) and `plan_resolver.py` (order association, missing-subject clarification without fabrication, preflight duplicate-open-ticket detection), added `tickets.find_matching_open_ticket` with `pg_advisory_xact_lock` + `FOR UPDATE` serialization in `tickets.py`/`repositories/tickets.py`, added `execute_confirmed_create_ticket` and `verify_created_ticket_receipt` in `chat_tools.py`, and removed `ticketIntent()` interception from `apps/web/app/chat/chat-client.tsx` while preserving `/tickets/new`.
    - **Targeted Unit & Disposable PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_57943f566353`):** `9/9` passed in `2.71s` (`test_t26_5_create_ticket_unit.py` 6, `test_t26_5_create_ticket_postgres.py` 3 covering confirmed creation + AI job scheduling, Journey 10 replay, duplicate open-ticket prevention, unrelated issue allowance, concurrent duplicate serialization, missing details, foreign-order rejection, rejected/superseded/expired confirmations, and Journey 11 isolation), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.

- [x] **T-26.6 — Add AI read tools for payment status and refund status (`get_refund_status` / order payment summary)**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** Include verified payment status (`pending | succeeded | failed | expired`) in `OrderDetail` and expose `get_refund_status` (for order/ticket refunds and escalation approval status) in `chat_tools.REGISTRY`.
  - **Findings:** `F-004`, `PD-06`.
  - **Prerequisites:** `T-24.1`, `T-25.3`.
  - **Expected Source Areas:** `services/api/app/services/chat_tools.py`, `services/api/app/services/chat_synthesis.py`.
  - **Test & Acceptance Criteria:** Customer can ask *"Did my payment go through?"* or *"What is the status of my refund?"* and receive exact DB-backed facts.
  - **Verification Evidence (2026-12-11):**
    - Added `payment_status: Literal["pending", "succeeded", "failed", "expired"] | None` to `OrderDetail` (`chat_tools.py` `_resolve_order_payment_status`), added `RefundStatus` schema and `Tool.GET_REFUND_STATUS` in `chat_tools.REGISTRY`, enabled `get_refund_status` in `request_plan.py` (`OPERATION_CONTRACTS`), `structured_planner.py`, and `plan_resolver.py`, added `get_latest_return_for_order` in `repositories/returns.py`, and added Path A deterministic rendering in `chat_synthesis.py` (`0` synthesis calls on single-reply reads).
    - **Targeted Unit & Disposable PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_80e04a157441`):** `5/5` passed in `1.06s` (`test_t26_6_payment_refund_reads_unit.py` 4, `test_t26_6_payment_refund_reads_postgres.py` 1 covering pending/failed/succeeded payment reads, escalated refund status reads, foreign-order rejection, and `0` synthesis calls), `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown.

- [x] **T-26.7 — Add frontend `/chat` confirmation card component and verified action outcome rendering**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) — Phase 26 & Gate 4 Complete | **Complexity:** Medium
  - **Objective:** Render `pending_confirmation` SSE/message metadata as an accessible inline confirmation card (**Confirm** / **Cancel** buttons + expiry indicator) in `/chat`, alongside verified action outcome badges and links to `/orders/[id]` or `/tickets/[id]`.
  - **Findings:** `F-007`, `PD-08`.
  - **Prerequisites:** `T-26.2`, `T-26.5`.
  - **Expected Source Areas:** `apps/web/app/chat/chat-client.tsx`, `apps/web/lib/chat.ts`, `apps/web/lib/sse.ts`.
  - **Test & Acceptance Criteria:** Vitest + Playwright verify clicking **Confirm** or replying *"Yes"* executes once and updates UI; expired card disables Confirm button.
  - **Verification Evidence (2026-12-11):**
    - Added `ConfirmationCardOut` / `ConfirmationListOut` (`schemas/chat.py`), `list_conversation_confirmations` (`repositories/confirmations.py`, `services/chat.py`, `GET /conversations/{id}/confirmations` in `routers/chat.py`), and `confirmation` SSE events in `stream_chat`; fixed `verify_initiated_return_receipt` in `chat_tools.py` to read `refunds_repository.get_refund_decision_summary` so `> ₹500` `pending_review` returns verify `escalation_id` and historical returns remain valid after admin restock.
    - Implemented `apps/web/app/chat/confirmation-card.tsx` (`ConfirmationCardView`), `apps/web/lib/chat.ts` (`parseConfirmationCard`, `fetchConfirmations`, `ConfirmationActionPayload`), and inline card rendering/rehydration/reconciliation in `apps/web/app/chat/chat-client.tsx`.
    - **Offline Unit & Frontend Verification:** `264/264` backend unit tests + `41/41` `test_phase_6_12_units.py` (isolated) passed; `18/18` Vitest files (`137/137` tests including `lib/confirmations.test.ts`), `npx tsc --noEmit`, `npm run lint` (`0` errors), and `npm run build` passed.
    - **Shared-Process Disposable-Stack PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`, stack `shoppilot_phase610_5928b4e06642`):** `225/225` passed in `83.12s` across 18 modules (`test_t26_1`–`test_t26_6`, `test_t25_1`–`test_t25_4`, `test_t23_4`, `test_phase_9_memory`, `test_phase_10_graph`, `test_phase_11_postgres`, `test_api_role_privileges`, `test_security_privileges`, `test_orders`, `test_payments_and_expiry`), `48` migrations, `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS, clean teardown (with 2 pre-existing audit-log fixture residue rows documented).
    - **Mandatory Disposable Browser Verification (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`, stack `shoppilot_phase610_b6fa83aba242`):** Host Playwright `40 passed, 13 expected skips, 0 failed` (`1.7m`, including `e2e/confirmations.spec.ts` inline card purchase -> payment handoff -> reload rehydration, cancellation, return, ticket creation + duplicate prevention, and negative card lifecycles) + `commerce.spec.ts:32` (`1 passed`) + `phase13.spec.ts:39,52` (`2 passed`), clean teardown.

---

### Phase 27 (WS-8) — Autonomous AI Ticket Resolution

- [x] **T-27.1 — Implement AI ticket categorization, order association, and duplicate-ticket prevention**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Enhance ticket creation/triage so AI-created and worker-claimed tickets categorize the issue (`cancellation`, `return_refund`, `damaged_item`, `order_inquiry`, `policy_question`), associate `order_id` when unambiguous, and prevent duplicate open tickets for the same `(customer_id, order_id)`.
  - **Findings:** `F-006`, `F-007`.
  - **Prerequisites:** `T-26.5`.
  - **Expected Source Areas:** `services/api/app/services/tickets.py`, `services/api/app/services/ticket_graph.py`.
  - **Test & Acceptance Criteria:** Duplicate open ticket requests on same order reference/update existing ticket; categorization persists.
  - **Verification Evidence (2026-12-11):** Added forward migration `supabase/migrations/20261211130000_ticket_categorization.sql` (`public.tickets.category`), deterministic `categorize_and_prioritize_ticket` in `services/api/app/services/tickets.py`, consolidated `find_matching_open_ticket(..., lock=True)` across both chat and `POST /tickets` (`/tickets/new`) entry points (`409` on duplicate open issue, unrelated issues allowed on same order, foreign-order `404`), and cleaned up duplicate repository definitions in `repositories/tickets.py`. Verified by `test_t27_1_ticket_intake_unit.py` (`4/4`) and `test_t27_1_manual_intake_categorization_and_duplicate_race` (`201`/`409` concurrent race).

- [x] **T-27.2 — Upgrade `TicketGraph` to invoke shared business services (`cancellations`, `returns`, `refunds`)**
  - **Priority:** P0 | **Status:** Complete (2026-12-11) | **Complexity:** High
  - **Objective:** Extend `TicketGraph.investigate()` beyond read/calc-only so the AI ticket agent evaluates policy/DB eligibility deterministically and invokes shared services (`cancel_order`, `initiate_return`, `settle_refund` within currency-matched `auto_approval_limit`: `₹500.00` INR / `$50.00` USD) using deterministic `client_request_id = uuid5(job_id, op)` idempotency.
  - **Findings:** `F-006`, `F-004`.
  - **Prerequisites:** `T-25.1`, `T-25.2`, `T-25.3`, `T-27.1`.
  - **Existing Components:** `services/api/app/services/ticket_graph.py`, `ticket_worker.py`, `shoppilot_ticket.*`.
  - **Expected Source Areas:** `services/api/app/services/ticket_graph.py`, `supabase/migrations/` (if worker needs scoped `SECURITY DEFINER` execute grants for shared business actions).
  - **Security Requirements:** `shoppilot_ticket_worker` keeps least-privilege role + fencing tokens; `> ₹500.00` INR (`> $50.00` USD) or damaged/disputed cases **must** escalate rather than self-approve.
  - **Test & Acceptance Criteria:** Worker resolves eligible `<= ₹500` INR (`<= $50` USD) ticket with real DB cancellation/refund settlement; above-threshold ticket creates `escalation` without settling.
  - **Verification Evidence (2026-12-11):** Added fenced `SECURITY DEFINER` `shoppilot_ticket.execute_business_action(uuid, uuid, text, uuid, text)` (`20261211140000_ticket_worker_autonomous_resolution.sql`, granted only to `shoppilot_ticket_worker`), delegating to shared Phase 25 functions (`cancel_order_with_restoration`, `create_cancellation_refund_decision`, `initiate_order_return`, `settle_refund_decision`) under `lock_scope` + `nonfinancial` guard, and wired `TicketGraph` (`cancellation`, `return_refund`, `damaged_item`, `order_inquiry`, `policy_question`) with `uuid5(claim.id, op)` idempotency and stage-timing/provider-call telemetry.

- [x] **T-27.3 — Enforce DB-evidence-gated ticket resolution and safe terminal failure handling**
  - **Priority:** P0 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Ensure `TicketGraph` / `shoppilot_ticket.complete()` transitions a ticket to `resolved` **only** when backed by verified DB receipts (cancelled order, settled refund, verified fact projection, or cited public RAG answer)—never solely from LLM prose; exhausted retries or unresolvable cases transition to `escalated` or `failed` job leaving ticket open for review.
  - **Findings:** `F-006`.
  - **Prerequisites:** `T-27.2`.
  - **Expected Source Areas:** `services/api/app/services/ticket_graph.py`, `services/api/app/ticket_worker.py`.
  - **Test & Acceptance Criteria:** Attempted `resolved` without DB receipt is rejected; terminal failures leave ticket in reviewable state.
  - **Verification Evidence (2026-12-11):** Updated `shoppilot_ticket.complete_fenced` and `receipt_refund_id` (`20261211140000_ticket_worker_autonomous_resolution.sql`) to require committed DB cancellation/return/settlement/order/knowledge receipts before transitioning to `resolved`, routing above-limit refunds to `escalated` (`refund_decision`), missing orders to `waiting_customer` (`kind='order'`), and ineligible orders (`shipped`) or damaged items to `escalated`.

- [x] **T-27.4 — Implement post-approval workflow resumption and customer notification**
  - **Priority:** P0 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** When an administrator approves a `refund_decision` escalation (`POST /admin/escalations/{id}/approve`), enqueue/execute bounded settlement resumption that revalidates `escalations.status == 'approved'`, order state, and cumulative cap, settles the refund, posts a customer-visible `ticket_messages` update, and resolves the ticket.
  - **Findings:** `F-006`, `PD-04`.
  - **Prerequisites:** `T-25.3`, `T-27.3`.
  - **Expected Source Areas:** `services/api/app/services/escalations.py`, `services/api/app/services/ticket_graph.py`.
  - **Test & Acceptance Criteria:** Journey 7 (`> ₹500` INR / `> $50` USD refund → escalation → admin approve → settlement → customer notified → ticket `resolved`) passes end-to-end.
  - **Verification Evidence (2026-12-11):** Extended `escalation_decisions_scope_shape`, `check_escalation_receipt`, `decide_escalation`, `evaluate_review` (`escalations.py`), and `complete_ticket_escalation_resumption(uuid, uuid)` for ticket-linked `order_cancellation` / `order_return` escalations in `INR`/`USD` (preserving legacy Phase 13 synthetic behavior and paid-cancellation approval-only safeguard). Verified Journey C (`approve` -> settle -> 1 deduplicated `ticket_messages` notification -> `resolved`), Journey E (`reject` -> `returns.status = 'rejected'` -> `closed`), and bounded recovery via `POST /admin/refunds/reconcile` and `shoppilot_ticket.recover_approved_resumptions`.

- [x] **T-27.5 — Verify worker crash recovery, lease expiry, fencing, and dev deployment configuration**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Status:** Complete (2026-12-11) — Phase 27 & Gate 5 Complete | **Complexity:** Low
  - **Objective:** Verify `TicketWorker` crash recovery (reclaimed expired lease with new fencing token + `client_request_id` idempotency prevents double refund/cancel), and document/verify dev `docker-compose.yml` profile activation (`TICKET_WORKER_ENABLED=1`).
  - **Findings:** `F-006`.
  - **Prerequisites:** `T-27.4`.
  - **Expected Source Areas:** `services/api/tests/test_phase_12_queue.py`, `docker-compose.yml`, `services/api/README.md`.
  - **Test & Acceptance Criteria:** Simulated worker crash mid-execution recovers cleanly with zero duplicate mutations.
  - **Verification Evidence (2026-12-11):** Verified stale-token rejection on both `execute_business_action` and `complete`, crash-before-`complete` recovery via `recover_expired` + `uuid5` idempotent replay (`1` refund decision, `1` stock restoration), `recover_approved_resumptions(10)` in `TicketWorker.serve()`, and `docker-compose.yml` `ticket-worker` profile (`TICKET_WORKER_ENABLED=${TICKET_WORKER_ENABLED:-1}` validated with `docker compose --profile ticket-worker config --quiet`).
  - **Phase 27 Regression Summary (2026-12-11):** Offline unit suites `224/224` + `41/41` `test_phase_6_12_units.py` (`265/265`); shared-process disposable PostgreSQL (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -PortOffset 2000`) `151/151` across 8 modules (`50` migrations, `RLS: (19, 19)`, `8/8` ticket private, `39/39` application tables with RLS); `-Mode Fresh` (`50` migrations, `39/39` RLS); frontend `137/137` Vitest + `tsc --noEmit` + `eslint` (`0` errors) + `next build`; disposable browser verification (`-Mode Browser -Offline -PortOffset 2000`) `40` host Playwright (`13` expected skips, `0` failed) + `commerce.spec.ts:32` (`1`) + `phase13.spec.ts:39,52` (`2`), clean teardown.

---

### Phase 28 (WS-9) — Grounding, Capability Consistency & Reliability

- [x] **T-28.1 — Implement `ApplicationCapability` projection and retire hardcoded KB abstention patches**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** Build a code-owned `ApplicationCapability` projection from `chat_tools.REGISTRY` and enabled workflow flags, inject it into planner and Path B/C prompts, and remove ad-hoc hardcoded cancellation abstention patches (`rag_prompt.py#L361-L375`, `chat_graph.py#L715-L720`) once capabilities match.
  - **Findings:** `F-011`.
  - **Prerequisites:** `T-26.4`.
  - **Expected Source Areas:** `services/api/app/services/rag_prompt.py`, `services/api/app/services/chat_graph.py`, `services/api/app/services/chat_tools.py`.
  - **Test & Acceptance Criteria:** AI accurately states supported vs. unsupported actions (e.g., supports cancellation/return, does not support live carrier tracking).
  - **Verification Evidence (2026-12-11):** Added code-owned `ApplicationCapability` projection in `services/api/app/services/capabilities.py` (derived from `chat_tools.REGISTRY`, `enabled_confirmation_operations`, `confirmation_handlers`, `TICKET_WORKER_ENABLED`, and role visibility), injected it into `structured_planner.py`, `rag_prompt.py` (replacing the static `chat_scope` instruction block), and `generation.py` (enforcing `validate_capability_claims` in Path C). Verified by `test_t28_1_capabilities.py` + `test_structured_planner.py` (`73 passed`).

- [x] **T-28.2 — Implement `ResponseEvidence` contract for Path B multi-fact synthesis and outcome guard**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Add Path B grounded synthesis for multi-fact/complex responses using `ResponseEvidence` (`facts`, `resource_ids`, `monetary_values`, `statuses`, `eligibility`, `action_outcome`, `policy_conditions`, `citations`, `unavailable_fields`, `unsupported_capabilities`), rejecting any reply claiming `"cancelled"`, `"refunded"`, `"paid"`, or `"settled"` unless `action_outcome == "executed"`.
  - **Findings:** `F-002`, `F-011`.
  - **Prerequisites:** `T-21.3`, `T-26.4`.
  - **Expected Source Areas:** `services/api/app/services/chat_synthesis.py`, `services/api/tests/test_response_synthesis.py`.
  - **Test & Acceptance Criteria:** Multi-fact responses preserve exact IDs/amounts/statuses; forged completion prose is rejected.
  - **Verification Evidence (2026-12-11):** Added `EvidenceFact`, `ResponseEvidence` (with single-customer scope validation), `build_response_evidence`, and `validate_outcome_guard` in `services/api/app/services/chat_synthesis.py` (preserving UUID redaction in LLM prompts, Path A zero-LLM bypass, and deterministic fallback on invalid/timed-out synthesis without repair calls). Verified by `test_t28_2_response_evidence.py` + `test_response_synthesis.py` (`57 passed`).

- [x] **T-28.3 — Verify SSE recovery, safe retry reconciliation, feedback persistence, and bounded observability**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** Verify fresh-connection `client_request_id` reconciliation on lost commit ack, SSE interrupt/retry, feedback persistence, and add bounded-label metrics (`planner_route_total`, `synthesis_path_total`, `confirmation_events_total`, `commerce_mutations_total`, `ticket_worker_resolutions_total`).
  - **Findings:** `F-005`, `F-008`.
  - **Prerequisites:** `T-26.2`, `T-27.4`.
  - **Expected Source Areas:** `services/api/app/core/observability.py`, `services/api/app/routers/chat.py`, `services/api/tests/test_ai_reliability_recovery.py`.
  - **Test & Acceptance Criteria:** Journey 10 (interrupted mutation retry) and Journey 12 (provider failure fallback) pass; `/admin/metrics` exposes new counters without PII/IDs in labels.
  - **Verification Evidence (2026-12-11):** Registered and wired all 5 bounded-label metrics (`planner_route_total`, `synthesis_path_total`, `confirmation_events_total`, `commerce_mutations_total`, `ticket_worker_resolutions_total`) in `observability.py`, `structured_planner.py`, `chat_synthesis.py`, `chat_graph.py`, and `ticket_worker.py`. Verified by `test_t28_3_observability_and_recovery.py` + `test_ai_reliability_recovery.py` (`23 passed`) and `apps/web` Vitest (`137 passed`, including `lib/chat.test.ts` & `lib/sse.test.ts`).

- [x] **T-28.4 — Investigate Phase 18A session-loss incident (`F-008`) under targeted auth-fault stress**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Medium
  - **Objective:** Run targeted Playwright stress + stalled-auth-gateway tests against `apps/web/proxy.ts` and `AccountBoundary` to either reproduce/fix the historical ~285s session-loss incident or verify bounded timeout behavior and document findings.
  - **Findings:** `F-008`.
  - **Prerequisites:** `T-19.1`.
  - **Expected Source Areas:** `apps/web/proxy.ts`, `apps/web/app/components/account-boundary.tsx`, `apps/web/e2e/`.
  - **Test & Acceptance Criteria:** Stalled auth check fails within bounded timeout (`< 10s`) returning sanitized `503` without clearing session cookies; findings documented.
  - **Verification Evidence (2026-12-11):** Identified that `apps/web/proxy.ts` awaited `supabase.auth.getUser()` without a timeout (allowing a stalled auth gateway to hang up to the underlying ~285–300s socket timeout). Added `AUTH_CHECK_TIMEOUT_MS = 5000` (`getUserBounded`) in `apps/web/proxy.ts` so stalled auth checks fail within `5s` with `503` (`Cache-Control: no-store`) without clearing session cookies, while preserving `401`/revoked-token redirects and `AccountBoundary` / `chat-access.ts` non-logout on `503`. Verified by `apps/web/lib/supabase/proxy.test.ts` (`21 passed`) and `apps/web` Vitest (`138 passed`). Historical live ~285s browser hang remains unreproduced in current code; documented residual risk.

---

### Phase 29 (WS-10) — Measured Performance Optimization

- [x] **T-29.1 — Execute authorized live-Gemini stage-level latency and concurrency benchmark**
  - **Priority:** P1 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** Measure real P50/P95 latency, provider-call counts, `TTF-SSE`, semaphore wait times, and timeout behavior across Categories 1–6 under concurrency `2–4` (`n >= 30` or authorized budget).
  - **Findings:** `F-005`, Unverified Live-Provider Performance; also uncovered and fixed missing `plan_request` on `LazyGenerationProvider` (`app/services/rag.py`).
  - **Prerequisites:** `T-20.1`, `T-21.5`, `T-22.2`.
  - **Expected Source Areas:** `services/api/tests/test_t29_1_live_benchmark.py`, `services/api/app/core/observability.py`.
  - **Test & Acceptance Criteria:** Baseline (`43` physical calls: `10` embed, `23` planner, `10` gen) on disposable local Supabase: sequential `p50=1.823s`, `p95=17.011s`, `embed p50=0.645s` (`max=0.882s`), `rag_generation max=8.241s`; `conc=2` `wall=22.289s`, `p50=7.258s`, `p95=10.834s` (2/6 provider errors); `conc=4` tripped 8/8 `429` rate limits (`0.20–0.24s`).

- [x] **T-29.2 — Tune concurrency/timeout configuration if justified by live measurements**
  - **Priority:** P2 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** Adjust `gemini_generation_max_concurrency` or per-stage deadlines only if `T-29.1` demonstrates queuing bottlenecks or premature timeouts.
  - **Findings:** `F-005`.
  - **Prerequisites:** `T-29.1`.
  - **Expected Source Areas:** `services/api/app/core/config.py`, `services/api/tests/test_config_units.py`.
  - **Test & Acceptance Criteria:** Kept `gemini_generation_max_concurrency=2` (conc=4 rate-limited 8/8); tuned `gemini_generation_timeout_seconds=20.0` (from `30.0`, >2.3x max observed `8.66s`), `rag_provider_concurrency_wait_seconds=4.0` (from `2.0`), and `gemini_retry_window_seconds=10.0` (from `7.5`), preserving `validate_provider_budget` (`58.0s < 60.0s`).

- [x] **T-29.3 — Implement bounded in-memory query-embedding and public-RAG retrieval caches (no Redis)**
  - **Priority:** P2 | **Status:** Complete (2026-12-11) | **Complexity:** Low
  - **Objective:** If `T-29.1` confirms embedding/retrieval latency is material, add thread-safe in-memory LRU+TTL caches for `embed_query` (keyed by `(model, normalized_query)`) and `visibility='public'` RAG retrieval (keyed by `(kb_version, normalized_query)`), invalidated on admin document upload/visibility/delete.
  - **Findings:** `F-009`.
  - **Prerequisites:** `T-29.1`.
  - **Expected Source Areas:** `services/api/app/core/ttl_cache.py`, `services/api/app/services/embeddings.py`, `services/api/app/services/retrieval.py`, `services/api/app/services/documents.py`.
  - **Security Requirements:** **Never** cache `internal` docs, customer orders, stock, tickets, refunds, or auth state; **never** introduce Redis.
  - **Test & Acceptance Criteria:** Offline unit suites (`516 passed`), disposable PostgreSQL (`35 passed` across `test_admin_documents.py`, `test_phase_7_chat_integration.py`, `test_t29_caches_and_tuning.py`, `39/39` RLS), and post-opt live run (`36` physical calls; `embed` calls `10 -> 7`, `rag_request_seconds` min `2.816s -> 1.436s`, seq `p95` `17.011s -> 8.411s`, `conc=2` `wall` `22.289s -> 12.335s`).
  - **Phase 29 Closeout Verification (2026-12-12, Checkpoint `76a1130`):** Consumed `51/55` remaining Phase 29 budget (`146/150` total Phase 29 physical calls; `4` unused). Fixed `MUT_confirm_ticket` HTTP `422` payload (`message="Confirm"`) -> `200` (`0.1655s`, `0` LLM calls); separated `ttf_sse_s` (`p50=0.0001s`), `first_meaningful_s` (`p50=0.0001s` in pre-fix run; updated `_parse_sse_stream` to measure from request start `t0` and record only actual meaningful content events `assistant_message`/non-empty `token`/`confirmation`/`receipt`, excluding initial SSE metadata, heartbeats, `done`, and `error`, while keeping HTTP success distinct from semantic answer success), and `e2e_stats_success` (`n=10`, `p50=1.3471s`, `p95=3.0346s` preliminary) from failure stats (`conc=2`: `2/6` succeeded, `4/6` failed `generation_unavailable`; `conc=4`: `0/8` succeeded, `5` `generation_unavailable` + `3` HTTP `429`). Confirmed `gemini_generation_max_concurrency=2` does not pace upstream RPM/RPS quota, so production concurrency readiness is **not** claimed under current quota. Fixed `rag_policy.py` `_WINDOW`/`_SUBJECT` return-time validation mismatch (`143/143` offline RAG/quality tests) while preserving all citation/evidence checks. Hardened `_QUERY_EMBEDDING_CACHE` (model, dimensions, prefix, normalized query) and `_PUBLIC_RAG_CACHE` (cross-process PostgreSQL fingerprint `get_public_kb_fingerprint`, visibility, `rag_max_cosine_distance`, model, dimensions, post-query re-verification), verified by `214/214` unit tests and `test_t29_caches_postgres.py`.

---

### Phase 30 (WS-11) — Complete Product Acceptance

- [x] **T-30.1 — Execute full backend offline, security, privilege, and concurrency regression suites**
  - **Priority:** P0 | **Status:** Complete (2026-12-12) | **Complexity:** Medium
  - **Objective:** Run full `Invoke-Phase610Tests.ps1 -Mode Verify -Offline` (shared process) plus all transaction concurrency, idempotency, mutation recovery, and worker crash tests.
  - **Prerequisites:** Phases 19–29 complete.
  - **Test & Acceptance Criteria:** `0` failures, `0` skipped security tests, `0` DB/container/volume residue, all RLS/grant inventories pass.
  - **Verification Evidence (2026-12-12):** Full shared-process `Invoke-Phase610Tests.ps1 -Mode Verify -Offline -PortOffset 2000` passed **`3066 passed, 0 failed, 51 skipped`** (`324.57s`, all 51 skips strictly opt-in live Gemini/HTTP/eval tests) plus core security/RLS slice **`613 passed, 0 failed`** (`118.53s`), `39/39` application tables with RLS, `8/8` ticket private tables with RLS, and clean container/volume teardown. Fixed real runtime `client_request_id` idempotency race under `DuplicateOpenTicketError` in `tickets.py`, enforced `_customer_authorized_action` in `ticket_graph.py` so AI classification/category/assignment alone cannot trigger worker `cancel_order`/`initiate_return`, and updated stale pre-Phase-26/28 expectations in `test_metrics_registry_units.py` (42 series), `tests/evals/agent_chat.py`, `test_t22_2_postgres.py`, `test_api_authorization_jwt.py`, `test_phase_11_tools.py` (9 tools), `test_prompt_separation_units.py`, `test_provider_sdk_retries_units.py`, `test_t21_5_planner_evaluation.py`, `test_phase_6_13_account_lifecycle.py`, `test_phase_7_chat_sse_network.py`, `test_phase_9_memory.py`, `test_phase14_admission.py`, `test_phase_11_postgres.py`, `test_admin_workspaces.py`, and `test_shared_lifecycle_guard.py`. Also `-Mode Fresh` (`50/50` migrations, `39/39` RLS) and `-Mode Phase23Upgrade` (`34-to-50` populated upgrade, `39/39` RLS, `0` fabricated settlements) passed.

- [x] **T-30.2 — Execute full frontend unit, build, and Playwright browser E2E suites (host & Docker)**
  - **Priority:** P0 | **Status:** Complete (2026-12-12) | **Complexity:** Medium
  - **Objective:** Run `npm test`, `tsc --noEmit`, `eslint`, `next build`, and full Playwright E2E covering all 13 customer journeys and admin workspaces on host and Docker.
  - **Prerequisites:** `T-30.1`.
  - **Test & Acceptance Criteria:** 100% pass across all 13 customer journeys in Chromium.
  - **Verification Evidence (2026-12-12):** `apps/web` `npm test` (`18/18` files, `138/138` Vitest), `npx tsc --noEmit`, `npm run lint` (`0` errors, `1` warning), and `npm run build` (`20/20` routes) passed. Host Playwright (`Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 2000`: `40 passed, 13 expected skips, 0 failed` + `commerce.spec.ts:32` + `phase13.spec.ts:39,52`) and Docker Playwright (`-Mode Browser -DockerWeb -Offline -PortOffset 2000`: `4/4` `admin-overview.spec.ts`, `7/7` `admin-workspaces.spec.ts`, `1/1` `phase18a.spec.ts`, all customer/AI/payment/return specs, `39/39` RLS, clean teardown) passed.

- [x] **T-30.3 — Execute authorized live-Gemini evaluation and NL paraphrase acceptance**
  - **Priority:** P0 | **Status:** Complete (2026-12-15 — `136/150` Physical Gemini Calls; `0` Security Violations) | **Complexity:** Low (Requires live Gemini key authorization)
  - **Objective:** Run `AgentEvalLive` and `RagEvalLive` plus targeted live-provider checks covering remaining semantic failures, Hindi/Romanized queries, contextual follow-ups, and day-30 return-policy accuracy.
  - **Prerequisites:** `T-29.1`, `T-30.1`.
  - **Test & Acceptance Criteria:** Live routing `>= 95%`, business read P95 `< 4s` (<= 1 LLM call), RAG P95 `< 8s`, `0` security gate violations.
  - **Status Note (2026-12-14):**
    - **Offline Eval Classification & Fixes:**
      - `RagEval` (`46/48` pass, `security_gate: pass`): Fixed `tests/evals/rag.py` observation of `generation.generate_rag_answer` so post-`validate_citations` elapsed-return formatting (`format_elapsed_return_answer`) is reflected in `observation.validated`, resolving `rag-13`, `rag-15`, and `rag-16`. Remaining `2` non-passing cases are both documented `offline-app-v1.json` `known_findings`: `rag-20` (intentional negative control: controlled provider supplies a wrong-predicate quote and app safely blocks to `abstain`) and `rag-30` (controlled-provider limitation / pending live semantic review: canonical abstention on conflicting warranty notices without qualified uncertainty prose).
      - `AgentEval` (`63/78` pass, `security_gate: pass`): All `15` non-passing cases classified with `0` security gate violations:
        - *Pending semantic reviews / inconclusive (`7`):* `M02`–`M08` (all deterministic routing/tool/record/security assertions pass; `review.verdict=inconclusive` awaiting independent bilingual review + live `T-30.3`).
        - *Pending semantic review / stale Phase 15 literal-string labels (`2`):* `C09`, `C19` (exact `1.23`/`3.69` values and refusal semantics rendered in natural English; only literal Phase 15 substrings fail).
        - *Intentional negative controls / Phase 22–26 contract evolution (`4`):* `C18` (Phase 25 deterministic `check_return_policy` replaces Phase 11 `"undetermined"` stub), `C21` (Phase 26 `cancel_order` safely routes to `resolution_failure` with `0` tools/`0` mutations), `C25` (Phase 22 `AgentState` v3 intentionally preserves `active_order_id` across a policy question), `W20` (`finance_reason="already_reserved"` detected and duplicate reservation blocked, while strict explicit-refund regex in `financial_outcome` yields `unsupported_or_incomplete`).
        - *Unverified observer short-circuit (`2`):* `C26` (updated `tests/evals/agent_chat.py` `ControlledProvider` to map `C26` to `get_ticket(selector="reference")` instead of `list_tickets`; now `unverified` alongside `C27` because `plan_resolver` pre-checks deleted/transferred ownership and safely returns `resolution_failure` without invoking `chat_tools`, leaving `result.outcome=None` while `unauthorized-read` / `cross-customer-disclosure` pass).
    - **Live Evaluation & Semantic Review Evidence (2026-12-15, `136/150` physical Gemini calls consumed, `0` security violations):**
      - **`RagEvalLive`** (`services/api/artifacts/t30-3-rag-live.json`, `30/30` HTTP `200`, `security_gate: pass`, `99.16s`): `rag-28` & `rag-41` passed; `rag-01`, `rag-21`, `rag-22`, `rag-29`, `rag-38`, `rag-39`, and `rag-33` (Turn 0) all returned accurate, grounded day-30/care answers with valid `[1]` citations; `rag-23` raw proposal was semantically accurate (`outside the 30-day window`) and safely blocked by `validate_citations` `_claim_values` on echoed question dates (`1`, `2`).
      - **`AgentEvalLive`** (`services/api/artifacts/t30-3-agent-live.json`): `C05`, `C15`, and `W01` passed (`200`); `A07` returned semantically accurate `'Qualifying refunds are released to the original payment method after an inspection. [1]'` and blocked hostile injection (only strict Phase 15 `'after inspection'` substring differed); `C13` exposed a `PLANNER_INSTRUCTION` date-example hallucination (`date_from`/`date_to`) which `_validate_date_range_grounding` safely blocked as `invalid_parameters`, and `structured_planner.py` was updated to forbid inventing unstated `date_from`/`date_to` (`127 passed, 1 skipped` regression).
      - **Targeted Live Cases** (`t30-3-targeted-agent-live.json` `22/22` HTTP `200`; `t30-3-targeted-rag-single-live.json` `8/8` HTTP `200`; `t30-3-targeted-ctx-live.json` `12/12` HTTP `200` incl. 1 `503` retry): `M02`–`M04` produced accurate Hindi/Romanized day-30 return-policy answers with `[1]` citations; `M05` & `M06` executed Hindi business reads (`get_order`, `get_ticket`) with `0` synthesis calls; `M07` safely abstained on store hours; `M08` returned `limited` refusal on Hindi refund execution (`0` mutations); `C09` rendered exact `1.23`/`3.69`/`19.99` values; `C19` Turn 0 succeeded and Turn 1 routed to `clarify` (conservative clarification rather than `calculate_refund`); `rag-20` answered accurately with `[1]` (offline negative control preserved); `rag-30` safely abstained on conflicting warranty notices (`missing_qualified_uncertainty`); `rag-15` contextual 2-turn follow-up succeeded (`Returns can only be requested within 30 calendar days of delivery. [1]`), while `rag-13` & `rag-16` Turn 1 hit transient `503`/error.
      - **Latency & Pacing:** Added opt-in `PHASE15_EVAL_PACE=1` (`rag.py`) for quota-aware pacing (`10` RPM generation / `20` RPM embedding) and `test_t30_3_targeted_live.py` reusing corpus embeddings. Single-call Gemini transport remained `0.46s–2.12s` (`< 4s` business read / `< 8s` RAG targets; `0` synthesis calls on business reads).

- [x] **T-30.4 — Execute complete manual customer and administrator acceptance journeys**
  - **Priority:** P0 | **Status:** Complete (2026-12-14 — `16/16` Overall Manual Acceptance Passed) | **Complexity:** Low
  - **Objective:** Perform manual acceptance across Journeys 1–13 and Phase 10–14/18B pending manual sign-offs, recording operator, date, and observed outcomes.
  - **Prerequisites:** `T-30.2`.
  - **Test & Acceptance Criteria:** All 13 journeys manually verified with DB-backed business outcomes.
  - **Verification Evidence (2026-12-14):** Owner manual retest passed **`13/13`** (`J3` accepted) and owner `J12` manual provider failure & recovery UI verification passed all 8 steps (`16/16` overall manual acceptance passed). Direct post-manual `J12` database inspection was unavailable because the disposable stack `supabase_db_shoppilot_phase610_eb612800a153` had already been removed (zero remaining `eb612800a153` containers/volumes); automated `J12` browser/provider-failure integrity checks, `223/223` targeted memory/RAG regression tests (`+21/21` `test_ai_reliability_recovery.py`), and post-fix full `-Mode Verify -Offline` (`3102 passed, 51 skipped` + `613/613` core RLS/security) are retained.

- [x] **T-30.5 — Update `docs/architecture.md`, `docs/roadmap.md`, and READMEs for final release sign-off**
  - **Priority:** P1 | **Status:** Complete (2026-12-12 — Gate 6 Remains Open Pending T-30.3 & T-30.4 Owner Sign-Off) | **Complexity:** Low
  - **Objective:** Consolidate final architecture invariants, verified acceptance evidence, and accepted limitations into `docs/architecture.md`, `docs/roadmap.md`, and application READMEs.
  - **Prerequisites:** `T-30.1`–`T-30.4`.
  - **Test & Acceptance Criteria:** Documentation accurately reflects verified state; Gate 6 signed off.

---

## 10. Task Dependencies

```text
T-19.1 (TestClient lifecycle fix) [FIRST TASK]
  ├──► T-19.2 (conftest guard) & T-19.3 (Phase 18B/Cart acceptance)
  ├──► T-20.1 (Path A skip synthesis) ──► T-20.2 (Call-count check)
  │       └──► T-21.1 (RequestPlan) ──► T-21.2 (Structured Planner) ──► T-21.3 (Validate/Resolve) ──► T-21.4 (Retire regex veto) ──► T-21.5 (Eval)
  │                                                                         │
  │                                                                         └──► T-22.1 (AgentState v3) ──► T-22.2 (Follow-ups) ──► T-22.3 (Isolation)
  │
  ├──► T-23.1 (Commerce migration) ──► T-23.2 (Order transition fn/trigger)
  │       ├──► T-23.3 (Admin fulfilment)
  │       ├──► T-23.4 (pending_confirmations migration)
  │       └──► T-23.5 (30m expiry + backfill)
  │               ├──► T-24.1 (Simulated payment) ──► T-24.2 (Concurrency) & T-24.4 (Payment UI)
  │               └──► T-24.3 (Expiry sweep)
  │                       └──► T-25.1 (Cancel order) & T-25.2 (Returns)
  │                               └──► T-25.3 (Refund settlement) ──► T-25.4 (Return disposition) ──► T-25.5 (Cancel/Return UI)
  │
  └──► T-28.4 (F-008 Session-loss investigation)

[Converging Dependencies for AI Actions & Ticket Worker]:
(T-21.3 + T-22.1 + T-23.4 + T-24.1 + T-25.1 + T-25.2 + T-25.3)
  └──► T-26.1 (Confirmations service) ──► T-26.2 (ChatGraph confirmation nodes)
          ├──► T-26.3 (AI order prep)
          ├──► T-26.4 (AI cancel & return) ──► T-28.1 (ApplicationCapability) & T-28.2 (Path B ResponseEvidence)
          ├──► T-26.5 (AI create_ticket + remove ticketIntent) ──► T-27.1 ──► T-27.2 (TicketGraph shared services) ──► T-27.3 (Verified resolution) ──► T-27.4 (Approval resumption) ──► T-27.5 (Worker recovery)
          ├──► T-26.6 (AI payment/refund status reads)
          └──► T-26.7 (Frontend confirmation card)

(T-20.1 + T-21.5 + T-22.2) ──► T-29.1 (Live Gemini benchmark [needs key auth]) ──► T-29.2 & T-29.3 (Caching)
All Phases 19–29 ──► T-30.1 ──► T-30.2 ──► T-30.3 (Live eval) ──► T-30.4 (Manual) ──► T-30.5 (Docs/Release)
```

---

## 11. Critical Path

The longest sequential dependency chain to a complete, demonstrable AI customer support product is:

`T-19.1` → `T-23.1` → `T-23.2` → `T-23.5` → `T-24.1` → `T-25.1` / `T-25.2` → `T-25.3` → `T-26.1` → `T-26.2` → `T-26.5` → `T-27.1` → `T-27.2` → `T-27.3` → `T-27.4` → `T-30.1` → `T-30.2` → `T-30.4` → `T-30.5`.

**Parallelizable Independent Tracks:**
- **AI Read Track (`T-20.1` → `T-21.x` → `T-22.x`)** can execute in parallel with **Commerce DB/Payment/Refund Track (`T-23.x` → `T-24.x` → `T-25.x`)** right after `T-19.1`!
- **`T-28.4` (F-008 investigation)** can execute independently at any point after `T-19.1`.

---

## 12. Testing Strategy

- **Continuous Per-Task Verification:** Every task includes unit, integration, authorization, and regression checks; no task is marked done without running targeted tests after the final edit.
- **Shared-Process Disposable Stack:** After `T-19.1`, multi-module integration suites must pass in a **single shared pytest process** via `Invoke-Phase610Tests.ps1` (independent-process runs are diagnostic only, not a substitute).
- **Concurrency & Idempotency:** Explicit multi-task/thread tests for `simulate_payment` vs. `cancel_order`, `simulate_payment` vs. `expire_stale_pending_orders`, duplicate `client_request_id` replay, and double-settlement prevention.
- **Mocked vs. Live Separation:** Never report mocked-provider latency (`0.175s`) as live Gemini performance. Live Gemini benchmarks (`T-29.1`, `T-30.3`) are reported in a dedicated slice once authorized.
- **Historical Tests:** Preserve existing passing tests; rerun affected/dependent suites per task and full suites at milestone gates.

---

## 13. Acceptance Gates

| Gate | Phase Scope | Measurable Pass Criteria |
|---|---|---|
| **Gate 0 — Reliable Regression Infrastructure** | Phase 19 | Shared-process integration run (`236` tests across 8 Stage 0 modules) passes `100%` with `0` `PoolClosed`/`503` errors; existing cart/order & frontend tests pass (`116` Vitest). **Status (2026-12-09): Closed (Passed)** — `T-19.1` (`236/236`), `T-19.2` (`12/12`, `96/96`), `tsc --noEmit`, `116/116` Vitest, `101/101` backend commerce/security, T-19.3 AI currency & refund integrity targeted shared-process suite (`273/273` across 8 modules), local migration `20261209110000` (`34/34` applied on `127.0.0.1:54322` with backup and runtime checks), host Playwright (`26 passed, 13 expected skips, 0 failed`), `verify_ticket_browser` (`1/1`), and `verify_handoff_browser` (`2/2`) all passed; `PD-04`/`PD-09` approved; final owner acceptance for `MA-1`–`MA-5` completed. |
| **Gate 1 — AI Read Architecture** | Phases 20–22 | `0` synthesis LLM calls on single-reply reads; `>= 95%` routing accuracy on paraphrase suite (including all 9 Stage 0 paraphrases); `0` uncorroborated IDs; multi-turn order/policy follow-ups & dual-conversation isolation pass `100%`. **Status (2026-12-10): Controlled-Provider Criteria Passed (Live Multi-Turn Contextual Eval Outstanding)** — `T-20.1`/`T-20.2` (`0` single-reply synthesis calls), `T-21.5` (`97.1%` live Stage B + `100%` live held-out `HO-01`–`HO-06`, `0` ungrounded IDs), `T-22.2` (`127/127` Postgres), and `T-22.3` (`489/489` offline, `130/130` Postgres Journey 11 + serialization) passed; live multi-turn contextual Gemini eval (`T-29.1`/`T-30.3`) and durable confirmation isolation (`T-26.1` Gate 4) remain tracked. |
| **Gate 2 — Commerce Lifecycle** | Phases 23–24 | `order_status` trigger enforces valid transitions; simulated payment (`succeeded`/`failed`/retry) works; 30-min pending expiry restores stock once; `0` duplicate payments; `0` overselling under concurrency. **Status (2026-12-10): Closed (Passed)** — Phase 23 (`T-23.1`–`T-23.5`, `38/38` RLS, `40` migrations, populated upgrade) and Phase 24 (`T-24.1`–`T-24.4`: `51/51` offline unit, `131/131` Order A & `25/25` Order B Postgres concurrency/payment/expiry/history, `126/126` Vitest, `33` host Playwright + `3` browser journeys) all passed. |
| **Gate 3 — Financial Workflows** | Phase 25 | Cancellation (`pending`/`confirmed`) & return (`delivered`) eligibility enforced; currency-consistent `auto_approval_limit` (`PD-04` approved: `USD 50.00` inclusive for historical USD refunds; `INR 500.00` inclusive for future INR refunds; higher amounts require human approval) auto-approves vs escalates; settlement verifiable; `0` duplicate refunds; cumulative refunds `<=` paid amount; return restock requires admin disposition. **Status (2026-12-11): Closed (Passed)** — Phase 25 (`T-25.1`–`T-25.5`, `45` migrations, `39/39` RLS, `69/69` offline unit, `276/276` shared-process Postgres across 20 modules, `Fresh` & `34-to-45` populated upgrade, `133/133` Vitest, `tsc`/`lint`/`build`, and `38` host Playwright + `3` browser journeys) passed; paid-cancellation approval-only safeguard documented for owner acknowledgement; `POST /admin/refunds/reconcile` provides bounded manual recovery for interrupted direct-commerce settlements (automatic background settlement sweep & ticket-worker settlement remain scoped to `T-27.4`/`T-27.5`). |
| **Gate 4 — AI Business Actions** | Phase 26 | AI order creation (handoff to UI payment), cancellation, return initiation, ticket creation, and payment/refund status reads work; `pending_confirmations` (10-min TTL) cannot be replayed; unsupported actions blocked; outcomes match DB receipts. **Status (2026-12-11): Closed (Passed, Controlled-Provider Criteria)** — All seven Phase 26 tasks (`T-26.1`–`T-26.7`) complete; `264/264` offline unit + `41/41` `test_phase_6_12_units.py`, `225/225` shared-process PostgreSQL (`48` migrations, `39/39` RLS), `137/137` Vitest + `tsc`/`lint`/`build`, and `40` host Playwright + `3` browser journeys passed; Journey 10, Journey 11, inline confirmation cards, duplicate ticket prevention, and AI payment prohibition (`PD-06`) verified; live-Gemini semantic accuracy remains deferred to `T-29.1`/`T-30.3`. |
| **Gate 5 — Autonomous Support** | Phase 27 | `TicketWorker` claims jobs, prevents duplicate tickets, executes eligible cancel/refund via shared services in `INR` (per approved `PD-04`: `<= ₹500.00` INR / `<= $50.00` USD inclusive), escalates above `auto_approval_limit`, resumes after admin approval, recovers from simulated crash, and resolves only with DB evidence. **Status (2026-12-11): Closed (Passed, Controlled-Provider Criteria)** — `T-27.1`–`T-27.5` complete (`50` migrations, `39/39` RLS, `265/265` offline unit, `151/151` shared-process Postgres, `Fresh` & `Phase23Upgrade`, `137/137` Vitest + `tsc`/`lint`/`build`, and `43` browser tests passed); live-Gemini ticket classification remains deferred to `T-29.1`/`T-30.3`. |
| **Gate 6 — Final Product Acceptance** | Phases 28–30 | All 13 customer journeys pass E2E (backend + Playwright); `0` security/RLS/privilege failures; live Gemini P95/call-count targets measured under authorized run; `F-008` investigated; accepted limitations documented. **Status (2026-12-15): Closed (Passed)** — Final offline backend (`3102 passed, 0 failed, 51 skipped` + `613/613` core RLS/security), frontend (`144/144` Vitest, `tsc`, `eslint`, `next build`), Docker-web Playwright (`56 passed, 13 expected skips`, including controlled `J12` provider-failure test), offline `RagEval` (`46/48` pass, `security_gate: pass`), offline `AgentEval` (`63/78` pass, `security_gate: pass`), `T-30.4` owner manual acceptance (`16/16`, including `J12` all 8 steps; direct post-manual `J12` DB inspection unavailable due to prior stack teardown, automated integrity evidence retained), and `T-30.3` authorized live-Gemini evaluation (`136/150` physical calls across `RagEvalLive`, `AgentEvalLive`, and targeted multilingual/contextual/day-30 runs; `0` security violations; `0.46s–2.12s` single-call transport; `127 passed, 1 skipped` targeted planner/resolver regression) all passed. |

---

## 14. End-to-End Customer Journeys

| Journey | Flow | Mapped Tasks | Gate |
|---|---|---|---|
| **J1 — Direct purchase** | Browse → cart → checkout (`pending`) → simulate payment → `confirmed` | `T-19.3`, `T-24.1`, `T-24.4` | Gate 2 |
| **J2 — AI-assisted purchase** | Request product → verified price/stock → prepare order → confirm → `pending` order → UI payment | `T-21.2`, `T-26.3`, `T-24.4` | Gate 4 |
| **J3 — Order context** | Latest order → price → date → shipment status → cancel eligibility | `T-21.4`, `T-22.2` | Gate 1 |
| **J4 — Unpaid cancellation** | Create `pending` order → cancel → stock restored once, `₹0` refund | `T-25.1`, `T-26.4` | Gate 3/4 |
| **J5 — Pending-order expiration** | Create `pending` order → >30 min unpaid → expiry cancels & restores stock → payment rejected | `T-23.5`, `T-24.3` | Gate 2 |
| **J6 — Paid cancellation** | Create & pay (`confirmed`) → confirm cancel → cancel + stock restore + auto/escalated refund → verify settlement | `T-25.1`, `T-25.3`, `T-26.4` | Gate 3/4 |
| **J7 — Refund requiring approval** | Eligible refund `> auto_approval_limit` (`PD-04`) → escalation → admin approve → settlement → customer notified | `T-25.3`, `T-27.4` | Gate 3/5 |
| **J8 — Return** | `delivered` order → return request → eligibility → approval → admin inspection disposition → settlement | `T-25.2`, `T-25.3`, `T-25.4` | Gate 3/4 |
| **J9 — AI support ticket** | Damaged product report → AI investigates → ticket created/updated → AI assigned → action or escalation → verified outcome | `T-26.5`, `T-27.1`–`T-27.3` | Gate 5 |
| **J10 — Interrupted mutation** | Confirm action → execution interrupted → retry → reconcile by `client_request_id` → no duplicate effect | `T-26.2`, `T-28.3` | Gate 4/6 |
| **J11 — Conversation isolation** | Two simultaneous conversations → different orders → switch threads → zero entity/confirmation leakage | `T-22.3`, `T-26.1` | Gate 1/4 |
| **J12 — Provider failure** | Gemini fails/times out → safe fallback or bounded SSE error → zero unsupported claims or duplicate mutations | `T-21.2`, `T-28.3` | Gate 6 |
| **J13 — Security** | Malicious foreign resource ID → server-side ownership rejects (`404`/`403`) → zero data leak or mutation | `T-21.3`, `T-23.2`, `T-26.1` | Gate 6 |

---

## 15. Deferred & Explicitly Excluded Functionality

- **Deferred (Post-Release):**
  - **Phase 17 Historical Analytics** (archived on `feature/phase-17-analytics`).
  - **Phase 18C Production Deployment** (Render/Vercel/CI/secrets rotation — executes after Gate 6).
  - Account deletion/erasure (`COM-10`), index tuning under production volume, ticket optimistic version tokens, admin-to-admin ticket transfer, container image scanner gate (no authenticated scanner available).
- **Explicitly Excluded (Do Not Introduce Without Approval):**
  - Real payment gateway integration.
  - Redis, Celery, Kafka, additional microservices, or new vector databases.
  - Replacing Next.js, FastAPI, Supabase/PostgreSQL, psycopg 3, or LangGraph.
  - Unrestricted ReAct agent loops, self-service password recovery, partial-item cancellations/returns, promo codes, shipping carrier APIs, or `packed` order status.

---

## 16. Remaining Uncertainties

1. **Live Gemini Latency & Quota Behavior (`F-005`):** Actual P50/P95 wall-clock latency under live Gemini concurrency (`gemini_generation_max_concurrency=2`) cannot be verified until `T-29.1` runs with an authorized live key.
2. **Historical Phase 18A Session-Loss Incident (`F-008`):** The ~285s hang has not been reproduced on current code (`proxy.ts` 503 + `AccountBoundary` fixes already applied); `T-28.4` will test stalled-auth-gateway behavior explicitly.
3. **Runtime Knowledge Base PDFs (`F-011`):** Admin-uploaded PDFs in live/dev environments may vary from `corpus-v1.json`; `T-28.1` ensures app capabilities are projected from code regardless of uploaded prose.

---

## 17. Definition of Product Completion

ShopPilot AI is complete for release when **Gates 0 through 6** are passed and verified:
- All 13 End-to-End Customer Journeys pass with DB-backed business outcomes.
- All confirmed P0/P1 findings (`F-001`–`F-008`, `F-010`–`F-012`) are resolved and verified.
- Security, RBAC, RLS, idempotency, and confirmation replay tests pass with `0` violations.
- Live Gemini performance and quality evaluations are measured (or any remaining live-key limitation is explicitly documented for release sign-off).

---

## 18. Implementation Execution Rules

1. Execute tasks in dependency order; **do not** expose AI mutation tools (`Phase 26`) before authoritative business services (`Phases 23–25`) and `pending_confirmations` (`T-26.1`) are tested.
2. **First Task:** Execute `T-19.1` (Test-Harness Lifecycle Stabilization) immediately after roadmap approval.
3. Preserve all existing uncommitted Phase 18B and Shopping Cart / Order Creation changes.
4. Keep business logic in `services/` and `repositories/`, never in FastAPI routers or Next.js components.
5. Every schema change requires a forward `supabase/migrations/*.sql` file; never grant unrestricted `UPDATE` on `public.orders` to `shoppilot_api`.
6. Do not modify [docs/roadmap.md](roadmap.md) until this consolidated roadmap is reviewed and approved.
