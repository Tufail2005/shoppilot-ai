# ShopPilot AI — Product Decision Record

**Document Status:** Finalized Product Decisions (Stage 2)  
**Baseline Commit:** `10477ef` (`main`) + uncommitted Phase 18B & Shopping Cart / Order Creation changes  
**Scope:** Formalizes PD-01 through PD-08 from Stage 2 planning. No application source code or migrations were modified.

---

## Summary Table

| Decision ID | Topic | Final Decision | Conflicts with Existing Rules? | Blocked Tasks? |
|---|---|---|---|---|
| **PD-01** | Order statuses | Retain existing 7 `public.order_status` values (`pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`); do not add `packed`. | None | No |
| **PD-02** | Pending-order expiration | 30-minute expiration period for unpaid `pending` orders; authoritative DB timestamps; idempotent, concurrency-safe stock restoration; no Redis/Celery. | None | No |
| **PD-03** | Cancellation eligibility | Customer/AI cancellation allowed for eligible `pending` and `confirmed` orders only; blocked once `processing` or later. | None | No |
| **PD-04** | Refund approval threshold | Preserve inclusive USD 50.00 automatic approval limit for historical USD refunds; approve inclusive **INR 500.00** automatic approval limit for future INR refunds (`> ₹500` / `> $50` requires human approval); paid `confirmed` cancellation commits `cancelled` + stock restore immediately, then auto-settles (`<= threshold`) or awaits admin approval (`> threshold`). | None (dual-currency thresholds aligned) | No |
| **PD-05** | Whole-order scope | Whole-order cancellation and whole-order return/refund for release; partial-item workflows excluded; existing `return_policies` (`scope='whole_order'`) preserved. | None | No |
| **PD-06** | Simulated payment through UI | Payment execution remains a customer-initiated UI operation (`/cart`, `/orders/[id]`); AI prepares/summarizes/guides and retrieves verified status only. | None | No |
| **PD-07** | Returned inventory disposition | Returned items require explicit admin inspection/disposition (`pending_inspection` → `restocked` or `damaged_discarded`); never auto-restock on return. | None | No |
| **PD-08** | AI confirmation expiration | 10-minute expiration for durable `pending_confirmations` bound to customer, conversation, operation, resource, validated params, and state version; single-use replay-protected. | None | No |
| **PD-09** | INR catalogue pricing & currency | Catalogue products and new orders use `INR` (`₹`, `en-IN`); existing catalogue repriced 10× once (`20261209100000`); historical `USD` orders/refunds preserved untouched; future `INR` refunds use `₹500.00` inclusive auto-approval threshold (`PD-04`). | None (resolved by owner approval) | No |

---

## Detailed Product Decisions

### PD-01 — Order Statuses
- **Final Decision:** Retain the existing seven `public.order_status` enum values defined in `supabase/migrations/20260908163425_initial_schema.sql`: `pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`. Do **not** introduce a `packed` status.
- **Rationale:** Avoids unnecessary enum migration and extra admin fulfilment UI steps while covering the complete commerce lifecycle (`processing` covers warehouse packing).
- **Architectural Implications:** Enforce valid transitions via `private.enforce_order_status_transition` trigger on `public.orders` and shared service validation (`pending → confirmed | cancelled`, `confirmed → processing | cancelled | refunded`, `processing → shipped`, `shipped → delivered`, `delivered → refunded`, `cancelled → refunded` when full refund settles).
- **Business Invariants:** Only `create_order` writes `pending`; only `simulate_payment` (`succeeded`) writes `confirmed`; only admin fulfilment writes `processing`, `shipped`, `delivered`.
- **Dependencies & Related Tasks:** `T-23.2`, `T-23.3`, `T-24.1`, `T-25.1`.
- **Conflicts:** None.

### PD-02 — Pending-Order Expiration
- **Final Decision:** Unpaid `pending` orders expire after **30 minutes** (`expires_at = created_at + interval '30 minutes'`).
- **Rationale:** Gives customers adequate time to complete simulated payment or retry a failed attempt while preventing indefinite stock hoarding on abandoned `pending` orders.
- **Architectural Implications:**
  - `orders.expires_at` is set authoritatively by PostgreSQL at `create_order`.
  - **Simplest reliable mechanism (no Redis/Celery):** Dual-path deterministic expiration:
    1. **Lazy guard at payment:** `simulate_payment` locks `orders` (`FOR UPDATE`) and rejects expired unpaid orders (`expires_at <= now()`), transitioning them to `cancelled` and restoring stock atomically.
    2. **Periodic PostgreSQL sweep:** A lightweight bounded sweep function (`expire_stale_pending_orders(limit_n)`) invoked by an existing backend/worker periodic loop (or `TicketWorker` / FastAPI background task using `FOR UPDATE SKIP LOCKED`) cancels expired `pending` orders and restores stock exactly once.
  - **Historical Pending Orders:** Migration backfills `expires_at` for existing pre-migration `pending` orders (e.g., `created_at + interval '30 minutes'`) and a one-time reconciliation script/migration step expires historical abandoned `pending` orders with `stock_restored_at IS NULL` in an audited transaction.
- **Business Invariants:** Expired unpaid orders cannot subsequently be paid; inventory restoration is guarded by `stock_restored_at IS NULL` under `FOR UPDATE` (`orders` then `products ORDER BY id ASC`); repeated sweeps are idempotent and audited (`actor_type = 'system'`).
- **Dependencies & Related Tasks:** `T-23.1`, `T-23.5`, `T-24.3`, `T-24.4`.
- **Conflicts:** None.

### PD-03 — Cancellation Eligibility
- **Final Decision:** Customer-initiated and AI-assisted cancellation are supported **only** for eligible orders in `pending` or `confirmed`. Customer cancellation is blocked once an order enters `processing`, `shipped`, `delivered`, `cancelled`, or `refunded`.
- **Rationale:** Prevents fulfilment races once warehouse processing begins; orders in `delivered` must use the Return workflow.
- **Architectural Implications:** Shared `cancellations.cancel_order()` service revalidates `orders.status IN ('pending', 'confirmed')` under `SELECT ... FOR UPDATE` immediately before committing. Both REST `POST /orders/{id}/cancel` and confirmed AI `Tool.CANCEL_ORDER` invoke the same service.
- **Business Invariants:** Direct customer cancellation and AI-assisted cancellation enforce identical eligibility rules; the LLM never determines eligibility.
- **Dependencies & Related Tasks:** `T-25.1`, `T-26.4`.
- **Conflicts:** None.

### PD-04 — Refund Approval Threshold
- **Final Decision:** Dual-currency inclusive automatic approval thresholds:
  - **Historical USD refunds:** Preserve the inclusive **USD 50.00** `auto_approval_limit` from `shoppilot_ticket.return_policies` (`20261130111000_phase_12_return_refund_facts.sql`). Eligible USD refunds `<= $50.00` auto-approve; `> $50.00` require human approval.
  - **Future INR refunds:** Approve **INR 500.00 inclusive** (`₹500.00`) as the automatic refund approval threshold. Eligible INR refunds `<= ₹500.00` may be automatically approved (`internally_approved`) and settled; INR refunds `> ₹500.00` require human administrator approval (`pending_review` escalation) before settlement.
  - Approval and settlement remain distinct concepts (`disposition` vs. `settlement`).
  - Unpaid (`pending`) cancellations require no refund (`$0` / `₹0`).
  - **Paid (`confirmed`) cancellation commit model:** Order cancellation (`confirmed → cancelled`) and inventory restoration (`stock_restored_at`) commit **immediately** upon customer confirmation so the order cannot be shipped while awaiting refund review. For `<= threshold` (`₹500.00` INR / `$50.00` USD), refund auto-approves and settles (`settlement = 'settled'`, `orders.status → 'refunded'`); for `> threshold`, refund is reserved as `pending_review` with an `escalation` row, and settlement (`orders.status → 'refunded'`) executes after admin approval.
- **Rationale:** Prevents shipping an order the customer already cancelled while strictly preserving the `$50.00` human approval threshold without inventing an unapproved pre-shipment exception.
- **Business Invariants:** Threshold enforcement is deterministic (`Decimal` / `numeric(12,2)`); cumulative settled + reserved refunds never exceed `payments.amount` (`status='succeeded'`).
- **Dependencies & Related Tasks:** `T-25.1`, `T-25.3`, `T-25.4`, `T-27.3`, `T-27.4`.
- **Conflicts:** None. Inspected `20261130111000_phase_12_return_refund_facts.sql`: no unlimited pre-shipment cancellation exception exists in `return_policies`.

### PD-05 — Whole-Order Scope
- **Final Decision:** Release scope supports **whole-order** cancellation and **whole-order** return/refund workflows. Partial-item cancellation and new partial-item return workflows are outside release scope.
- **Rationale:** Aligns with `shoppilot_ticket.return_policies` (`scope = 'whole_order'`) and avoids complex tax/shipping/discount prorating.
- **Architectural Implications:** Existing `refund_decisions` reservation/approval logic is preserved and extended with settlement; no existing legitimate partial-refund behavior is removed.
- **Dependencies & Related Tasks:** `T-25.1`, `T-25.2`, `T-25.3`.
- **Conflicts:** None (`return_policies.scope` already enforces `'whole_order'`).

### PD-06 — Simulated Payment Through UI
- **Final Decision:** Simulated payment execution remains a **customer-initiated UI operation** on `/cart` checkout and `/orders/[id]`.
- **AI Boundaries:** The AI agent may search products, retrieve verified prices/stock, prepare a proposed order summary, request confirmation, create a `pending` order after valid confirmation, explain that payment remains pending, direct the customer to `/orders/[id]` to pay, and retrieve verified payment status. The AI agent **must not** execute payment, invent payment success, alter prices, bypass confirmation, or collect real financial credentials.
- **Rationale:** Clean security boundary for payment UX while enabling end-to-end AI-assisted purchasing and simulated payment testing (`Pay Now` / `Simulate Failure`).
- **Dependencies & Related Tasks:** `T-24.1`, `T-24.5`, `T-26.3`, `T-26.6`.
- **Conflicts:** None.

### PD-07 — Returned Inventory Disposition
- **Final Decision:** Returned items **must not** automatically become sellable `products.stock`. An authorized administrator must record an inspection/disposition decision on the return record:
  - `pending_inspection` (initial state when return is requested/received)
  - `restocked` (sellable; atomically increments `products.stock` once, guarded by `restocked_at IS NULL`)
  - `damaged_discarded` (not sellable; `products.stock` unchanged)
- **Rationale:** Prevents damaged or defective returned merchandise from being resold to other customers; keeps unshipped cancellation stock restoration (`orders.stock_restored_at`) separate from physical return restocking (`returns.inventory_disposition`).
- **Dependencies & Related Tasks:** `T-23.1`, `T-25.2`, `T-25.5`, `T-25.6`.
- **Conflicts:** None.

### PD-08 — AI Confirmation Expiration
- **Final Decision:** Pending AI action confirmations (`public.pending_confirmations`) expire after **10 minutes** (`expires_at = created_at + interval '10 minutes'`).
- **Binding & Replay Invariants:** Every confirmation is bound to:
  1. Authenticated `customer_id`
  2. Originating `conversation_id`
  3. Specific `operation_type` (`create_order`, `cancel_order`, `initiate_return`, `create_ticket`)
  4. `target_resource_id` (or normalized payload target)
  5. Canonical `parameters_hash` (SHA-256) and `expected_state_version`
  6. Durable `client_request_id`
  7. Single-use `consumed_at` timestamp + `status` (`pending | confirmed | cancelled | expired | superseded | executed | failed`)
- **Rationale:** 10 minutes gives customers sufficient time to review action details while preventing stale confirmations from authorizing mutations after order state changes. Generic `"yes"` without a matching unexpired `pending` row never executes a mutation. Customer confirmation is distinct from admin approval (`escalations`).
- **Dependencies & Related Tasks:** `T-23.4`, `T-26.1`, `T-26.2`, `T-26.7`.
- **Conflicts:** None.

---

## Approved Currency & Historical Preservation Decisions (T-19.3)

Owner-approved decisions (2026-12-09):

1. **Catalogue & New Orders (`PD-09`):** All catalogue products use `INR` (existing prices increased exactly 10× once via `20261209100000_inr_catalogue_repricing.sql`); all newly created orders use `INR`.
2. **Historical Preservation:** Existing historical `USD` orders (`public.orders`) and historical `USD` refund records/policies (`shoppilot_ticket.refund_decisions` / `return_policies`) retain their original monetary values and `USD` currency permanently.
3. **Refund Approval Thresholds (`PD-04`):** Future `INR` refunds use **₹500.00 inclusive** (`> ₹500.00` requires human approval); historical `USD` refunds retain the existing **USD 50.00 inclusive** threshold. Until Phase 23–25 migrations implement INR refund-policy support, existing USD-only refund logic (`evaluate_return_refund`, `escalations.py`) strictly rejects non-USD currency scopes (`policy_scope_mismatch` / `decision_currency != 'USD'`).
