# ShopPilot AI — Business Workflows and Data Lifecycle Specification

**Document Status:** Stage 1 Business Workflow Specification  
**Baseline Commit:** `10477ef` (`main`) + uncommitted Phase 18B & Shopping Cart / Order Creation changes  
**Scope:** Implementation-ready specification for commerce, simulated payment, cancellation, returns, refund settlement, and autonomous ticket resolution.

---

## 1. Product Scope

| Capability Area | Mandatory (Core Target Product) | Optional / Future Enhancement |
|---|---|---|
| **Customer Commerce** | Product search/detail, cart, Buy Now, checkout, direct order creation, **simulated payment**, order history/detail, admin fulfilment lifecycle, **eligible order cancellation**, **eligible returns**, **simulated refund settlement** | Partial-item cancellation/refunds, promo codes, shipping carrier APIs, real payment gateway |
| **Customer AI Assistant** | NL understanding, product/stock/order/ticket queries, RAG policy Q&A, multi-turn context, **AI-assisted order preparation**, **confirmed cancellation/return/ticket creation**, **refund/ticket status tracking** | AI-driven direct checkout without cart/payment confirmation, proactive notifications |
| **Autonomous AI Ticket Agent** | Ticket assignment, durable investigation (`TicketWorker`), context/policy retrieval, **eligible cancellation & refund execution**, verified resolution, escalation, HITL approval & resumption | Multi-admin ticket transfer, automated external carrier claims |

---

## 2. Existing Business Capabilities (Preserved)

- **Order Creation (`services/orders.py:create_order`, `20261208100000`):** Atomic `FOR UPDATE` product locking (`ORDER BY id ASC`), server-authoritative pricing (`PRICE_CHANGED` 409), stock validation (`OUT_OF_STOCK` / `INSUFFICIENT_STOCK` 409), `client_request_id` + SHA-256 fingerprint idempotency, immediate `products.stock` deduction, `orders` (`status='pending'`) + `order_items` insert, cart clearing, and `audit_logs` write.
- **Ticket & Escalation Infrastructure (`tickets.py`, `admin_tickets.py`, `escalations.py`):** Automatic AI assignment (`assigned_to_type='ai'`), `tickets_enforce_status_transition` trigger, `shoppilot_ticket.jobs` lease/heartbeat/fencing, `refund_decisions` (`auto_approval_limit` = USD 50.00 inclusive in synthetic demo), `escalations` review (`approve`, `reject`, `acknowledge`), and human handoff (`takeover`, `return-to-ai`).
- **Existing `public.order_status` Enum (`20260908163425_initial_schema.sql`):** `pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`.

---

## 3. Target Order Lifecycle

**Reuse Existing Enum:** The existing `public.order_status` enum (`pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`) is **sufficient**. Adding `packed` is unnecessary complexity for this product scope and is **not recommended** (see Decision **PD-01**).

```text
  [create_order]
        │
        ▼
    pending ──(simulated payment succeeds)──► confirmed ──(admin)──► processing ──(admin)──► shipped ──(admin)──► delivered
        │                                         │                      │                                          │
        │ (customer/AI/expiry cancel)             │ (customer/AI cancel) │ (admin/policy cancel if pre-ship)        │ (return approved + settled)
        ▼                                         ▼                      ▼                                          ▼
    cancelled                                 cancelled ──► refunded  cancelled ──► refunded                     refunded
```

- **Customer / AI Cancellation:** Allowed in `pending` and `confirmed` (and optionally `processing` pending **PD-03**). Never allowed in `shipped`, `delivered`, `cancelled`, or `refunded`.
- **Order Modification:** Not supported (customers cancel eligible unpaid/unshipped orders and reorder).
- **Partial Cancellation:** Deferred unless approved in **PD-05**; whole-order cancellation is the minimum complete design.

---

## 4. Inventory Lifecycle

Current `create_order` deducts `products.stock` immediately when creating `orders` (`status='pending'`), with no expiry or restoration—creating stock-hoarding risk from abandoned `pending` orders.

### Alternatives Comparison

| Criterion | Alt A: Atomic Simulated Checkout | Alt B: Pending Orders with Expiration (Recommended) | Alt C: Explicit Inventory Reservations |
|---|---|---|---|
| **Complexity** | Low (no sweep needed) | Low–Medium (adds `expires_at` + periodic sweep) | High (new `inventory_reservations` table + reaper + join) |
| **Existing Code Reuse** | Modifies `POST /orders` to require payment inline | **High** — preserves `POST /orders` (`status='pending'`) + Buy Now | Low — rewrites `create_order` stock deduction |
| **Concurrency Safety** | High (`FOR UPDATE` in one tx) | High (`FOR UPDATE` on `orders` + `products`) | High |
| **Stock-Hoarding Prevention** | Complete (unpaid orders never hold stock) | Good (expired pending orders auto-cancel & restore stock) | Good |
| **Suitability & UX** | Forces single-step checkout; no retry if payment fails | **Best** — supports payment retry on `pending` order & clean recovery | Over-engineered for portfolio scope |

**Recommendation:** **Alternative B (Pending Orders with Expiration)**, with **Decision PD-02** to approve the exact TTL (e.g., 15 or 30 minutes).  
**Inventory Invariants:**
1. `products.stock >= 0` at all times.
2. Stock is deducted **once** at `create_order`.
3. Stock restoration on cancellation/expiry is **exactly-once**, guarded by `orders.stock_restored_at IS NULL` under `SELECT ... FOR UPDATE` on `orders` then `products` (`ORDER BY id ASC`).

---

## 5. Simulated Payment Lifecycle

**Comparison:**
- *Extending `orders` only:* Cannot track multiple failed/retried payment attempts or idempotency keys per attempt.
- *Dedicated `public.payments` table (Recommended):* Stores one row per payment attempt (`id`, `order_id`, `customer_id`, `amount`, `currency`, `status` [`pending | succeeded | failed`], `failure_reason`, `client_request_id`, `request_fingerprint`, `created_at`).
- *Full double-entry ledger:* Over-engineered for simulated payments.

**Behavior:**
- **Successful Payment:** Locks `orders` (`FOR UPDATE`), verifies `customer_id`, `status == 'pending'`, `expires_at > now()`, inserts `payments(status='succeeded', amount=orders.total)`, transitions `orders.status` → `'confirmed'`, writes `audit_logs`.
- **Failed Payment (Simulated):** Inserts `payments(status='failed', failure_reason=...)`, keeps `orders.status = 'pending'` so the customer can retry with a new `client_request_id`.
- **Duplicate Submission:** Matching `(customer_id, client_request_id)` + fingerprint replays the committed `PaymentOut` without charging twice; mismatched payload returns `409`.
- **Payment Concurrent with Cancellation:** Serialized by `FOR UPDATE` on `orders`. Whichever commits first wins; the second sees `status != 'pending'` and fails cleanly (`409`).
- **LLM Boundary:** The LLM **never** decides payment success/failure; only the deterministic `payments` service does.

---

## 6. Cancellation Workflow

| Scenario | Eligibility | Order Transition | Inventory Effect | Refund Requirement | Confirmation / Approval | Committed Outcome |
|---|---|---|---|---|---|---|
| **Unpaid eligible (`pending`)** | Eligible | `pending → cancelled` | Restore stock (`stock_restored_at` set) | None (`$0` paid) | Customer confirmation (Chat/UI) | `cancelled`, stock restored |
| **Paid eligible (`confirmed`)** | Eligible | `confirmed → cancelled` | Restore stock (`stock_restored_at` set) | Full refund of paid `payments.amount` | Customer confirmation; Admin approval only if `> limit` (or auto-refund on pre-ship cancel per **PD-04**) | `cancelled` → `refunded` (when settled) |
| **Already cancelled** | Ineligible | None (`409` / idempotent receipt if same key) | None (already restored) | None | N/A | Idempotent message / `409` |
| **Shipped / Delivered** | Ineligible for cancel | None (`409`) | None | Must use **Return** workflow (if `delivered`) | N/A | Rejected; offer Return if `delivered` |
| **Concurrent cancel & fulfilment** | Serialized by `FOR UPDATE` | First writer wins | Restored iff cancel commits before `shipped` | Iff paid & cancelled | N/A | Deterministic winner |
| **Duplicate cancel** | Idempotent | None | None (`stock_restored_at IS NOT NULL`) | None | Same `client_request_id` replays receipt | Exact prior receipt |

---

## 7. Return Workflow

Minimum complete return workflow for `delivered` orders (reusing `return_policies` 30-day window):
1. **Return Request (`requested`):** Customer initiates via `/orders/[id]` or confirmed AI chat tool (`initiate_return`) specifying reason (`damaged`, `wrong_item`, `changed_mind`, etc.).
2. **Eligibility Check:** Deterministic `returns` service checks `orders.status == 'delivered'`, within `return_policies.window_days`, no prior active/completed return on the order, and non-final-sale items.
3. **Approval:** Auto-approved if within policy & `<= auto_approval_limit`; otherwise creates an `escalation` (`type='refund_decision'`) for Admin review.
4. **Returned-Item Handling & Inventory Disposition:** **Do not** automatically add returned/damaged items back to sellable `products.stock`. Record `inventory_disposition` (`pending_inspection | restocked | damaged_discarded`); only an explicit Admin/inspection step restocks sellable items (**PD-07**).
5. **Refund Initiation & Completion:** Once return is approved/received (simulated), triggers `refunds` settlement and transitions `orders.status` → `'refunded'` and `returns.status` → `'completed'`.

---

## 8. Refund Approval and Settlement

Reuses `shoppilot_ticket.refund_decisions` (extended via migration to allow `settlement IN ('not_settled', 'pending_settlement', 'settled', 'failed')` and linkable to non-ticket cancellations/returns via a shared `public.refunds` or `shoppilot_ticket.refund_decisions` ledger):

- **Configured Threshold (Preserved):** `return_policies.auto_approval_limit = 50.00` USD inclusive (from `20261130111000` & `docs/architecture.md#L1207`). Any change requires **PD-04**.
- **Lifecycle:** `calculated` → `reserved` (`internally_approved` if `<= $50.00`, else `pending_review` escalation) → Admin `approve`/`reject` → `settlement = 'settled'` (simulated settlement record with `settled_at`, `settlement_ref`).
- **Invariants:**
  1. `SUM(settled_refunds) + SUM(active_reservations) <= verified_paid_amount` (`payments.amount` where `status='succeeded'`).
  2. A refund cannot settle twice (enforced by `FOR UPDATE` + unique settlement constraint).
  3. Approval (`disposition='internally_approved'` or `escalations.status='approved'`) **never** implies `settlement='settled'`; settlement is a distinct atomic step.
  4. All monetary math uses `Decimal` / PostgreSQL `numeric(12,2)` in `USD`.

---

## 9. Ticket Lifecycle

**Reuse Existing Matrix:** The existing `tickets_enforce_status_transition` matrix (`open → in_progress → waiting_customer/resolved/escalated`, `waiting_customer → open`, `escalated → open`, `resolved → closed/open`, `closed → terminal`) is **sufficient**. Do not introduce a second ticket state machine.

**Four Orthogonal Statuses:**
- **Ticket Status (`public.tickets.status`):** Customer-facing support state (`open`, `in_progress`, `waiting_customer`, `escalated`, `resolved`, `closed`).
- **Worker Job Status (`shoppilot_ticket.jobs.status`):** Queue execution state (`queued`, `running`, `succeeded`, `failed`, `cancelled`).
- **Business Operation Status (`pending_confirmations.status` / `payments.status` / `refund_decisions.settlement`):** Authoritative commerce/financial state.
- **Escalation Status (`public.escalations.status`):** Admin HITL review state (`pending`, `approved`, `rejected`, `acknowledged`, `superseded`, `resolved`).

---

## 10. AI Investigation and Resolution

1. **Creation & Duplicate Prevention:** Tickets created via `POST /tickets` or confirmed `Tool.CREATE_TICKET` (`client_request_id` + SHA-256 fingerprint). Before creating, AI checks `list_tickets` for an existing `open`/`in_progress`/`waiting_customer` ticket on the same `order_id` and updates/references it rather than duplicating.
2. **Assignment & Claiming:** Default `assigned_to_type = 'ai'`; transactional `ticket_jobs` insert; `TicketWorker` claims with `SKIP LOCKED`, `20s` lease, `5s` heartbeat, and fencing token.
3. **Investigation:** `TicketGraph` loads `TicketExecutionContext`, classifies issue, retrieves linked order/payment/return facts and public RAG evidence, and invokes **shared business services** (e.g., `cancellations.cancel_order`, `refunds.settle_refund` within `auto_approval_limit`) or escalates (`> $50.00`, damaged/missing item dispute, insufficient policy).
4. **Required Resolution Evidence:** A ticket may transition to `resolved` **only** when `complete()` verifies a concrete DB-backed outcome:
   - Verified order cancellation receipt (`orders.status = 'cancelled'`)
   - Verified refund settlement receipt (`settlement = 'settled'`)
   - Verified order/product fact projection matching live DB state
   - Validated public RAG answer with exact-quote citation match
   - Explicit customer confirmation of resolution
   **Never** mark `resolved` solely from LLM prose.

---

## 11. Human Approval and Workflow Resumption

- **Triggers:** Refund `> auto_approval_limit` ($50.00), `fulfillment_review`, damaged/missing item claim, exhausted retries, or `work_scope='nonfinancial'`.
- **Admin Actions:** `POST /admin/escalations/{id}/approve | /reject | /acknowledge` (with `review_fingerprint` + `client_request_id`), or `POST /admin/tickets/{id}/takeover | /return-to-ai`.
- **Resumption After Approval:** When an admin approves a `refund_decision` escalation, the system either settles atomically in an explicit post-approval step or enqueues a bounded `settlement` job in `shoppilot_ticket.jobs` that revalidates `escalations.status == 'approved'`, order state, and cumulative refund cap before settling and resolving the ticket.

---

## 12. State-Transition Matrices

### Order Status Matrix (`public.order_status`)

| From | To | Authorized Actor | Preconditions | Payment State | Inventory Effect | Lock Order |
|---|---|---|---|---|---|---|
| *(new)* | `pending` | Customer (`POST /orders`) | Valid cart/items, stock ≥ qty | None / `pending` | Deduct `products.stock` | `products` (`ASC`) → `orders` |
| `pending` | `confirmed` | Customer (`simulate_payment`) | Not expired, `orders.status == 'pending'` | `succeeded` | None | `orders` → `payments` |
| `pending` | `cancelled` | Customer / AI (confirmed) / Expiry | `orders.status == 'pending'` | None / `failed` | Restore stock once | `orders` → `products` (`ASC`) |
| `confirmed` | `cancelled` | Customer / AI (confirmed) / Admin | `orders.status == 'confirmed'` | `succeeded` | Restore stock once + initiate refund | `orders` → `products` (`ASC`) → `refunds` |
| `confirmed` | `processing` | Admin | Paid (`confirmed`) | `succeeded` | None | `orders` |
| `processing` | `shipped` | Admin | `orders.status == 'processing'` | `succeeded` | None | `orders` |
| `shipped` | `delivered` | Admin | `orders.status == 'shipped'` | `succeeded` | None | `orders` |
| `confirmed`/`delivered` | `refunded` | System (Refund Settlement) | Full refund `settled` | `succeeded` | None (unless cancel restored) | `orders` → `refund_decisions` |

*(Payments: `pending → succeeded | failed`. Returns: `requested → approved | rejected → completed`. Refunds: `not_settled → settled | failed`.)*

---

## 13. Transaction-Boundary Specifications

Every mutation uses short PostgreSQL transactions (`<= 10s` statement timeout), **never** spanning Gemini API calls:

1. **Order Creation:** Auth (`customer`) → `client_request_id` replay check → lock `products` (`ORDER BY id ASC FOR UPDATE`) → check price/stock → insert `orders`, `order_items` → deduct `products.stock` → clear cart → `audit_logs` → commit.
2. **Simulated Payment:** Auth (`customer`) → `client_request_id` replay check → lock `orders` (`FOR UPDATE`) → verify owner, `status == 'pending'`, not expired → insert `payments` → if `succeeded`, update `orders.status = 'confirmed'` → `audit_logs` → commit.
3. **Order Cancellation:** Auth (`customer`/`ai`/`admin`) → `client_request_id` replay check → lock `orders` (`FOR UPDATE`) → verify owner & `status IN ('pending', 'confirmed')` → if `stock_restored_at IS NULL`, lock `products` (`ORDER BY id ASC FOR UPDATE`) and restore `products.stock`, set `stock_restored_at = now()` → if paid, create `refund_decisions` / `refunds` record → update `orders.status = 'cancelled'` → `audit_logs` → commit.
4. **Return Initiation:** Auth (`customer`/`ai`) → `client_request_id` replay check → lock `orders` (`FOR UPDATE`) → verify `status == 'delivered'`, within `window_days`, no active return → insert `public.returns` (`status='requested'`) → `audit_logs` → commit.
5. **Refund Reservation & Approval:** Lock `synthetic_activation` (`SHARE`) → `orders` (`FOR UPDATE`) → `tickets`/`jobs` → verify cumulative refunds `<= paid_amount` → insert/update `refund_decisions` (`disposition`, `reserved_amount`) → `audit_logs` → commit.
6. **Refund Settlement:** Lock `orders` (`FOR UPDATE`) → lock `refund_decisions` (`FOR UPDATE`) → verify `disposition IN ('internally_approved', 'approved')` & `settlement == 'not_settled'` & cumulative `<= paid_amount` → update `settlement = 'settled'`, `settled_at = now()` → if full order refund, update `orders.status = 'refunded'` → `audit_logs` → commit.
7. **Ticket Creation / Resolution / Resumption:** Lock `orders` (if linked) → `tickets` → `jobs` → verify fencing token & resolution evidence → commit message, status, receipt, and `audit_logs`.

**Unknown Execution Outcome:** On driver/network failure during `COMMIT`, open a fresh connection and query by `(customer_id, client_request_id)` (or `ticket_operations` receipt) before reporting success or `503`.

---

## 14. Proposed Database Changes (Inventory Only — No Migrations Written)

| Object | Purpose | Key Columns & Constraints | Grants & RLS |
|---|---|---|---|
| `public.orders` (alter) | Track payment/stock-restore/expiry state | `expires_at timestamptz`, `stock_restored_at timestamptz` | `shoppilot_api` gets scoped `SECURITY DEFINER` transition functions (no unrestricted `UPDATE` on `orders`) |
| `public.payments` (new) | Simulated payment attempts & idempotency | `id`, `order_id` FK, `customer_id` FK, `amount numeric(12,2)`, `currency text`, `status` (`pending\|succeeded\|failed`), `failure_reason`, `client_request_id`, `request_fingerprint bytea(32)`; `UNIQUE(customer_id, client_request_id)` | RLS enabled (customer `SELECT` own); `shoppilot_api` `SELECT, INSERT` |
| `public.returns` (new) | Customer return requests & disposition | `id`, `order_id` FK, `customer_id` FK, `ticket_id` FK, `reason`, `status` (`requested\|approved\|rejected\|completed`), `inventory_disposition`, `client_request_id`, `request_fingerprint`; `UNIQUE(order_id) WHERE status IN ('requested','approved')` | RLS enabled; `shoppilot_api` `SELECT, INSERT` + scoped transition fn |
| `public.pending_confirmations` (new) | Durable AI chat confirmation state | `id`, `customer_id` FK, `conversation_id` FK, `operation_type`, `target_resource_id`, `parameters_hash bytea(32)`, `expected_state_version`, `status`, `expires_at`, `consumed_at`, `client_request_id` | RLS enabled; `shoppilot_api` `SELECT, INSERT` + scoped consume/cancel fn |
| `shoppilot_ticket.refund_decisions` (alter) | Support simulated refund settlement | Relax `settlement` check to `('not_settled','settled','failed')`; add `settled_at timestamptz`, `settlement_ref text` | Remains private to `shoppilot_ticket` (accessed via scoped `SECURITY DEFINER` functions) |
| `private.enforce_order_status_transition` (new) | DB-level order state matrix enforcement | `BEFORE UPDATE` trigger on `public.orders` (mirrors `tickets_enforce_status_transition`) | Trigger only; no runtime `EXECUTE` |

---

## 15. Authorization and Permission Matrix

| Operation | Customer (REST / Chat) | AI Ticket Worker | Admin |
|---|---|---|---|
| Browse products / public RAG | Yes | Yes (public only) | Yes (+ internal RAG) |
| Create order / Simulate payment (own) | Yes | No | No |
| Cancel own `pending`/`confirmed` order | Yes (Chat requires `pending_confirmation`) | Yes (within job scope) | Yes |
| Initiate return (own `delivered` order) | Yes (Chat requires `pending_confirmation`) | Yes | Yes |
| Fulfil order (`processing`/`shipped`/`delivered`) | **Denied** | **Denied** | Yes |
| Auto-approve & settle refund `<= $50.00` | **Denied** | Yes (deterministic policy) | Yes |
| Approve/settle refund `> $50.00` | **Denied** | **Denied** (must escalate) | Yes (`escalations/approve`) |
| Ticket takeover / return-to-AI | **Denied** | **Denied** | Yes |

---

## 16. Idempotency Requirements

Every mutating endpoint and AI mutation tool requires a `client_request_id` (UUID) + canonical SHA-256 `request_fingerprint`:
- Same key + same fingerprint → replay exact committed result (`200` / `201` / receipt) without re-executing.
- Same key + different fingerprint → `409 Conflict`.
- `pending_confirmations` generates a stable `client_request_id` at confirmation creation so repeated confirmation clicks or retries never double-cancel or double-refund.

---

## 17. Failure-Recovery Requirements

- **Pending Order Expiry:** Scheduled sweep (or lazy check on payment + periodic cleanup) cancels expired `pending` orders (`expires_at <= now()`) and restores `products.stock` atomically.
- **Interrupted Refund Settlement:** `settlement = 'pending_settlement'` or failed settlement can be reconciled and retried safely because `settled_at` and unique settlement constraints prevent double-crediting.
- **Worker Crash During Mutation:** `client_request_id = deterministic_uuid(job_id, operation)` ensures a reclaimed job's retry replays the already-committed service result cleanly.

---

## 18. Business Invariants

1. `products.stock >= 0`; stock deduction and restoration occur at most once per order.
2. `orders.total` is always server-computed from `products.price` at creation.
3. No order can be `confirmed` without a `succeeded` `payments` row for `orders.total`.
4. Total settled + reserved refunds for an order never exceed its `succeeded` payment total.
5. `escalations` approval is distinct from `refund_decisions.settlement = 'settled'`.
6. Customer chat never executes a mutation without a valid, unexpired, unconsumed `pending_confirmations` row.
7. Every state-changing mutation writes a `public.audit_logs` row in the same database transaction.

---

## 19. End-to-End Customer Journeys

1. **Checkout & Pay:** Customer adds items to `/cart` → clicks Checkout (`POST /orders` → `pending`) → clicks **Pay Now** (`POST /payments` → `succeeded`, `orders.status = 'confirmed'`).
2. **Natural-Language Order Inquiry:** Customer asks *"What was the total of my last purchase?"* → `structured_planner` selects `get_order(latest)` → Path A renders exact total & status in 1 LLM call.
3. **AI-Assisted Cancellation:** Customer says *"Cancel my latest order"* → `ChatGraph` verifies `confirmed` status, creates `pending_confirmation`, asks customer to confirm → Customer says *"Yes, cancel it"* → `handle_confirmation` locks order, cancels it, restores stock, initiates/settles refund (if `<= $50.00`), and returns verified receipt.
4. **Autonomous Ticket & HITL Escalation:** Customer opens ticket *"My $120 jacket arrived damaged"* → `TicketWorker` claims job, verifies `delivered` order & policy, calculates `$120 > $50` limit, creates `refund_decision(pending_review)` + `escalation` → Admin approves on `/dashboard/escalations` → Settlement executes and ticket resolves with verified receipt.

---

## 20. Product Decision Register (Requiring User Approval)

| ID | Question | Existing Policy / Code | Options | Recommended | Reasoning & Trade-offs | Arch Impact | Blocked? |
|---|---|---|---|---|---|---|---|
| **PD-01** | Keep existing 7 `order_status` values or add `packed`? | `order_status` has `pending, confirmed, processing, shipped, delivered, cancelled, refunded` | A: Keep 7 values<br>B: Add `packed` | **A: Keep 7 values** | Avoids enum migration & extra admin UI steps; `processing` covers packing | Low | No |
| **PD-02** | What TTL for unpaid `pending` orders before auto-cancellation & stock release? | Immediate stock deduction, no expiry | A: 15 min<br>B: 30 min<br>C: Atomic checkout (0 min) | **B: 30 min** (or **A: 15 min**) | Balances payment retry UX against stock hoarding; requires background sweep | Medium (expiry job) | **Yes** (for expiry sweep) |
| **PD-03** | Can customers cancel orders in `processing`, or only `pending` & `confirmed`? | No cancellation exists | A: `pending` & `confirmed` only<br>B: Also `processing` | **A: `pending` & `confirmed` only** | Prevents race with warehouse packing; `processing` requires ticket/admin | Low | No |
| **PD-04** | Keep USD 50.00 inclusive `auto_approval_limit` for refunds, and auto-refund `confirmed` pre-ship cancellations? | `auto_approval_limit = 50.00` in synthetic policy (`20261130111000`) | A: Keep `$50` for returns, auto-refund pre-ship cancel<br>B: Apply `$50` cap to cancels too | **A: Keep `$50` for returns; auto-refund pre-ship cancel** | Pre-shipment cancel has no physical return risk; keeps `$50` rule intact for returns | Medium | **Yes** |
| **PD-05** | Support partial-item cancellation / partial refunds in Stage 2? | `refund_decisions` is `whole_order` only | A: Whole-order only<br>B: Per-item partial | **A: Whole-order only** | Matches `20261130111000` schema (`scope='whole_order'`); avoids complex tax/shipping prorating | High if B | No (A is baseline) |
| **PD-06** | Allow AI chat to trigger `simulate_payment` or keep payment UI-only (`/cart`, `/orders/[id]`)? | `ReplyTemplate.PURCHASE` blocks chat purchasing | A: UI-only payment<br>B: Confirmed AI payment | **A: UI-only payment** (with AI deep-link) | Cleaner security boundary for payment UX; AI can still prepare/guide | Low | No |
| **PD-07** | Should returned items auto-restock or require Admin inspection disposition? | No return table exists | A: Require Admin disposition (`pending_inspection`)<br>B: Auto-restock | **A: Require Admin disposition** | Prevents damaged returns from becoming sellable inventory | Low | No |
| **PD-08** | How long before a `pending_confirmation` in chat expires? | Not yet implemented | A: 5 minutes<br>B: 10 minutes | **B: 10 minutes** | Gives user time to read details without leaving stale confirmations open | Low | No |
