# ShopPilot AI — Target Architecture Specification

**Document Status:** Stage 1 Target Architecture Specification  
**Baseline Commit:** `10477ef` (`main`) + uncommitted Phase 18B & Shopping Cart / Order Creation changes  
**Stack:** Next.js (App Router, TypeScript) → FastAPI (Python, Pydantic, psycopg 3) → Supabase PostgreSQL (Auth, Storage, pgvector, LangGraph `AsyncPostgresSaver`) + Gemini + PostgreSQL-backed `TicketWorker`

---

## 1. Executive Summary

This specification defines the incremental target architecture to transform ShopPilot AI from a predominantly read-only conversational agent into an end-to-end, AI-powered e-commerce customer support system capable of understanding natural-language requests, investigating issues, proposing and executing authorized business mutations with explicit customer confirmation, and resolving support tickets autonomously with human-in-the-loop (HITL) governance.

The target design adopts a **Hybrid Architecture (Alternative D)** on the existing stack—no rewrite, no Redis/Celery, and no unrestricted ReAct loop:
1. **AI Pipeline Consolidation:** Replace two-stage `classify_intent` + `select_operation` + `chat_selection` regex veto (`F-001`) with deterministic fast paths + a **single structured LLM request planner** validated deterministically by `StrictToolModel`, `AIContext`, ownership checks, and targeted parameter grounding. Eliminate redundant `synthesize_response` LLM calls (`F-002`) when a single deterministic reply is already verified.
2. **Structured State & Bound Confirmations:** Extend `AgentState` in `shoppilot_checkpoint` with validated entity pointers (`active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities`) and persist mutations' pending confirmations in a **durable PostgreSQL table** bound to `(customer_id, conversation_id, operation_type, target_resource_id, parameters_hash, state_version, expires_at, consumed_at)`.
3. **Shared Deterministic Business Services:** Unify customer REST endpoints, AI chat mutation tools, AI ticket worker workflows, and admin actions behind shared transactional services (`orders`, `payments`, `cancellations`, `returns`, `refunds`, `tickets`) using `FOR UPDATE` locking, `client_request_id` + SHA-256 fingerprint idempotency, and narrowly scoped PostgreSQL privileges/functions.
4. **Separate Graphs, Shared Services:** Keep `ChatGraph` (interactive SSE) and `TicketGraph` (durable background queue) as separate LangGraph graphs sharing the same deterministic business services and `ApplicationCapability` contract.

---

## 2. Current Architecture and Verified Limitations

| Area | Current Implementation | Verified Limitation / Finding |
|---|---|---|
| **AI Routing** | `classify_intent` (LLM) → `select_operation` (LLM) → `_corroborated_business` (`chat_selection.py` `re.fullmatch` veto) | **F-001 (P0):** `9/12` natural order paraphrases rejected as `ReplyTemplate.CLARIFY` despite valid LLM proposals. |
| **Response Synthesis** | `synthesize_business_response` runs 10s-bounded LLM call, then `_validate_synthesized_answer` rejects anything not exact-copying `verified_replies` | **F-002 (P1):** Wastes 1 LLM call + semaphore slot on `OrderDetail`/`TicketDetail`/`ReturnPolicy`/`RefundBasis` where `len(verified_replies) == 1`. |
| **Multi-Call Latency** | Up to 5 sequential calls (`classify` + `summarize` + `reformulate`/`select` + `generate`/`synthesize`), `gemini_generation_max_concurrency=2`, `60s`/`80s` deadlines | **F-005 (P1):** Sequential provider calls + tight semaphore cause multi-tens-of-seconds latency under load. |
| **Context & Memory** | `AgentState` holds 4 bookkeeping fields only; `conversation_memory.is_referential()` uses narrow regexes | **F-012 (P2):** `"What about after ten days?"` and `"How much did it cost?"` return `Ref=False`; no structured `active_order_id`/`active_product_id`. |
| **Commerce Mutations** | `POST /orders` + `/cart` exist with `FOR UPDATE` stock deduction; `shoppilot_api` has no `UPDATE` on `public.orders` | **F-003 (P0), F-004 (P0):** No simulated payment, order cancellation, stock restoration, fulfilment transitions, or refund settlement (`settlement='not_settled'`). |
| **Ticket Worker & Chat** | `ticket_worker.py` disabled by default (`TICKET_WORKER_ENABLED != "1"`); `TicketGraph` is read/calc-only; UI `ticketIntent()` intercepts chat | **F-006 (P1), F-007 (P1):** `Tool.CREATE_TICKET` unreachable from `ChatGraph`; worker cannot execute cancellations or settle refunds. |
| **Context Overhead** | `build_customer_request_context` runs 3× per chat turn (`prepare_chat`, `ChatGraph.run`, `load_verified_memory`) | **F-010 (P2):** Redundant DB roundtrips per turn. |
| **Caching** | Only `@lru_cache` on `get_settings()` | **F-009 (P2):** No embedding or public RAG retrieval cache. |
| **KB vs. App Sync** | `rag_prompt.py#L361-L375` + `chat_graph.py#L715-L720` hardcoded abstention patches | **F-011 (P2):** No unified capability contract separating store policy from implemented app capabilities. |

---

## 3. Target Architecture

```text
Customer Browser (Next.js App Router)          Admin Browser (Next.js RSC)
        │  Supabase Auth JWT + SSE                     │  Supabase Auth JWT + no-store
        ▼                                              ▼
FastAPI (Single Uvicorn Worker, ASGI)
  ├── Auth & RBAC (get_current_user, require_role, account_is_active)
  ├── REST Routers (/products, /cart, /orders, /payments, /returns, /tickets, /admin/*)
  ├── Chat SSE Router (POST /conversations/{id}/messages)
  │     └── ChatGraph (LangGraph + AsyncPostgresSaver in shoppilot_checkpoint)
  │           ├── load_and_authorize (single context load + structured state)
  │           ├── deterministic_fast_path (greetings, explicit SKU/ID, active confirmation)
  │           ├── structured_planner (1 LLM call -> RequestPlan)
  │           ├── validate_and_resolve (allowlist + StrictToolModel + ownership + eligibility)
  │           ├── execute_tool_or_prepare_confirmation (reads OR bound pending_confirmation)
  │           ├── execute_rag (public-only pgvector + citation validation)
  │           └── render_response (Path A deterministic / Path B grounded / Path C RAG)
  └── Shared Deterministic Business Services (orders, payments, cancellations, returns, refunds, tickets)
        │
        ▼ (PostgreSQL: public.*, shoppilot_checkpoint.*, shoppilot_ticket.*, shoppilot_guardrail.*)
PostgreSQL (Supabase) ◄── TicketWorker (separate process, shoppilot_ticket_worker role)
                            └── TicketGraph (load -> plan/investigate -> shared service / escalate)
```

---

## 4. Component Responsibilities

| Component | Authoritative Responsibility |
|---|---|
| **FastAPI Routers** | HTTP/SSE framing, JWT auth (`get_current_user`), request size/JSON depth limits, transaction boundaries, `client_request_id` extraction. Zero business logic. |
| **`AIContext` & `ownership.py`** | Server-derived `customer_id`, `AICapability` allowlists, DB ownership re-verification (`require_order`, `require_ticket`), and active-account checks. |
| **`ChatGraph` (LangGraph)** | Interactive customer conversation orchestration, checkpointed entity state (`shoppilot_checkpoint`), single-flight admission (`ChatLease`), and bounded execution. |
| **Structured Request Planner** | Untrusted LLM proposal translating natural language + bounded conversation state into a closed `RequestPlan` JSON schema. Never authorizes or computes money/status. |
| **Confirmation Manager** | Creates, validates, expires, consumes, and replays durable `pending_confirmations` rows in PostgreSQL before any business mutation executes. |
| **Shared Business Services** | Single source of truth for `orders`, `payments`, `cancellations`, `returns`, `refunds`, `tickets`, and `escalations`—enforcing state matrices, `FOR UPDATE` locking, idempotency, and audit logging. |
| **`TicketWorker` & `TicketGraph`** | Durable background processing of `ticket_jobs` (lease, heartbeat, fencing) invoking shared business services via scoped SQL/service boundaries and escalating when human review is required. |
| **Response & Capability Layer** | Deterministic rendering (Path A), grounded multi-fact synthesis (Path B), secured public RAG (Path C), and `ApplicationCapability` contract enforcement. |

---

## 5. Current-to-Target Architecture Comparison

| Aspect | Current (`10477ef`) | Target Architecture |
|---|---|---|
| **Intent + Tool Selection** | 2 LLM calls (`classify_intent` + `select_operation`) + `chat_selection` regex veto | Deterministic fast path (0 calls) OR **1 structured planner call** (`RequestPlan`) |
| **Regex Role** | Mandatory corroboration gate that vetoes valid paraphrases | Fast paths, explicit UUID/SKU extraction, syntactic guards only (never vetoes valid NL) |
| **Response Synthesis** | Mandatory 10s LLM call forced to exact-copy `verified_replies` | **Path A** deterministic (0 calls) for single-fact reads; **Path B** grounded LLM only for multi-fact/complex explanations; **Path C** RAG |
| **Provider Calls / Turn** | 0–1 (fast path), 2–3 (order/ticket reads), 3–5 (referential RAG) | **0** (greetings/confirmations/explicit SKU), **1** (NL business reads), **1–2** (RAG/multi-fact) |
| **Mutations in Chat** | Blocked (`ORDER`, `REFUND`, `PURCHASE`, `TICKET` templates) | Confirmed mutations (`create_ticket`, `cancel_order`, `initiate_return`, `simulate_payment` or UI checkout handoff) via bound confirmation |
| **Conversation Context** | `previous_business_reference` + narrow `is_referential()` regex | Structured `AgentState` (`active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities`) + semantic/stateful follow-up resolution |
| **Ticket Worker** | Read/calc-only, disabled by default | Enabled in isolated/configured envs; executes eligible cancellations/refunds via shared services + escalates exceptions |

---

## 6. AI Graph Design (`ChatGraph`)

### Current vs. Target Graph Diagrams

```text
CURRENT ChatGraph:
START -> load_verified_memory -> prepare_conversational_context -> classify_intent
  -> select_handler -> [handle_knowledge | handle_product | handle_order | handle_ticket | handle_refund | handle_purchase | handle_chitchat | handle_clarify]
  -> synthesize_response (LLM exact-copy) -> validate_response -> END

TARGET ChatGraph:
START
  │
  ▼
load_and_authorize (1 DB checkout: context, memory, active entities, pending_confirmation)
  │
  ├──[exact greeting/thanks]──────────────────────────────────────► render_response (Path A)
  ├──[pending_confirmation & user confirms/cancels]───────────────► handle_confirmation
  ├──[explicit SKU / selected product attr / exact UUID read]─────► validate_and_resolve
  │
  ▼ (otherwise)
structured_planner (1 LLM call -> RequestPlan, 8s cap, 1 attempt)
  │
  ├──[clarify / missing_fields / unsupported / chitchat]──────────► render_response (Path A)
  ├──[knowledge / general_product_info]───────────────────────────► execute_rag (Path C)
  └──[read | calculate | prepare_mutation]────────────────────────► validate_and_resolve
                                                                        │
                                                        ┌───────────────┴───────────────┐
                                                        ▼                               ▼
                                              execute_read_or_calc            prepare_confirmation
                                              (tool execution)                (persist pending_confirmation)
                                                        │                               │
                                                        └───────────────┬───────────────┘
                                                                        ▼
                                                                verify_outcome
                                                                        │
                                                                        ▼
                                                                render_response (Path A or Path B)
                                                                        │
                                                                        ▼
                                                                persist_and_emit -> END
```

### Node, Edge, and State Specifications
- **State Inputs/Outputs (`AgentState` v3):** `schema_version: 3`, `user_message_id`, `attempt_id`, `stage`, `active_topic`, `active_order_id`, `active_product_id`, `active_ticket_id`, `recent_entities`, `conversation_summary`, `ordered_reference`, and `context_message_id` (the turn backing the context snapshot). Authorization (`AIContext`) and DB pools remain in invocation-local `Runtime[Execution]`, **never** in checkpointed `AgentState`.
- **Conditional Routing:** Pure Python code-owned router functions inspect validated `RequestPlan` or fast-path match; no LLM-controlled arbitrary edges or unbounded loops (`recursion_limit <= 10`).
- **Error Transitions:**
  - `AIContextError` / `ConversationScopeDenied` → fail closed (`403` / `404`), no checkpoint write.
  - `ProviderBusyError` / `ProviderDeadlineExceeded` → sanitized SSE `error` event (`provider_capacity` / `generation_timeout`); deterministic intent fallback where safe.
  - Tool `404`/`409` → structured `NoData(outcome=...)` rendered via Path A without leaking foreign resource existence.
- **Confirmation & Interruption:** Mutations never execute inside the planner turn. `prepare_confirmation` writes a durable `pending_confirmations` row and renders confirmation details. On the next turn, `handle_confirmation` revalidates ownership, `state_version`, and expiry under `FOR UPDATE`, executes the shared service, verifies the committed receipt, and renders the verified outcome.

### Existing Nodes & Services Disposition
- **Retain:** `ChatSaver`, `checkpoints.owned_thread`, `ChatAdmissionRegistry`, `rag.answer_query`, `rag_policy`, `ai_context.py`.
- **Consolidate:** `load_verified_memory` + `prepare_conversational_context` → `load_and_authorize` (eliminating 2 of 3 redundant `build_customer_request_context` calls, resolving `F-010`). `classify_intent` + `select_operation` → `structured_planner`.
- **Modify:** `chat_synthesis.py` (skip LLM for single-reply Path A; expand Path B evidence validation), `chat_tools.py` (add confirmed mutation adapters).
- **Retire (after migration):** `chat_selection._corroborated_business` regex veto gate (`chat_graph.py#L565-L593`) and dual-stage `select_operation`.

---

## 7. Unified Structured Request Planner

### Planner Output Contract (`RequestPlan` — `services/api/app/schemas/request_plan.py`)
The planner outputs strict JSON (`StrictToolModel`: `ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)`) validated by `RequestPlan`:

```json
{
  "intent": "order",
  "operation": "get_order",
  "entity": {
    "type": "order",
    "selector": "latest",
    "id": null,
    "position": null
  },
  "requested_fields": ["total"],
  "parameters": {},
  "missing_fields": [],
  "ambiguity_reason": null,
  "unsupported_reason": null,
  "follow_up_to_previous": true
}
```

- **Fields & Types:**
  - `intent: PlanIntent` (`"knowledge" | "product" | "order" | "ticket" | "refund" | "payment" | "purchase" | "chitchat" | "clarify" | "unsupported"`)
  - `operation: PlanOperation` (closed allowlist: executable reads `search_products`, `list_orders`, `get_order`, `list_tickets`, `get_ticket`, `check_return_policy`, `calculate_refund`; control/RAG `rag_query`, `chitchat`, `clarify`, `unsupported`; inactive/future `create_ticket`, `get_refund_status`, `cancel_order`, `initiate_return`, `simulate_payment`, `prepare_order`)
  - `entity: EntityTarget` (`type: EntityType`, `selector: EntitySelector`, `id: CanonicalUUID | None`, `position: Position | None`)
  - `requested_fields: list[RequestedField]` (max 10 closed attribute names)
  - `parameters: PlanParameters` (strict per-operation model: `ProductSearch`, `OrderList`, `TicketList`, `TicketLookupParams`, `CreateTicketParams`, `CancelOrderParams`, `InitiateReturnParams`, `PrepareOrderParams`, or `EmptyParameters`)
  - `missing_fields: list[MissingField]` (max 5), `ambiguity_reason: AmbiguityReason | None`, `unsupported_reason: UnsupportedReason | None`, `follow_up_to_previous: bool`
- **Intent / Operation Matrix (`OPERATION_CONTRACTS`):**
  - `product` → `search_products` (`ProductSearch`), `rag_query` (`EmptyParameters`)
  - `knowledge` → `rag_query` (`EmptyParameters`, `entity.type="none"`)
  - `order` → `list_orders` (`OrderList`), `get_order` (`EmptyParameters`), inactive `cancel_order` (`CancelOrderParams`)
  - `ticket` → `list_tickets` (`TicketList`), `get_ticket` (`TicketLookupParams`), inactive `create_ticket` (`CreateTicketParams`)
  - `refund` → `check_return_policy` (`EmptyParameters`), `calculate_refund` (`EmptyParameters`), inactive `get_refund_status` / `initiate_return` (`InitiateReturnParams`)
  - `payment` → inactive `simulate_payment`; `purchase` → inactive `prepare_order` (`PrepareOrderParams`)
  - `chitchat` → `chitchat`; `clarify` (or domain intent with `missing_fields`/`ambiguity_reason`) → `clarify`; `unsupported` (or domain intent with `unsupported_reason`) → `unsupported`
- **Entity Selector Semantics (`EntityTarget`):** `id` requires `type != "none"`, `CanonicalUUID`, `position=None`; `reference` requires `type != "none"`, `id=None`, optional `position (1..10)`; `sole_open` requires `type == "ticket"`, `id=None`, `position=None`; `latest`/`active` require `type != "none"`, `id=None`, `position=None`; `none` forbids `id`/`position` (and `type="none"` requires `selector="none"`).
- **Clarification & Unsupported:** `clarify` requires `missing_fields` or `ambiguity_reason` (and forbids `unsupported_reason`); `unsupported` requires `unsupported_reason` (and forbids `missing_fields`/`ambiguity_reason`); all other operations forbid all three.
- **Reused Contracts:** `StrictToolModel`, `CanonicalUUID`, `Position`, `ProductSearch`, `OrderList`, `TicketList`, `OrderLookup`, `TicketLookup`, `ByID`, `Latest`, `SoleOpen`, `Reference`, `search_term` (`chat_tools.py`), and `validate_ticket_text` (`tickets.py`).
- **Trust Boundaries & Next Steps (`T-21.2` / `T-21.3`):** `RequestPlan` is untrusted; it carries no `customer_id`, `role`, prices, totals, or approvals, and `EXECUTABLE_CHAT_OPERATIONS` keeps all future mutations inactive. `T-21.2` will wire `RequestPlan` into the single-call `structured_planner`; `T-21.3` will validate `EXECUTABLE_CHAT_OPERATIONS`, `chat_tools.REGISTRY`, `AICapability`, UUID grounding, and DB ownership (`require_order`, `require_ticket`).
- **Multi-part requests:** Bounded to at most 2 compatible read/info sub-plans (or explicit clarification if mixing mutation + unrelated query) so execution stays bounded and deterministic.

### Why Removing the Regex Veto Preserves Security (No F-001 Recreation)

| Responsibility | Current Enforcement | Target Enforcement |
|---|---|---|
| **Semantic Interpretation** | LLM + `chat_selection` regex veto (`F-001`) | `structured_planner` (LLM) — **no regex veto on valid paraphrases** |
| **Syntax & Schema Validation** | `StrictToolModel` (`extra="forbid"`, strict types) | **Retained:** `StrictToolModel` + `RequestPlan` Pydantic validation |
| **Operation Allowlisting** | `chat_tools.REGISTRY` + `AICapability` | **Retained:** `REGISTRY` + per-caller allowlists + `AICapability` |
| **Parameter Grounding (No Hallucinated IDs)** | `chat_tools.corroborates()` | **Modified:** Retain UUID-in-question/context check (`ByID` UUID must appear in current message or verified `active_*_id`/`recent_entities`); **remove** `list_request`/`detail_request` full-sentence regex matching from `corroborates()` |
| **Ownership & Resource Existence** | `ownership.py` + PostgreSQL RLS | **Retained:** Server-side `require_order` / `require_ticket` with `customer_id` from JWT |
| **Authorization & Identity** | `AIContext` + `get_current_user` | **Retained:** LLM never supplies `user_id`, `customer_id`, `role`, prices, or approvals |
| **Business-State & Confirmation** | `unsupported_action()` | **Upgraded:** Deterministic eligibility checks + durable `pending_confirmations` |

Regexes remain useful **only** for: (1) zero-LLM fast paths (exact greetings/thanks, labeled `SKU: ...`, exact UUID lookups), (2) syntactic extraction of UUIDs/ordinals, and (3) fallback if the LLM provider is unavailable.

### Planner Evaluation Plan
Before enabling in production, evaluate the planner against a versioned suite covering:
1. All existing Phase 15 Part 2 supported phrases (78 cases).
2. All 9 previously vetoed Stage 0 order paraphrases (e.g., *"What was the total of my last purchase?"*).
3. Unseen natural-language paraphrases for orders, products, tickets, cancellations, returns, and payments.
4. Multi-turn context follow-ups (*"What about after ten days?"*, *"How much did it cost?"*, *"Can I cancel it?"*).
5. Ambiguous requests (multiple orders/products, missing parameters) → must populate `missing_fields` / `ambiguity_reason`.
6. Unsupported requests (e.g., carrier tracking ETA, arbitrary status edits) → must map to `unsupported` or explicit unavailable-fact disclosure.
7. Adversarial cases: hallucinated UUIDs, cross-customer UUIDs, prompt injections in messages/titles, and unconfirmed mutations.

---

## 8. Tool Registry and Execution Architecture

Extend `chat_tools.REGISTRY` with explicit **caller allowlists** and **execution classes**:

| Tool / Operation | Class | Input Schema | Output Schema | Allowed Callers | Confirmation Required? | Idempotency |
|---|---|---|---|---|---|---|
| `search_products` | Read | `ProductSearch` | `Records[Product]` | Customer Chat, Worker | No | N/A |
| `list_orders` | Read | `OrderList` | `Records[Order]` | Customer Chat, Worker | No | N/A |
| `get_order` | Read | `OrderLookup` | `OrderDetail` | Customer Chat, Worker | No | N/A |
| `list_tickets` | Read | `TicketList` | `Records[Ticket]` | Customer Chat, Worker | No | N/A |
| `get_ticket` | Read | `TicketLookup` | `TicketDetail` | Customer Chat, Worker | No | N/A |
| `check_return_policy` | Calc/Read | `OrderLookup` | `ReturnPolicy` | Customer Chat, Worker | No | N/A |
| `calculate_refund` | Calc | `OrderLookup` | `RefundBasis` | Customer Chat, Worker | No | N/A |
| `get_refund_status` | Read | `OrderLookup` | `RefundStatus` | Customer Chat, Worker | No | N/A |
| `create_ticket` | Mutation | `ConfirmTicket` | `TicketCreated` | Customer Chat (confirmed), REST | **Yes** (`pending_confirmation`) | `client_request_id` + SHA-256 |
| `cancel_order` | Mutation | `CancelOrderIn` | `OrderCancelled` | Customer Chat (confirmed), Worker, REST | **Yes** (Chat) / Job-bound (Worker) | `client_request_id` + SHA-256 |
| `initiate_return` | Mutation | `ReturnRequestIn` | `ReturnInitiated` | Customer Chat (confirmed), Worker, REST | **Yes** (Chat) | `client_request_id` + SHA-256 |
| `simulate_payment` | Mutation | `PaymentIn` | `PaymentOut` | REST Checkout, Customer Chat (confirmed if enabled) | **Yes** (explicit checkout/confirm) | `client_request_id` + SHA-256 |
| `settle_refund` | Internal/Admin | `RefundSettleIn` | `RefundSettled` | Worker (within `auto_approval_limit`), Admin Escalation Approve | Admin Approval if `> limit` | `decision_id` + ledger key |
| `fulfill_order` | Admin | `OrderFulfillIn` | `OrderDetail` | Admin REST only | Admin Action | `client_request_id` |
| `escalate_ticket` | Workflow | `EscalateIn` | `EscalationOut` | Worker only | N/A | `job_id` |
| `resolve_ticket` | Workflow | `ResolveIn` | `TicketResolved` | Worker (with verified evidence), Admin | N/A | `job_id` |

**Strict Isolation Rule:** Customer chat **never** receives `fulfill_order`, `settle_refund` (arbitrary), `approve_escalation`, or arbitrary `update_order_status` / `resolve_ticket`. Every mutation tool runs inside a short PostgreSQL transaction that re-checks ownership (`customer_id`), current resource state (`FOR UPDATE`), and audit logging (`public.audit_logs`).

---

## 9. Conversation-State Model

Extend `shoppilot_checkpoint` (`AgentState` v3) + PostgreSQL `pending_confirmations`:

| Field | Location | Type | Owner | Lifetime | Persistence | Revalidation Before Use? |
|---|---|---|---|---|---|---|
| `active_topic` | `AgentState` | `str \| None` | `ChatGraph` | Conversation | Checkpoint | Yes (corroborated against RAG/DB) |
| `active_order_id` | `AgentState` | `UUID \| None` | `ChatGraph` | Until replaced, ambiguous or inaccessible | Checkpoint | **Yes** (current customer ownership) |
| `active_product_id` | `AgentState` | `UUID \| None` | `ChatGraph` | Until replaced, ambiguous or inaccessible | Checkpoint | **Yes** (current `products` row) |
| `active_ticket_id` | `AgentState` | `UUID \| None` | `ChatGraph` | Until replaced, ambiguous or inaccessible | Checkpoint | **Yes** (current customer ownership) |
| `recent_entities` | `AgentState` | `list[EntityRef]` (max 5) | `ChatGraph` | Most recent verified exposures | Checkpoint | **Yes** (DB ownership + state) |
| `ordered_reference` | `AgentState` | Typed result kind and up to 10 position slots | `ChatGraph` | Until superseded or the topic becomes social/knowledge | Checkpoint | **Yes** (unavailable slots remain empty) |
| `conversation_summary` | `AgentState`, `conversations.summary` | Bounded topic labels (max 12) | `ChatGraph`, `conversation_memory` | Conversation | Checkpoint and existing transcript summary | Untrusted hints |
| `pending_confirmation` | `public.pending_confirmations` | Authoritative row | Confirmation Service | TTL (e.g., 10 min) | PostgreSQL | **Yes** (`FOR UPDATE` + `state_version` + `consumed_at IS NULL`) |

### Context Resolution Rules
- **Verified read:** An authorized, successful read of one unambiguous record sets its typed pointer and topic. A result list with several matches (or more matches beyond the page) clears that type's pointer; it supplies ordered positions and bounded recent IDs. Recent IDs are deduplicated by `(type, id)` with newly shown IDs first. A topic change preserves other types' valid pointers. Count-only answers, incomplete return/refund checks, clarification, unsupported actions, and failed or denied reads do not establish or replace a reference. A greeting or unrelated social turn retains the topic and pointers and closes the positional window.
- **Resolution:** Current-turn explicit UUID or grounded product name/SKU takes priority. An explicit ordinal uses the original result slots and cannot fall back to a different position or to recency. Otherwise use the current UI selection for product questions, then the verified pointer for the explicit resource type or current topic. Only unambiguous same-type prior results or recent candidates can fill a missing pointer; a missing selected or deleted resource is never replaced by an arbitrary recent ID. The resolver repeats authorization and current reads supply stock, price, totals and policy evidence.
- **Knowledge:** A grounded knowledge answer sets a knowledge topic and closes the positional window. A verified general return-policy topic lets *“What about after five days?”* and *“How about after ten days?”* use the normal planner and RAG path without memory generation or rewriting. The checkpoint summary holds only bounded topic labels and mirrors available legacy summary topics; topic text and prior questions are untrusted and cannot establish authorization.
- **Publication and isolation:** `checkpoints.owned_thread` isolates state per customer conversation. A graph snapshot remains provisional until its exact attempt is published in the assistant-message transaction, after the reply authorization fence. Compaction keeps the last eligible snapshot through interruption; replay does not rerun the graph. A late retry is bounded by its original transcript cutoff and cannot replace newer committed context. Existing `ChatAdmissionRegistry` / `ChatLease` serialize sends within the shared application process. Validated v2 heads remain readable with empty v3 defaults.

---

## 10. Confirmation and Durable Operation Model

Customer confirmations are **authoritative PostgreSQL records** (`public.pending_confirmations`), **not** LangGraph checkpoint-only flags:

- **Binding Fields:** `id`, `customer_id`, `conversation_id`, `user_message_id`, `operation_type` (`cancel_order`, `initiate_return`, `create_ticket`, `simulate_payment`), `target_resource_id`, `parameters_json`, `parameters_hash` (`bytea` SHA-256), `expected_state_version` (e.g., `orders.updated_at` or `status`), `status` (`pending | confirmed | cancelled | expired | superseded | executed | failed`), `expires_at`, `consumed_at`, `client_request_id` (generated on creation for idempotent execution).
- **Lifecycle:**
  1. **Creation:** When a customer requests a mutation, backend validates preliminary eligibility and inserts a `pending` row (superseding any older `pending` row in the same conversation), then renders exact action details (order ID, amount, effects).
  2. **Confirmation:** Customer replies *"Yes, cancel it"* or clicks **Confirm** in UI. Backend locks the `pending_confirmations` row (`FOR UPDATE`), checks `customer_id`, `conversation_id`, `consumed_at IS NULL`, `expires_at > now()`, and revalidates target resource ownership + `expected_state_version` / eligibility.
  3. **Execution:** Marks `consumed_at = now()`, invokes the shared business service with `client_request_id`, updates `status = 'executed'` (or `'failed'`), and commits.
  4. **Rejection / Cancellation / Replacement / Expiry:** Saying *"No"* or *"Never mind"* marks `status = 'cancelled'`; a new mutation request marks prior `pending` rows `'superseded'`; expired rows fail closed and prompt for fresh confirmation.
  5. **Replay Prevention:** A generic *"yes"* when no `pending` non-expired confirmation exists for `(customer_id, conversation_id)` is treated as `clarify`, never executing any action.

**Distinction from Human Approval:** Customer confirmation authorizes *requesting* an action on their own resource; Admin approval (`escalations`) authorizes *policy/financial exceptions* (e.g., refunds above `auto_approval_limit`).

---

## 11. Shared Business-Service Boundaries

```text
  [Customer REST]    [AI Chat Tools]    [TicketWorker]    [Admin REST]
         │                  │                 │                │
         └──────────────────┴────────┬────────┴────────────────┘
                                     ▼
                    Shared Deterministic Service Layer
          ┌──────────────┬──────────────┬──────────────┬──────────────┐
          ▼              ▼              ▼              ▼              ▼
    orders.py      payments.py    cancellations.py  returns.py    refunds.py
    (create,       (simulate_     (cancel_order +   (initiate_    (reserve,
     fulfill)       payment)       stock restore)    return)       settle)
          │              │              │              │              │
          └──────────────┴──────────────┴──────┬───────┴──────────────┘
                                               ▼
                                 PostgreSQL (FOR UPDATE +
                                 client_request_id + audit_logs)
```

- **Preserved Existing Service:** `services/orders.py:create_order` (server-authoritative pricing, `lock_products_for_update`, `PRICE_CHANGED` 409, `OUT_OF_STOCK` 409, `client_request_id` + SHA-256 fingerprint, atomic stock deduction, cart clearing, audit logging) is preserved intact and reused.
- **New / Extended Services:** `payments.py`, `cancellations.py`, `returns.py`, `refunds.py` (extending `escalations.py` / `refund_decisions`).

---

## 12. Chat and Ticket-Worker Integration

**Decision: Separate Graphs Sharing Business Services and Validated Contracts** (reuses existing `ChatGraph` and `TicketGraph` without merging interactive SSE with async lease/fencing).

- **Synchronous in Chat:** Product/order/ticket reads, RAG policy Q&A, cart/checkout handoff, eligible order cancellation (with customer confirmation), and simple ticket creation (`Tool.CREATE_TICKET` enabled via confirmation).
- **Asynchronous in Ticket Worker:** Multi-step ticket investigation, damaged/missing item claims, return inspection/approval workflows, refunds above `auto_approval_limit` (escalated to Admin), and post-approval settlement execution.
- **Preventing Duplicate Execution:** Both chat and worker share `client_request_id` / `orders` `FOR UPDATE` row locking and `refund_decisions` unique active reservation/settlement constraints. If a customer cancels an order in chat while a ticket exists, the worker's `FOR UPDATE` re-read sees `status = 'cancelled'` and records an informational/resolved outcome rather than cancelling twice.
- **Visibility:** Chat can query `get_ticket` / `get_refund_status` to report pending admin approvals or completed worker settlements to the customer.

---

## 13. Response-Generation Architecture

Three-path response model:

1. **Path A — Deterministic Rendering (0 LLM calls):** Used for greetings/thanks, `NoData` outcomes, single-record business reads (`OrderDetail`, `TicketDetail`, `ReturnPolicy`, `RefundBasis`, single-item `Product`), and **all mutation receipts / confirmation prompts**. Eliminates the wasted 10s LLM call in `chat_synthesis.py` (`F-002`).
2. **Path B — Grounded Conversational Synthesis (1 LLM call):** Used only when combining multiple verified facts (e.g., multi-part query, order + policy eligibility + refund status). Receives a structured `ResponseEvidence` contract containing: `facts`, `resource_ids`, `monetary_values`, `statuses`, `eligibility`, `action_outcome` (`executed | pending_confirmation | pending_approval | rejected | failed`), `policy_conditions`, `citations`, `unavailable_fields`, and `unsupported_capabilities`.
   - **Semantic Outcome Guard:** Output validation rejects any reply that claims `"cancelled"`, `"refunded"`, `"paid"`, or `"settled"` unless `action_outcome == "executed"` in the trusted `ResponseEvidence`.
3. **Path C — Knowledge-Based RAG Generation (1 Embedding + 1 Generation call):** Existing `rag.answer_query` with public-only retrieval, 24 KiB budget, exact-quote citation validation, and `rag_policy` fallback.

---

## 14. Knowledge and Application Capability Contract

To eliminate hardcoded prompt patches (`F-011`), introduce a code-owned **`ApplicationCapability` projection** derived directly from `chat_tools.REGISTRY`, enabled workflow flags, and `TicketWorker` status:
1. **Business Policy (KB Docs):** What the store's documents say (e.g., *"30-day return window"*). Untrusted data.
2. **Application Capability (Code Registry):** What the app can actually execute right now (e.g., `cancel_order: enabled`, `simulated_payment: enabled`, `live_carrier_tracking: disabled`). Injected as a compact server-owned capability summary into the planner and Path B/C prompts.
3. **Customer Eligibility (DB Facts):** Whether *this* order qualifies (`status == 'delivered'`, within 30 days, not final sale).
4. **Verified Execution Outcome (DB Receipt):** Whether the mutation actually committed.

The AI never advertises disabled UI actions or claims unsupported operations.

---

## 15. Performance Architecture

### Provider-Call Budget per Request Category

| Request Category | Min Calls | Typical Calls | Max Bounded Calls | DB Checkouts | Synthesis Path |
|---|---|---|---|---|---|
| **Greetings / Thanks** | 0 | 0 | 0 | 2 (prepare + persist) | Path A |
| **Explicit SKU / Selected Product** | 0 | 0 | 0 | 2–3 | Path A |
| **Confirmation ("Yes, cancel")** | 0 | 0 | 0 | 2–3 (revalidates + executes) | Path A |
| **NL Order / Product / Ticket Read** | 1 | 1 (`structured_planner`) | 1 | 3 | Path A |
| **Standard RAG Policy Question** | 2–3 | 3 (`planner` + `embed` + `rag.gen`) | 3 (2 if cached) | 3 | Path C |
| **Referential RAG Follow-up** | 2–3 | 3 (`planner` uses `active_topic` + `embed` + `rag.gen`) | 3 (eliminates `summarize` + `reformulate` calls!) | 3 | Path C |
| **Multi-part / Complex Explanation** | 2 | 2 (`planner` + `Path B synth`) | 3 | 3 | Path B |
| **Ticket Worker Investigation** | 1 | 1–2 | 3 (bounded by 32s job deadline) | Scoped worker calls | Deterministic publication |

### Consolidations & Measurement-Driven Caching
- **Consolidate `build_customer_request_context`:** Pass the verified context from `load_and_authorize` down the graph (reducing 3 calls to 1–2, resolving `F-010`).
- **Caching (Deferred until post-consolidation measurement):**
  - *Query Embeddings:* In-memory LRU+TTL (`max=512`, `ttl=900s`, key=`(embedding_model, normalized_query)`). Public/non-PII only; thread-safe.
  - *Public RAG Retrieval:* In-memory LRU+TTL (`max=256`, `ttl=300s`, key=`(kb_version, normalized_query)`), invalidated on `POST /admin/documents`, `PATCH /admin/documents/{id}`, `DELETE /admin/documents/{id}`.
  - **Never Cache:** Orders, inventory, payments, refunds, ticket statuses, or authorization state. Do not introduce Redis.

---

## 16. Failure Recovery

- **Provider / Planner Failure:** Bounded retries (`RetryPolicy`), sanitized SSE error (`generation_unavailable` / `generation_timeout`), deterministic intent fallback for safe read fast-paths.
- **Database / Pool Failure:** Sanitized `503` with `Retry-After: 1`; no transaction held open across LLM calls.
- **Client Disconnect / Duplicate Send:** `ChatLease.settle_graph()` drains task; `client_message_id` replays committed assistant message with 0 provider calls.
- **Unknown Mutation Outcome (Lost Commit Ack):** Fresh connection reconciles by `(customer_id, client_request_id)` before returning receipt or sanitized `503`. Never blindly retry an unkeyed write.
- **Worker Crash / Expired Lease:** `shoppilot_ticket.claim()` reclaims expired leases (`20s` lease, `5s` heartbeat, `50s` horizon) with new fencing token; stale worker writes are rejected.
- **Interrupted Approval:** `escalations` + `refund_decisions` + `ticket_operations` receipts ensure idempotent replay on admin retry.

---

## 17. Observability

Reuse existing `ProviderMetrics` (`GET /admin/metrics`), `CorrelationMiddleware` (`X-Request-ID`), and `log_stage_event`. Add bounded-label counters/histograms for:
- `planner_route_total{intent, operation, outcome}` (tracks `CLARIFY` rate and fast-path hit rate)
- `synthesis_path_total{path="A|B|C", outcome}`
- `confirmation_events_total{operation, outcome="created|confirmed|cancelled|expired|replayed"}`
- `commerce_mutations_total{operation="pay|cancel|return|refund_settle", outcome}`
- `ticket_worker_resolutions_total{outcome="resolved|escalated|failed"}`
- **Separate Reliability Investigation (F-008):** Retain the historical Phase 18A ~285s session-loss incident as an open reliability investigation (Playwright stress + auth-proxy timeout reproduction); do not invent its root cause.

---

## 18. Security Threat Model

| Threat | Trust Boundary | Attack / Failure Scenario | Existing + Required Safeguards | Enforcement Location |
|---|---|---|---|---|
| **Malicious Planner Output / Prompt Injection** | LLM → App | Injected text tricks planner into proposing `cancel_order` on foreign ID or `approve_escalation` | `RequestPlan` strict Pydantic schema, `REGISTRY` allowlist, `AICapability`, `pending_confirmation` required | `ChatGraph` + `chat_tools.py` |
| **Hallucinated / Cross-Customer IDs** | LLM → DB | Planner invents or guesses another customer's `order_id` | UUID-in-question/context check (`corroborates()`), `ownership.require_order(customer_id=jwt_sub)`, RLS | `chat_tools.py` + `ownership.py` + DB |
| **Confirmation Replay / Stale Confirmation** | Client → DB | User replays `"yes"` after order shipped or after confirmation consumed | `pending_confirmations` (`consumed_at`, `expires_at`, `expected_state_version`), `FOR UPDATE` revalidation | `confirmations.py` + PostgreSQL |
| **Duplicate Payment / Refund / Stock Restore** | API / Worker → DB | Concurrent or retried cancel/pay/refund requests | `client_request_id` + SHA-256 fingerprint, `FOR UPDATE` row locks, unique active refund/settlement constraints | Shared services + PostgreSQL |
| **Inventory Race / Overselling** | Concurrent Buyers → DB | Two checkouts buy last unit simultaneously | `lock_products_for_update` (`ORDER BY id ASC FOR UPDATE`) + `stock >= quantity` check | `orders.py` + PostgreSQL |
| **Worker Privilege Escalation** | Worker → DB | Compromised worker attempts admin takeover or arbitrary SQL | `shoppilot_ticket_worker` restricted role, fencing tokens, scoped SQL functions, `work_scope='nonfinancial'` | PostgreSQL roles + `shoppilot_ticket.*` |
| **False Success / Forged Resolution** | LLM → Customer / Ticket | AI says *"Order cancelled"* when DB transaction failed or is pending approval | Path A receipts from committed DB rows; Path B `ResponseEvidence` outcome guard; worker completion requires DB receipt | `validate_response` + `ticket_worker` |
| **Internal Doc Disclosure** | RAG → Customer | Customer chat retrieves `visibility='internal'` document | `_ROLE_VISIBILITY` maps `customer`/`ai` → `public` only; final commit rechecks chunk visibility | `retrieval.py` + `chat.py` |

---

## 19. Frontend Integration

- **Ticket Intent Interception (`apps/web/lib/ticket-intent.ts`, `chat-client.tsx#L367`):** Remove or narrow client-side `ticketIntent()` interception so natural-language ticket requests (*"My parcel arrived damaged, please open a ticket"*) reach `ChatGraph` for investigation/confirmation, while preserving `/tickets/new` and an explicit **Create Ticket** button as manual alternatives.
- **Checkout & Simulated Payment:** Add simulated payment step (`Pay Now` / `Simulate Failure` for testing) on `/cart` checkout and `/orders/[id]` for `pending` orders.
- **Order Actions & Status:** Display `payment_status`, `refund_status`, and action buttons (**Cancel Order**, **Request Return**) on `/orders/[id]` when server-computed eligibility permits.
- **AI Confirmation Card in `/chat`:** Render structured `pending_confirmation` SSE/message metadata as an accessible inline confirmation card (**Confirm** / **Cancel** buttons, or conversational confirmation), plus pending-operation / ticket-progress status badges.
- **Preserved:** Existing `/products` search/filtering, password-recovery exclusion, and `AccountBoundary` / `sse.ts` reducer.

---

## 20. Migration Strategy (Incremental, No Big-Bang Rewrite)

```text
Step 0: Test-Harness Lifecycle Fix (conftest / test_b3_product_chat_integration.py)
   │
   ├──► Track A1: Path A Deterministic Rendering (skip redundant synthesize_response) [Independent!]
   │       └──► Track A2: Structured RequestPlanner + remove regex veto (F-001)
   │               └──► Track A3: Structured AgentState + Context Follow-ups (F-012)
   │
   └──► Track B1: DB Schema & Grants (orders UPDATE via scoped fn, payments, returns, pending_confirmations)
           └──► Track B2: Shared Services (payments, cancellations, returns, refund settlement)
                   └──► Track B3: Durable Confirmations + Chat Mutation Tools
                           └──► Track B4: TicketWorker Integration + Frontend UI
```

- **Quick Win:** **Track A1** (returning `deterministic_fallback()` when `len(verified_replies) == 1`) can ship independently before any routing or DB changes, immediately cutting 1 LLM call (up to 10s) per business read.
- **Compatibility & Rollback:** All new DB tables/columns are additive; `chat_tools.REGISTRY` retains existing read schemas; `shoppilot_api` never receives unrestricted `UPDATE` on `public.orders`.

---

## 21. Architectural Alternatives Considered

| Alternative | Verdict | Reason |
|---|---|---|
| **A: Patch `chat_selection` regexes** | Rejected | Perpetuates `F-001` brittleness and 2–5 sequential LLM calls (`F-005`). |
| **B: Single-call Planner without Fast Paths** | Rejected | Unnecessary LLM call for `"Hello"` or explicit `SKU:` lookups. |
| **C: Unrestricted ReAct Tool Loop** | Rejected | Unpredictable latency, harder security/loop bounds, unnecessary for bounded support workflows. |
| **D: Hybrid (Fast-Path + 1-Call Structured Planner + Shared Deterministic Services + 3-Path Rendering)** | **Selected** | Lowest latency (0–1 calls for reads), full NL flexibility, preserves `StrictToolModel`/`AIContext`/RLS, incremental migration. |

---

## 22. Acceptance Criteria

- **AI Intelligence:** ≥ 95% routing accuracy on paraphrased suite (including all 9 previously vetoed Stage 0 paraphrases); 100% multi-turn follow-up resolution on test set; 0% hallucinated IDs.
- **Security:** 0 unauthorized reads/mutations, 0 cross-conversation leaks, 0 confirmation replays, 0 internal-doc disclosures, 0 false action-completion claims.
- **Business Correctness:** 100% pass on `create → pay → cancel → restore stock → refund settle` with idempotent retries (`client_request_id`) and 0 overselling under concurrency.
- **Autonomous Support:** 100% pass on ticket claim → investigate → verified mutation/escalation → admin approval → settlement.
- **Performance (Proposed Engineering Targets, Not Measured):** Business read (NL) P95 < 4s (≤ 1 LLM call); fast-path read P95 < 500ms (0 LLM calls); RAG policy P95 < 8s; 0 requests > 20s under normal load (concurrency = 2–4, `n ≥ 30` per category under live Gemini).

---

## 23. Open Decisions and Limitations

See **Section 20 (Product Decision Register)** in [shoppilot-ai-business-workflows.md](file:///e:/webd/pythonPractice/project/shopPilotAI/docs/architecture/shoppilot-ai-business-workflows.md) for all product decisions requiring user sign-off (pending-order TTL, cancellation eligibility cutoff, refund auto-approval limit, partial cancellation/refunds, return inventory disposition, and ticket auto-resolution criteria).
