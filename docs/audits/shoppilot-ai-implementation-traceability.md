# ShopPilot AI — Implementation Traceability Matrix

**Document Status:** Stage 2 Traceability Matrix  
**Baseline Commit:** `10477ef` (`main`) + uncommitted Phase 18B & Shopping Cart / Order Creation changes  
**Sources Consolidated:** Comprehensive Audit (`F-001`–`F-014`), Stage 0 Validation, Stage 1 Regression Baseline, Target Architecture, Business Workflows, and Product Decisions (`PD-01`–`PD-08`).

---

## 1. Traceability Matrix (Findings, New Issues, & Product Decisions)

| Finding or Requirement | Verification Status | Roadmap Task | Acceptance Evidence | Dependency | Disposition |
|---|---|---|---|---|---|
| **Test-Harness Lifecycle Conflict** (Nested `TestClient(app)` closes shared `db_pool`/auth mid-process) | **Confirmed** (Stage 0 `72` fails; Stage 1 `165/165` independent pass) | `T-19.1`, `T-19.2` | Shared-process multi-module integration run passes with `0` `PoolClosed`/`503` failures. | None (First Task) | **Mandatory for release** |
| **Uncommitted Phase 18B & Cart/Order Acceptance** | **Implemented** (awaiting manual/final acceptance) | `T-19.3` | `test_cart_and_orders.py`, Vitest `108/108`, Playwright cart/order E2E pass. | `T-19.1` | **Mandatory for release** (preserve existing code) |
| **F-002:** Unnecessary LLM `synthesize_business_response` call for 1-reply deterministic outputs | **Confirmed** (Stage 0 runtime repro) | `T-20.1`, `T-20.2` | `0` synthesis LLM calls for `OrderDetail`/`TicketDetail`/`ReturnPolicy`/`RefundBasis`; SSE & content unchanged. | `T-19.1` | **Mandatory for release** |
| **F-001:** Regex-veto (`chat_selection._corroborated_business`) rejects valid NL paraphrases (`9/12` failed) | **Confirmed** (Stage 0 runtime repro) | `T-21.1`–`T-21.5` | `>= 95%` routing accuracy on paraphrase suite (including all 9 vetoed paraphrases); `0` uncorroborated IDs. | `T-20.1` | **Mandatory for release** |
| **F-012 & Narrow `is_referential()`:** Brittle follow-up detection; missing structured `active_*_id` state | **Confirmed** (Stage 0 trace) | `T-22.1`–`T-22.4` | Multi-turn order/policy follow-ups (`"How much did it cost?"`, *"What about after ten days?"*) pass; dual-conversation isolation passes. | `T-21.3` | **Mandatory for release** |
| **F-010:** `build_customer_request_context` runs `3×` per chat turn | **Confirmed** (Stage 0 source inspection) | `T-22.1` | Context loaded once in `load_and_authorize` and passed via `Execution` runtime. | `T-21.3` | **Mandatory for release** |
| **F-003 & PD-01, PD-03:** Missing order cancellation, fulfilment transitions, `orders` `UPDATE` grant | **Confirmed** (Stage 0 source/DB inspection) | `T-23.1`, `T-23.2`, `T-23.3`, `T-25.1` | Valid `order_status` transitions enforced by trigger + scoped `SECURITY DEFINER` fns; `pending`/`confirmed` cancel restores stock once. | `T-19.1` | **Mandatory for release** |
| **Pending-Order Inventory Risk & PD-02:** `pending` orders deduct stock with no 30-min expiry | **Confirmed** (Stage 0 source inspection) | `T-23.1`, `T-23.5`, `T-24.3`, `T-24.4` | Expired `pending` orders (`> 30 min`) reject payment, auto-cancel, and restore stock exactly once; historical backfill reconciled. | `T-23.1` | **Mandatory for release** |
| **F-004 & PD-04, PD-05, PD-06:** Missing simulated payment & refund settlement (`settlement='not_settled'`) | **Confirmed** (Stage 0 source/DB inspection) | `T-23.1`, `T-24.1`, `T-24.2`, `T-24.5`, `T-25.3`, `T-25.4` | `create → pay → cancel → settle` passes `100%`; duplicate payment/refund prevented; `<= $50` auto-approved, `> $50` escalated. | `T-23.1`, `T-23.2` | **Mandatory for release** |
| **PD-07:** Return workflow & admin inventory disposition | **New Requirement** (PD-07) | `T-23.1`, `T-25.2`, `T-25.5`, `T-25.6` | Delivered orders can request return; returned items enter `pending_inspection` and restock only on admin `restocked` disposition. | `T-23.1`, `T-25.3` | **Mandatory for release** |
| **Durable Confirmations & PD-08:** Chat mutations lack DB-bound confirmation & replay protection | **Confirmed** (Stage 0/1 assessment) | `T-23.4`, `T-26.1`, `T-26.2`, `T-26.7` | `pending_confirmations` enforces 10-min TTL, `(customer, conversation, op, resource, params_hash)` binding, single-use consumption. | `T-21.3`, `T-23.1` | **Mandatory for release** |
| **F-007 & AI Tool Reachability:** `Tool.CREATE_TICKET` unreachable; client `ticketIntent()` intercepts chat; AI purchase/cancel/return missing | **Confirmed** (Stage 0 source inspection) | `T-26.3`, `T-26.4`, `T-26.5`, `T-26.6`, `T-26.7` | Confirmed AI order creation (handoff to UI payment), cancellation, return initiation, ticket creation, and payment/refund status reads work E2E. | `T-24.1`, `T-25.1`, `T-25.2`, `T-26.1` | **Mandatory for release** |
| **F-006:** `ticket_worker` disabled by default and read/calc-only (`TicketGraph`) | **Confirmed** (Stage 0 source inspection) | `T-27.1`–`T-27.6` | Worker claims jobs, prevents duplicate tickets, executes eligible cancel/refund via shared services, escalates `> $50`, resumes after admin approval, verifies DB receipts before `resolved`. | `T-25.1`, `T-25.3`, `T-25.4` | **Mandatory for release** |
| **F-011:** KB vs. app capability inconsistency (hardcoded abstention patches) | **Confirmed** (Stage 0 partial) | `T-28.1`, `T-28.2` | `ApplicationCapability` projection & `ResponseEvidence` semantic outcome guard prevent false action claims or unsupported capability promises. | `T-21.3`, `T-26.1` | **Mandatory for release** |
| **F-008:** Unresolved Phase 18A ~285s session-loss incident | **Unreproduced** (Stage 0/1) | `T-28.4` | Targeted Playwright auth-fault/stress diagnostic executed; `proxy.ts` 503 behavior & `AccountBoundary` verified; findings documented. | `T-19.1` | **Important (investigate before Gate 6)** |
| **F-005 & Unverified Live Latency:** 3–5 sequential LLM calls; live Gemini P50/P95 unmeasured | **Supported by code; unmeasured live** | `T-20.1`, `T-21.1`, `T-29.1`, `T-29.2` | Live Gemini benchmark (when authorized) measures P50/P95, call counts (0–1 reads, 1–3 RAG), concurrency, and timeouts. | `T-20.1`, `T-21.3`, `T-22.1` | **Mandatory for Gate 6** (live measurement requires key authorization) |
| **F-009:** No query embedding or public RAG retrieval caching | **Confirmed** (Stage 0 source inspection) | `T-29.3`, `T-29.4` | Measurement-driven in-memory LRU+TTL cache for `embed_query` and public RAG retrieval with admin doc invalidation (no Redis). | `T-29.1` | **Important (conditional on T-29.1 measurement)** |
| **F-013:** Mocked-provider test blind spots | **Confirmed** (Stage 0/1) | `T-21.5`, `T-30.1`–`T-30.5` | NL paraphrase evals, transaction concurrency tests, worker crash/recovery, Playwright E2E, and authorized live evals pass. | `T-19.1`–`T-29.4` | **Mandatory for Gate 6** |
| **F-014:** `admin_overview` `LATERAL` join performance | **Disproven at 96k jobs** (`2.4 ms` in Stage 0) | N/A | Already verified at `2.4 ms` under `1,200` tickets / `96,000` jobs. | None | **Accepted / No action unless regression observed** |
| **Phase 17 Historical Analytics** | **Deferred** (archived on `feature/phase-17-analytics`) | N/A | Out of release scope per Stage 2 instructions. | None | **Deferred** |
| **Password Recovery & Product Search Redesign** | **Excluded / Already Accepted** | N/A | Password recovery excluded by developer decision; product search/filtering already accepted in Phase 18A. | None | **Explicitly Excluded / Preserved** |

---

## 2. Preserved Existing Capabilities (Do Not Redevelop)

1. **Auth, RBAC, RLS & Least-Privilege DB Roles:** `get_current_user`, `require_role`, `shoppilot_api`, `shoppilot_ticket_worker`, `AIContext` (`ai_context.py`), `ownership.py`.
2. **Product Catalog & Search:** `GET /products`, `GET /products/{id}`, `/products`, `/products/[id]`, `Tool.SEARCH_PRODUCTS`.
3. **Shopping Cart & Order Creation:** `cart_items`, `/cart`, `POST /orders` (`services/orders.py:create_order` with `FOR UPDATE`, `PRICE_CHANGED`, `client_request_id` idempotency).
4. **Knowledge Base & Secured RAG:** PDF upload/extraction/chunking/embeddings, `rag.answer_query`, `rag_output.py` citation validation, `rag_policy.py`.
5. **Chat Persistence & SSE Infrastructure:** `conversations`, `messages`, `feedback`, `ChatSaver`, `ChatAdmissionRegistry`, `apps/web/lib/sse.ts`, `apps/web/lib/chat.ts`.
6. **Ticket Queue & HITL Infrastructure:** `tickets`, `ticket_messages`, `shoppilot_ticket.jobs` (lease/heartbeat/fencing), `escalations` review, `takeover` / `return-to-ai`, `/dashboard/*` admin workspaces.
7. **Evaluation & Observability Infrastructure:** `services/api/tests/evals/`, `ProviderMetrics`, `CorrelationMiddleware`.
