# ShopPilot AI — Phase 20 Synthesis Performance & Regression Report (T-20.1 / T-20.2)

- **Date:** 2026-12-09
- **Baseline Commit:** `b3a1cb8` (`chore(phase-19): complete Phase 19 baseline, Gate 0, and pre-Phase-20 checkpoint`)
- **Scope:** Phase 20 (`T-20.1` Path A single-reply deterministic bypass + `T-20.2` provider-call measurement, pre-INR integration assertion resolution, and regression verification)
- **Measurement Mode:** Offline deterministic providers and shared-process disposable Supabase stack (`Invoke-Phase610Tests.ps1 -Mode Targeted -Offline`). No live Gemini API calls were performed (live benchmarking remains scheduled for `T-29.1`).

---

## 1. Executive Summary

`T-20.1` added an early deterministic bypass in `services/api/app/services/chat_synthesis.py:synthesize_business_response()` when `len(replies) <= 1`. `T-20.2` verified:

1. **Pre-INR Integration Assertions Resolved:** Both failures in `services/api/tests/test_phase_11_postgres.py` (`test_business_graph_authorization_references_and_replay` and `test_product_search_bounded_on_populated_catalog`) were caused by stale pre-INR / pre-currency-prefix assertions (`21.00`, `19.99`, `1.23`, `3.69`, `5000.00`) against `T-19.3` currency-aware formatting (`₹21`, `USD 19.99`, `USD 1.23`, `USD 3.69`, `₹5,000`/`₹4,980`/`₹4,960`). Updating those assertions yielded `82/82` passing shared-process integration tests.
2. **Synthesis Provider-Call Reduction:** Every single-reply Path A business response (`OrderDetail`, `TicketDetail`, `TicketCreated`, `ReturnPolicy`, `RefundBasis`, multi-row `Product` lists, general `Order` counts, and single-product general searches) dropped from `1` synthesis provider call (source-derived from `b3a1cb8`) to `0` measured synthesis provider calls.
3. **Deterministic Bypass Integrity:** Single-reply paths bypass provider lookup, `_sanitized_payload()` construction, admission (`run_bounded`), concurrency acquisition, budget consumption, provider invocation, and retry scheduling, emitting `stage="response_synthesis", outcome="deterministic_bypass"` with zero `provider_metrics` side effects even when the provider is unavailable.
4. **Preserved Multi-Candidate Synthesis:** Single-product price/stock/availability queries and non-count `list_orders` (plus status-filtered order counts) continue to invoke provider synthesis with exact-copy validation and deterministic fallback.

---

## 2. Before-and-After Provider-Call Matrix

> **Methodology Note:**
> - **After** counts are **measured** via `tests/test_response_synthesis.py::test_t20_2_provider_call_counts_across_scenarios` running `chat_graph` nodes (`classify_intent` → handler → `synthesize_response` → `validate_response`) and `synthesize_business_response` (`TicketCreated`) with a counting offline provider stub.
> - **Before** counts are **source-derived expected counts** from commit `b3a1cb8` prior to `T-20.1`, where `synthesize_business_response()` lacked `if len(replies) <= 1:` and therefore invoked `provider.synthesize_response()` once for every non-`NoData` `BusinessResponse` while all upstream stages (`classify_intent`, `select_operation`, `reformulate`, `embed_query`, `rag.generate`) were unchanged by `T-20.1`.

### 2.1 Before/After Summary Table

| Scenario | Response Type | Verified Reply Count | Before Synthesis Calls (Source-Derived) | After Synthesis Calls (Measured) | Before Total Calls (Source-Derived) | After Total Calls (Measured) | Evidence |
|---|---|---:|---:|---:|---:|---:|---|
| Greeting (`Hello!`) | `ReplyTemplate.GREETING` | 0 | 0 | 0 | 0 | 0 | `test_t20_2_provider_call_counts_across_scenarios` |
| Product search (single, unquoted) | `Records[Product]` (1 row) | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Multi-product results | `Records[Product]` (2+ rows) | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Product price (selected product) | `Records[Product]` (1 row) | 2 | 1 | 1 | 1 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Product stock (selected product) | `Records[Product]` (1 row) | 2 | 1 | 1 | 1 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Product availability (selected product) | `Records[Product]` (1 row) | 2 | 1 | 1 | 1 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Latest order | `OrderDetail` | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Order details (by ID) | `OrderDetail` | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Order list | `Records[Order]` | 2 | 1 | 1 | 2 | 2 | `test_t20_2_provider_call_counts_across_scenarios` |
| Order count (general) | `Records[Order]` (`total_count`) | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Ticket list | `Records[Ticket]` | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Ticket details | `TicketDetail` | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Ticket creation confirmation | `TicketCreated` | 1 | 1 | 0 | 1 | 0 | `test_t20_2_provider_call_counts_across_scenarios`, `test_ticket_created_confirmation_synthesis_never_retries_mutation` |
| Return policy (order-specific) | `ReturnPolicy` | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Refund basis | `RefundBasis` | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Unsupported business operation | `ReplyTemplate.ORDER` | 0 | 0 | 0 | 1 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Context-dependent follow-up (business) | `RefundBasis` (`by=reference`) | 1 | 1 | 0 | 2 | 1 | `test_t20_2_provider_call_counts_across_scenarios` |
| Context-dependent follow-up (RAG) | `Grounded` (`RagAnswer`) | 0 | 0 | 0 | 4 | 4 | `test_t20_2_provider_call_counts_across_scenarios` |
| Standard RAG question | `Grounded` (`RagAnswer`) | 0 | 0 | 0 | 3 | 3 | `test_t20_2_provider_call_counts_across_scenarios` |

### 2.2 Per-Category Breakdown (Measured After `T-20.1`)

| Scenario | Intent Class. | Op. Selection | Context Reform. | Embedding | RAG Gen. | Resp. Synthesis | Total |
|---|---:|---:|---:|---:|---:|---:|---:|
| Greeting | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| Product search (single, unquoted) | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Multi-product results | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Product price (selected product) | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| Product stock (selected product) | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| Product availability (selected product) | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| Latest order | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Order details | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Order list | 1 | 0 | 0 | 0 | 0 | 1 | 2 |
| Order count (general) | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Ticket list | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Ticket details | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Ticket creation confirmation | — | — | — | — | — | 0 | 0 |
| Return policy (order-specific) | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Refund basis | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Unsupported business operation | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Context-dependent follow-up (business) | 1 | 0 | 0 | 0 | 0 | 0 | 1 |
| Context-dependent follow-up (RAG) | 1 | 0 | 1 | 1 | 1 | 0 | 4 |
| Standard RAG question | 1 | 0 | 0 | 1 | 1 | 0 | 3 |

---

## 3. Deterministic Bypass & Multi-Candidate Synthesis Verification

- **Bypass Guarantees (`test_single_verified_reply_types_bypass_provider_admission_and_budget`):**
  - `_verified_replies()` is evaluated before `getattr(provider, "synthesize_response", None)` and before `_sanitized_payload()`.
  - Confirmed via monkeypatched assertions that provider attribute lookup, `_sanitized_payload()`, and `run_bounded()` are never called when `len(replies) <= 1`, even with `deadline_at=0.0` and an unavailable provider.
  - `provider_metrics.snapshot()` remains identical before and after bypass execution (no call or failure recorded).
  - `log_stage_event` emits `stage="response_synthesis", operation="response_synthesis", outcome="deterministic_bypass"` for every bypassed case.
- **Preserved Multi-Candidate Synthesis:**
  - Single-product price, stock, and availability queries (`len(replies) == 2`) and non-count `list_orders` (`len(replies) == 2`) continue to invoke `synthesize_response` with exact-copy validation and deterministic fallback on timeout/error/invalid output.
  - **Candidate Comparison & Future Optimization Opportunity:** In `_verified_replies()`, the two candidates for single-product stock, single-product price, and `list_orders` differ only in phrasing while conveying identical facts (e.g., `"The price of X is ₹199.90."` vs `"X is priced at ₹199.90."`). Single-product availability differs only by omitting vs including price (`"Yes, X is in stock with 14 available."` vs `"Yes, X is in stock with 14 available at ₹199.90."`), and status-filtered order count echoes the requested status word. Eliminating provider synthesis for these equivalent-phrasing cases is recorded as a **future optimization opportunity** (not implemented in `T-20.2`).

---

## 4. Regression & Cleanup Evidence

- **Offline Unit Suites:**
  `uv run pytest tests/test_response_synthesis.py tests/test_b3_ai_quality.py tests/test_ai_reliability_recovery.py tests/test_rag_prompt_units.py -q`
  - Result: **207 passed, 0 failed** in `1.15s` (`206` existing + `test_t20_2_provider_call_counts_across_scenarios`).
- **Shared-Process Disposable-Stack Integration:**
  `.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -TestPath @('tests/test_b3_product_chat_integration.py', 'tests/test_phase_11_postgres.py', 'tests/test_phase_10_postgres.py')`
  - Result: **82 passed, 0 failed** in `44.44s`.
  - Disposable-stack cleanup verified: `Disposable documents/chunks/objects/audit rows/orphans/conversations/messages/feedback: (0, 0, 0, 2, 0, 0, 0, 0)`, `RLS: (15, 15)`, `Ticket private tables: 8/8 RLS`, `Phase 18+ catalog: exact 35 application tables with RLS`, zero remaining containers/volumes, and disposable workspace removed.

---

## 5. Remaining Limitations

- All provider-call counts and timings were measured with offline deterministic providers; live Gemini wall-clock latency, P95 latency, and token/quota behavior remain unmeasured until `T-29.1`.
- Per-request `before` synthesis counts are source-derived from `b3a1cb8` rather than re-executed against reverted application code.
