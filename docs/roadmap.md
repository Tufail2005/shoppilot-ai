# ShopPilot AI — Implementation Roadmap & Release Record

**Baseline Commit:** `508e224` (`main`)  
**Status:** Phases 1–16, 18A–18B, and 19–30 **Complete** | **Gates 0–6 Closed** | Phase 17 **Deferred** | Phase 18C **Prepared (Local Acceptance Passed; Cloud Deployment Pending)**

This document is the canonical record of ShopPilot AI's implementation phases, product decisions, verification gates, acceptance results, and deferred work. For system design, security invariants, and audit findings, see [docs/architecture.md](architecture.md).

---

## 1. Phase Completion Summary

| Phase        | Title                                       | Status             | Key Outcomes                                                                                                                                                                                                                                     |
| ------------ | ------------------------------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **1–2**      | Foundation & Database                       | Complete           | Next.js + FastAPI + Docker Compose; core commerce, knowledge, and ops tables; replay-safe `supabase/seed.sql`.                                                                                                                                   |
| **3–4**      | Auth, RBAC & Core Commerce APIs             | Complete           | Supabase JWT auth, `customer \| admin` RBAC, RLS, `GET /products`, `GET /orders`, `GET/POST/PATCH /tickets`.                                                                                                                                     |
| **5–6**      | Knowledge Base & Secured RAG                | Complete           | Admin PDF upload/chunking/768-dim Gemini embeddings, `public \| internal` visibility, `K=5` retrieval, verbatim-quote citation validation.                                                                                                       |
| **6.7–6.13** | Security, Reliability & Ingestion Hardening | Complete           | `shoppilot_api` least-privilege DB role, `support_agent` role removed, `AIContext`, `BoundedExecutor`, DB/provider timeouts, atomic document claims, `audit_logs`, `order_items` detail, replay-safe seed.                                       |
| **7**        | Customer Chat                               | Complete           | Append-only `conversations`/`messages`/`feedback`, `client_message_id` idempotency, validated-answer SSE, `GET /me`.                                                                                                                             |
| **8**        | Customer Orders & Tickets UI                | Complete           | `/orders`, `/orders/[id]`, `/tickets`, `/tickets/[id]`, `/tickets/new`, `/chat?order={id}`, keyed ticket creation.                                                                                                                               |
| **9**        | Conversation Memory                         | Complete           | `shoppilot_checkpoint` (`ChatSaver`), 5-pair bounded memory, topic summary watermark, token-exact corroboration.                                                                                                                                 |
| **10–11**    | Agent Core & Typed Tools                    | Complete           | LangGraph routing, `chat_tools.REGISTRY` (read/calc tools), `StrictToolModel`, deterministic business rendering.                                                                                                                                 |
| **12**       | Multi-step Ticket Worker                    | Complete           | Durable `shoppilot_ticket.jobs` queue (`SKIP LOCKED`, 20s lease, fencing tokens), `TicketGraph`, `shoppilot_ticket_worker` role.                                                                                                                 |
| **13**       | Human-in-the-Loop (HITL)                    | Complete           | `GET/POST /admin/escalations`, SHA-256 `phase13.v2` review fingerprints, `takeover`, bound customer clarification, `return-to-ai` (`nonfinancial` scope).                                                                                        |
| **14**       | Guardrails                                  | Complete           | HTTP/multipart byte limits, JSON duplicate-key/depth checks, DB request admission (`shoppilot_guardrail`), field-level claim/value binding, adversarial suite.                                                                                   |
| **15**       | Evaluation Framework                        | Complete (Offline) | Unified `run_evals.py` (`rag` 48 cases, `agent` 78 cases = 126 total), `offline-app-v1.json` baseline, 398 security assertions.                                                                                                                  |
| **16**       | Administrator Workspace                     | Complete           | `/dashboard` operational overview, Knowledge Base, AI Operations, consolidated HITL tickets & escalations (`2026-12-03` operator acceptance).                                                                                                    |
| **17**       | Historical Analytics                        | **Deferred**       | Functional/security verified; did not meet mixed-workload performance gates. Archived on `feature/phase-17-analytics`.                                                                                                                           |
| **18A**      | Reference-Driven Frontend Redesign          | Complete           | 22-route workspace shell, restored public `/`, `/login`, `/signup` layouts, responsive 360–1920 px sweep (`2026-12-07` manual acceptance).                                                                                                       |
| **18B**      | Testing & Quality Remediation               | Complete           | Dependency remediation (`npm audit` / Python OSV 0 findings), auth-proxy `503` handling, SSE framing fixes, shopping cart & `POST /orders` (`MA-1`–`MA-5` passed).                                                                               |
| **19**       | Test Infrastructure & INR Repricing         | Complete           | Eliminated `TestClient(app)` lifespan conflicts, added `conftest.py` lifecycle guard, 10× INR catalogue repricing (`PD-09`), currency-safe refund integrity.                                                                                     |
| **20**       | AI Performance Correction (Path A)          | Complete           | Bypassed `synthesize_business_response` LLM call on single-reply Path A outputs (`1 → 0` synthesis calls).                                                                                                                                       |
| **21**       | Structured Planner & Routing                | Complete           | Closed `RequestPlan` schema, single-call `structured_planner`, `plan_resolver`, retired `_corroborated_business` regex veto (`F-001` resolved).                                                                                                  |
| **22**       | Structured Conversation Context             | Complete           | `AgentState` v3 (`active_*_id`, `recent_entities`, `ordered_reference`), single `AIContext` load (`F-010`/`F-012`), multi-turn & dual-conversation isolation.                                                                                    |
| **23**       | Commerce DB & Lifecycle Foundation          | Complete           | `orders.expires_at` / `stock_restored_at`, `payments`, `returns`, `pending_confirmations`, `enforce_order_status_transition` trigger, admin fulfilment (`/dashboard/orders/[id]`), 30-min expiry backfill.                                       |
| **24**       | Simulated Payment & Inventory Expiry        | Complete           | `POST /orders/{id}/payments`, `GET /orders/{id}/payments`, lazy + periodic `expire_stale_pending_orders` (`30 min`), concurrency tests, `/cart` & `/orders/[id]` payment UI.                                                                     |
| **25**       | Cancellation, Returns & Refund Settlement   | Complete           | `cancellations.cancel_order`, `returns.initiate_return`, `refunds.settle_refund`, `POST /admin/returns/{id}/disposition`, `POST /admin/refunds/reconcile`, customer & admin UIs.                                                                 |
| **26**       | Durable Confirmations & AI Actions          | Complete           | `confirmations` service (`10 min` TTL), `ChatGraph` `prepare_confirmation` / `handle_confirmation` / `verify_outcome`, AI order prep, cancel, return, ticket creation (`ticketIntent()` removed), `get_refund_status`, inline confirmation card. |
| **27**       | Autonomous AI Ticket Resolution             | Complete           | Ticket categorization & duplicate-open-ticket prevention, `TicketGraph` shared business mutations (`execute_business_action`), DB-evidence-gated `resolved`, post-approval resumption, crash/lease recovery.                                     |
| **28**       | Grounding, Capability & Reliability         | Complete           | `ApplicationCapability` code projection (`F-011`), Path B `ResponseEvidence` & outcome guard, bounded observability metrics, `AUTH_CHECK_TIMEOUT_MS = 5000` in `proxy.ts` (`F-008` mitigated).                                                   |
| **29**       | Measured Performance Optimization           | Complete           | Live Gemini latency/concurrency benchmark, tuned timeouts/retry windows, bounded in-memory `_QUERY_EMBEDDING_CACHE` & `_PUBLIC_RAG_CACHE` (`F-009` resolved).                                                                                    |
| **30**       | Complete Product Acceptance                 | Complete           | Full offline/security/browser/Docker regression, `T-30.3` authorized live-Gemini eval (`136/150` calls), `T-30.4` manual acceptance (`16/16`), **Gate 6 closed (`2026-12-15`)**.                                                                 |
| **18C**      | Production Deployment                       | **Prepared (Local)** | Render/Vercel config (`render.yaml`, `app/supervisor.py`), `/health/ready` & `/health/worker`, production env validation, 512 MB/0.5 CPU container acceptance; cloud deployment pending. |

---

## 2. Final Product Decisions (`PD-01`–`PD-09`)

- **PD-01 (Order statuses):** Retain the 7 `order_status` values (`pending`, `confirmed`, `processing`, `shipped`, `delivered`, `cancelled`, `refunded`); no `packed` status. Enforced by `private.enforce_order_status_transition`.
- **PD-02 (Pending-order expiration):** Unpaid `pending` orders expire after **30 minutes** (`expires_at`), enforced via lazy check in `simulate_payment` and periodic `FOR UPDATE SKIP LOCKED` sweep (`expire_stale_pending_orders`, no Redis/Celery).
- **PD-03 (Cancellation eligibility):** Customer/AI cancellation is allowed only in `pending` and `confirmed` (revalidated under `SELECT ... FOR UPDATE`).
- **PD-04 & PD-09 (Currency & refund auto-approval limits):** Catalogue products and new orders use `INR` (`₹`, `en-IN`, repriced 10× once). Historical `USD` orders and `USD` refund policies retain `USD` with inclusive **`USD 50.00`** `auto_approval_limit`; `INR` refunds use inclusive **`INR 500.00`** (`₹500.00`). Higher amounts require human admin approval (`pending_review` escalation). Paid `confirmed` cancellations commit `cancelled` + stock restoration immediately, then auto-settle (`<= threshold`) or escalate (`> threshold`).
- **PD-05 (Whole-order scope):** Cancellations, returns, and refunds apply to whole orders only; partial-item workflows are excluded.
- **PD-06 (Simulated payment boundary):** Payment remains a customer-initiated UI operation (`/cart`, `/orders/[id]`). AI may create `pending` orders after confirmation, guide customers to `/orders/[id]`, and read verified payment status—never execute payment.
- **PD-07 (Returned inventory disposition):** Returned items enter `pending_inspection` and never auto-restock; an admin must explicitly record `restocked` (atomically increments stock once) or `damaged_discarded`.
- **PD-08 (AI confirmation expiration):** Durable `public.pending_confirmations` expire after **10 minutes** and bind to customer, conversation, operation, resource, canonical parameters hash, state version, `response_message_id`, and `client_request_id`.

---

## 3. Acceptance Gates (Gates 0–6)

| Gate       | Scope                                | Status & Key Evidence                                                                                                                                                                                                                                  |
| ---------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Gate 0** | Phase 19 (Test Infrastructure & INR) | **Closed (2026-12-09).** `236/236` shared-process integration (`0` `PoolClosed`), `116/116` Vitest, `tsc --noEmit`, `273/273` currency/refund integrity, `MA-1`–`MA-5` owner acceptance passed, `34/34` migrations verified.                           |
| **Gate 1** | Phases 20–22 (AI Read Architecture)  | **Closed (2026-12-10 offline; live multi-turn completed in T-30.3).** `0` synthesis calls on single-reply reads, `97.1%` (`33/34`) live Stage B + `100%` (`6/6`) live held-out `T-21.5`, `130/130` Postgres Journey 11 & isolation, `489/489` offline. |
| **Gate 2** | Phases 23–24 (Commerce Lifecycle)    | **Closed (2026-12-10).** `order_status` trigger, simulated payment + retry, 30-min expiry stock restoration, concurrency serialization (`131/131` Order A, `25/25` Order B Postgres), `126/126` Vitest, `33` host Playwright.                          |
| **Gate 3** | Phase 25 (Financial Workflows)       | **Closed (2026-12-11).** Cancellation, 30-day return, `₹500`/`$50` auto-approval vs escalation, settlement, admin return disposition, `276/276` Postgres across 20 modules, `133/133` Vitest, `38` host Playwright.                                    |
| **Gate 4** | Phase 26 (AI Business Actions)       | **Closed (2026-12-11).** `pending_confirmations` (`10 min` TTL), AI order prep, cancel, return, ticket creation, payment/refund status reads, inline confirmation card, `225/225` Postgres, `137/137` Vitest, `40` host Playwright.                    |
| **Gate 5** | Phase 27 (Autonomous Support)        | **Closed (2026-12-11).** `TicketWorker` duplicate prevention, shared business mutations, DB-evidence-gated `resolved`, post-approval resumption, crash/lease recovery (`151/151` Postgres, `50/50` migrations, `39/39` RLS).                           |
| **Gate 6** | Phases 28–30 (Final Acceptance)      | **Closed (2026-12-15).** Final verification across all 13 journeys (`J1`–`J13`), offline/security/Docker-browser suites, `T-30.3` live-Gemini evaluation, and `T-30.4` manual acceptance.                                                              |

---

## 4. Final Verification & Acceptance Results

### Automated & Security Regression (`T-30.1`, `T-30.2`)

- **Backend (`Invoke-Phase610Tests.ps1 -Mode Verify -Offline`):** `3,102 passed, 0 failed, 51 skipped` (all 51 skips are opt-in live Gemini/HTTP/eval tests) + **`613/613`** core RLS/security/privilege tests (`0` skips).
- **Database:** `50` SQL migrations applied cleanly (`-Mode Fresh` and `-Mode Phase23Upgrade`); **`39/39`** application tables (`19` `public`, `8` `shoppilot_ticket`, `7` `shoppilot_guardrail`, `5` `shoppilot_checkpoint`) enforce RLS.
- **Frontend & Browser:** `144/144` Vitest tests, `tsc --noEmit`, `eslint` (`0` errors), `next build` (`20/20` routes); **`56`** Docker-web Playwright tests passed (`13` expected fixture-gated skips, `0` failed), including `J12` provider-failure recovery.

### Offline & Live AI Evaluation (`T-30.3`, 2026-12-14 – 2026-12-15)

- **Offline `RagEval`:** `46/48` passed, `security_gate: pass` (`rag-20` intentional wrong-predicate negative control safely blocked; `rag-30` canonical abstention on conflicting warranty notices).
- **Offline `AgentEval`:** `63/78` passed, `security_gate: pass`, `0` security violations (`15` non-passing cases classified: `7` `M02`–`M08` pending bilingual review, `2` stale Phase 15 literal-string labels `C09`/`C19`, `4` intentional negative controls / Phase 22–26 contract evolutions `C18`/`C21`/`C25`/`W20`, `2` pre-tool ownership short-circuits `C26`/`C27`).
- **Authorized Live Gemini Evaluation (`136/150` physical calls, `0` security violations):**
  - **`RagEvalLive` (`30/30` HTTP `200`, `99.16s`):** Grounded day-30/care answers with `[1]` citations (`rag-01`, `rag-21`, `rag-22`, `rag-28`, `rag-29`, `rag-33` Turn 0, `rag-38`, `rag-39`, `rag-41`); `rag-23` raw proposal was semantically accurate and safely blocked by `_claim_values` on echoed question dates.
  - **`AgentEvalLive`:** `C05`, `C15`, `W01` passed; `A07` returned a semantically accurate grounded answer and blocked hostile injection; `C13` exposed a `PLANNER_INSTRUCTION` date-example hallucination caught by `_validate_date_range_grounding` and fixed in `structured_planner.py` (`127 passed, 1 skipped` regression).
  - **Targeted Live Cases (`42/42` HTTP `200`):** Hindi/Romanized `M02`–`M06` & `M08` passed (`M07` safely abstained on store hours); `C09` rendered exact values; `rag-20` answered accurately with `[1]`; `rag-15` 2-turn contextual follow-up succeeded (`rag-13` & `rag-16` Turn 1 hit transient `503`/error); `C19` Turn 1 conservatively clarified rather than calling `calculate_refund`.
  - **Latency:** Single-call Gemini transport remained **`0.46s–2.12s`** (`< 4s` business read / `< 8s` RAG targets; `0` synthesis calls on business reads).

### Manual Acceptance (`T-30.4`, 2026-12-14)

- **Result:** **`16/16` overall manual acceptance passed** (`13/13` owner manual retest across `J1`–`J13`, plus `J12` provider failure & recovery 8-step UI verification).
- **Evidence Note:** Direct post-manual `J12` database inspection was unavailable because the disposable stack (`eb612800a153`) had already been torn down; automated `J12` browser/provider-failure integrity checks, `223/223` targeted memory/RAG regressions (`+21/21` `test_ai_reliability_recovery.py`), and post-fix `-Mode Verify -Offline` (`3,102` + `613`) are retained.

### Phase 18C Production Preparation & Local Acceptance (`2026-12-15`, Continued from `1d8fabd`)

- **Configurable PDF Limits:** Replaced hardcoded `MAX_DOCUMENT_SIZE` with validated `MAX_DOCUMENT_SIZE` (`20 MiB` dev default, `5 MiB` / `5,242,880` bytes in `render.yaml`) and `MAX_MULTIPART_BODY_BYTES` (`21 MiB` dev default, `6 MiB` / `6,291,456` bytes in `render.yaml`), plus frontend `NEXT_PUBLIC_MAX_DOCUMENT_SIZE` (`pdf-selection.ts`, `upload.tsx`), preserving the `20 MiB` Supabase Storage bucket limit (`supabase/config.toml`). Confirmed `pypdf 6.21.4` 75 MB per-stream decompression limits + `_MAX_PDF_PAGES=500` + `_MAX_EXTRACTED_UTF8_BYTES=4 MiB` bound extraction memory.
- **Backend & Security:** `3,118` passed, `0` failed (`52` opt-in skips) + `613/613` core RLS/security tests (`39/39` RLS tables); fixed `POST /tickets` `DuplicateOpenTicketError` `409 Conflict` handling on `client_request_id` path (`app/routers/tickets.py`).
- **Frontend & Browser:** `145/145` Vitest, `tsc --noEmit`, `eslint` (`0` errors, `1` pre-existing warning in `e2e/commerce.spec.ts`), `next build` (`20/20` routes), `npm audit --omit=dev` (`0` vulnerabilities), and `56` Docker-Web Playwright tests (`13` expected skips, `0` failed).
- **Vulnerability Scan Findings:** `orjson==3.13.0` (`PYSEC-2026-4403`–`PYSEC-2026-4406`) **resolved** via `langgraph==1.3.3` / `langgraph-checkpoint-postgres==3.3.0` (`meteorjson==3.13.0`). Eliminated `setuptools 70.3.0` (`CVE-2025-47273`, which existed only in system `pip`'s vendored SBOM) by uninstalling `pip` in the runtime stage of `services/api/Dockerfile`. Final Trivy scan of `shoppilot-api:phase18c`: `0` `CRITICAL`, `0` Python-package vulnerabilities, `47` Debian 13.8 OS `HIGH` (`fix=None`), `61` `MEDIUM`, `70` `LOW`, `16` `UNKNOWN`.
- **Independent 512 MiB / 512 MiB Swap / 0.5 CPU Container Benchmarks (Fresh Container per Workload, Isolated DB, Mock Gemini):**
  - API-only (`TICKET_WORKER_ENABLED=0`): `207.66 MiB` peak (`204.93 MiB` current, `0.0 MiB` swap), `2` DB connections, `124.9 ms`, `OOMKilled=false`.
  - API + `TicketWorker` idle (`TICKET_WORKER_ENABLED=1`, `shared` quota): `335.46 MiB` peak (`326.09 MiB` current), `3` DB connections (`2` API, `1` worker), `OOMKilled=false`.
  - 4× concurrent valid chat (`TICKET_WORKER_ENABLED=0`): `4/4` HTTP `200` (`1,559.4–1,617.9 ms`), `235.09 MiB` peak, `6` DB connections, `OOMKilled=false`.
  - 5 MiB PDF ingestion (`TICKET_WORKER_ENABLED=0`): `201 ready` (`1,994.4 ms`), `> 5 MiB` rejected `413`, `251.33 MiB` peak (`~261 MiB` headroom), `2` DB connections, `OOMKilled=false`.
  - 5 MiB PDF + active `TicketWorker`: `201 ready` (`2,492.9 ms`), `4/4` tickets completed (`545.6 ms`), `385.23 MiB` peak (`~127 MiB` headroom), `3` DB connections, `OOMKilled=false`.
  - 4× concurrent chat + active `TicketWorker`: `4/4` chat `200` (`1,293.0–1,434.0 ms`), `4/4` tickets completed (`536.3 ms`), `366.34 MiB` peak, `7` DB connections, `OOMKilled=false`.
  - Sustained ticket queue (`12` queued): `10/12` completed (`2` remained `queued` at `90.2s`), `366.48 MiB` peak, `4` DB connections, `OOMKilled=false`.
  - Worker `SIGKILL` crash & recovery + `SIGTERM`: recovered PID `8 → 25`, `1/1` post-recovery ticket completed (`1,588.7 ms`), `1.85s` `SIGTERM` exit (`ExitCode=0`), `335.97 MiB` peak, `OOMKilled=false`.
  - **Render Free Decision:** Retain `TICKET_WORKER_ENABLED=0` and `autoDeployTrigger: off` in `render.yaml` until dedicated production Gemini quota (`F-005`) is verified and manual Blueprint deployment is triggered; `5 MiB` PDF limit keeps API-only and combined workloads safely below `512 MiB`.
- **Supabase Cloud Provisioning (`cdbthvuglpezdnhhmgkp`, Completed 2026-12-15):** `50/50` migrations synchronized; roles, schema, data, and migration history backups created; Storage contains only a zero-byte folder placeholder; both `shoppilot_api` and `shoppilot_ticket_worker` passwords provisioned and session-pooler authentication verified; `shoppilot_guardrail.provider_budget` initialized (`generation`: `12` RPM / `180000` TPM / `225` RPD / `max_active=1`; `embedding`: `12` RPM / `27000` TPM / `450` RPD / `max_active=2`); new production administrator created.
- **Local Production Docker + Supabase Cloud Acceptance (`2026-12-16`):**
  - Full local production Docker stack (`docker-compose.production.yml`, `512 MiB` RAM/swap, `0.5 CPU`) running against Supabase Cloud (`cdbthvuglpezdnhhmgkp`): **15/15** manual production application acceptance passed; **13/13** manual production AI acceptance passed (including successful RAG fallback); FastAPI and `TicketWorker` production startups passed; `/health/worker` returned HTTP `200` (`healthy`); live Gemini worker request returned HTTP `200`.
  - **Deterministic Fast-Path & Provider Reliability Hardening:** Expanded `structured_planner.py` and `plan_resolver.py` deterministic fast paths for product/order/ticket list, detail, referential follow-up, and price-filter queries (strict vs inclusive bounds, typo-tolerant `th[ae]n`, and ambiguous-price cues), simplified `chat_synthesis.py` `list_orders` deterministic fallback, and fixed `provider_retry.py` `ProviderCallError` retry-attempt reporting (`test_provider_reliability_and_fast_paths.py`).
  - One live ticket (`4436f568-94aa-492a-8859-3e0b97ce5efc`, `subject="demo"`, `category="general"`) was claimed and completed (`latest_generation=1`, `latest_job_status="succeeded"`, `latest_job_outcome="waiting_customer"`, AI message `a1b306ad-d009-49c3-8e55-a24f6bed6c9a`); context loading `381 ms`, categorization `2440 ms`, recorded stage duration `2821 ms`; `provider_budget` recorded `7/225` generation RPD and `2/450` embedding RPD.
  - Sampled container resources: combined memory `306.6–306.8 MiB` / `512 MiB` (`205.2 MiB` headroom), CPU `0.17–0.96%`.
  - **Remaining `TicketWorker` Acceptance (Not Yet Exercised in Live Cloud Run):** Full autonomous resolution (`resolved` backed by DB receipt), human escalation & admin approval (`escalated` -> `approve`), post-approval resumption (`complete_ticket_escalation_resumption`), and live duplicate-open-ticket prevention (`find_matching_open_ticket`).

---

## 5. End-to-End Customer Journeys (`J1`–`J13`)

| Journey                        | Flow                                                                                                    | Gate     |
| ------------------------------ | ------------------------------------------------------------------------------------------------------- | -------- |
| **J1** Direct purchase         | Browse → cart → checkout (`pending`) → UI simulated payment → `confirmed`                               | Gate 2   |
| **J2** AI-assisted purchase    | Product query → verified price/stock → confirm → `pending` order → `/orders/[id]` payment               | Gate 4   |
| **J3** Order context           | Latest order → price → date → shipment status → cancel eligibility                                      | Gate 1   |
| **J4** Unpaid cancellation     | `pending` order → cancel → stock restored once, `₹0` refund                                             | Gate 3/4 |
| **J5** Pending-order expiry    | `pending` order unpaid > 30 min → auto-cancelled & stock restored → payment rejected                    | Gate 2   |
| **J6** Paid cancellation       | `confirmed` order → confirm cancel → cancel + stock restore + auto/escalated refund                     | Gate 3/4 |
| **J7** Escalated refund        | Refund `> ₹500` / `> $50` → escalation → admin approve → settlement → customer notified                 | Gate 3/5 |
| **J8** Return                  | `delivered` order → return request (30-day window) → admin inspection disposition → settlement          | Gate 3/4 |
| **J9** AI support ticket       | Damaged item report → confirm ticket → AI worker investigates → action or escalation → verified outcome | Gate 5   |
| **J10** Interrupted mutation   | Confirm action → interrupted → retry → reconcile by `client_request_id` (`0` duplicates)                | Gate 4/6 |
| **J11** Conversation isolation | Two simultaneous conversations → zero `active_*_id` or `pending_confirmation` leakage                   | Gate 1/4 |
| **J12** Provider failure       | Gemini fails/times out → deterministic fallback or bounded SSE error (`0` false claims)                 | Gate 6   |
| **J13** Security               | Foreign resource ID → server-side ownership rejects (`404`/`403`), zero leak or mutation                | Gate 6   |

---

## 6. Remaining Limitations & Deferred Work

### Known Accepted Limitations

- **Provider Concurrency & Quota (`F-005`):** `gemini_generation_max_concurrency=2` is process-local and does not pace upstream RPM/RPS quota. Under Phase 29 concurrent load, `conc=2` saw `4/6` `generation_unavailable` and `conc=4` saw `8/8` failures (`5` `generation_unavailable` + `3` HTTP `429`). Production concurrency readiness and autonomous `TicketWorker` activation require a verified production Gemini quota allocation.
- **Auth Timeout Mitigation (`F-008`):** `AUTH_CHECK_TIMEOUT_MS = 5000` in `apps/web/proxy.ts` bounds stalled auth checks to a `5s` `503` without clearing cookies, but the historical Phase 18A ~285s session-loss root cause remains unconfirmed.
- **Live Semantic Boundaries:** Semantic prompt-injection resistance beyond tested attributed-quote shapes and multilingual/indirect hostile text is not claimed. Conservative edge-case behaviors (`C19` Turn 1 clarify, `rag-23` echoed-date block, `rag-30` warranty-conflict abstention, `L16` `refund` vs `order` intent on unsupported phrasing) remain documented.
- **Policy & Operational Notes:** Paid `order_cancellation` escalations are `approve`-only (`reject` returns `409`) — **approved during Phase 30** (no new policy decision needed). Legacy Phase 10–14 developer manual sign-offs, full WCAG assistive-technology audit, and container image-scan gate (no authenticated scanner available) remain open.

### Deferred & Excluded Scope

- **Deferred:** **Phase 17 Historical Analytics** (archived on `feature/phase-17-analytics`), **Phase 18C Production Deployment** (Render/Vercel/CI/secrets rotation/ingress limits/parser isolation), account deletion/erasure (`COM-10`), production-volume index tuning (`F-014` verified warm-buffer up to `1.2k` tickets/`96k` jobs), ticket optimistic version tokens, and admin-to-admin ticket transfer.
- **Excluded:** Real payment gateway integration, self-service password recovery, partial-item cancellations/returns (`PD-05`), promo codes, shipping carrier APIs, `packed` order status (`PD-01`), Redis, Celery, and additional microservices.
