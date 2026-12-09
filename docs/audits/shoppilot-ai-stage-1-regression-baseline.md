# ShopPilot AI — Stage 1: Regression Baseline and Test-Lifecycle Investigation

**Report Date:** 2026-12-09  
**Git Baseline:** Branch `main`, Commit `10477ef` (`feat(web): complete Phase 18A interactive frontend redesign`) + uncommitted Phase 18B, `chat_synthesis.py`, `rag_policy.py`, and Shopping Cart / Order Creation working-tree changes  
**Scope:** Preliminary Gate verification for Stage 1. No application source code, database migrations, test files, or `docs/roadmap.md` were modified.

---

## 1. Executive Summary

In Stage 0, an 8-module disposable-stack integration run reported **164 passed, 72 failed**, with failures concentrated in `test_phase_9_memory.py`, `test_phase_12_queue.py`, `test_phase_13_escalation_review.py`, and `test_phase_13_human_decisions.py` showing `JWT verification refused: shutdown in progress`, `PoolClosed`, and HTTP `503 Service Unavailable`.

In Stage 1, all four affected modules—plus `test_phase_10_graph.py`—were rerun in **independent pytest processes** using the existing `Invoke-Phase610Tests.ps1 -Mode Targeted -Offline` disposable-stack procedure.

- **Independent-Process Result:** **165 passed, 0 failed** across the 5 modules (`test_phase_9_memory.py`: 24/24, `test_phase_10_graph.py`: 53/53, `test_phase_12_queue.py`: 19/19, `test_phase_13_escalation_review.py`: 28/28, `test_phase_13_human_decisions.py`: 41/41).
- **Root Cause:** **Test-harness lifecycle conflict**, not an application runtime defect. `services/api/tests/conftest.py` provides a `session`-scoped `client` fixture (`with TestClient(app) as test_client:`), while `services/api/tests/test_b3_product_chat_integration.py` (lines 188, 227, 250) and `services/api/tests/test_phase_7_chat_units.py` (line 264) directly instantiate `with TestClient(app) as client:` on the singleton `app`. Exiting those nested `TestClient(app)` blocks triggers `lifespan(app)` shutdown mid-session, closing `app.state.db` (`PoolClosed`), `checkpoint_pool`, `provider_limiters`, and `_auth_executor` (`BoundedExecutorClosed`). All subsequent tests in the same pytest process inherit the shut-down resources.
- **Reliability Verdict:** **The regression baseline is reliable for architecture and implementation planning**, provided affected integration suites are run either in independent processes or after remediating the nested `TestClient(app)` lifecycle conflict.

---

## 2. Current Git Baseline

| Attribute | Verified Value |
|---|---|
| **Branch** | `main` |
| **HEAD Commit** | `10477ef` |
| **Working Tree** | Dirty (preserved untouched): Phase 18B frontend/backend/test updates, `chat_synthesis.py`, `rag_policy.py`, Shopping Cart & Order Creation (`20261208100000_shopping_cart_and_order_creation.sql`), plus `docs/audits/` |
| **Migrations** | 32 `.sql` files in `supabase/migrations/` |

---

## 3. Independent-Process Integration Rerun Results

Each module was executed via:
```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "& .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Targeted -Offline -TestPath @('<module>')"
```
Each invocation provisioned a fresh isolated Supabase stack on loopback `127.0.0.1:55321` / `55322`, applied all 32 migrations, ran pytest in an independent Python process, verified zero-residue/RLS invariants, and tore down all containers and volumes cleanly.

| Module | Test Cases Executed | Stage 0 Shared-Process Result | Stage 1 Independent-Process Result | Remaining Failures | Origin of Stage 0 Failure |
|---|---|---|---|---|---|
| `tests/test_phase_9_memory.py` | 24 | Failed (`503` / `PoolClosed` / auth shutdown) | **24 passed** (`22.76s`) | **0** | Test infrastructure (prior `TestClient(app)` shutdown) |
| `tests/test_phase_10_graph.py` | 53 | Passed (no `client` fixture; uses compiled graph/mocks) | **53 passed** (`2.58s`) | **0** | N/A |
| `tests/test_phase_12_queue.py` | 19 | Failed (tests using `client` hit `503` / `PoolClosed`) | **19 passed** (`7.37s`) | **0** | Test infrastructure (prior `TestClient(app)` shutdown) |
| `tests/test_phase_13_escalation_review.py` | 28 | Failed (`503` / `PoolClosed` / auth shutdown) | **28 passed** (`2.54s`) | **0** | Test infrastructure (prior `TestClient(app)` shutdown) |
| `tests/test_phase_13_human_decisions.py` | 41 | Failed (`503` / `PoolClosed` / auth shutdown) | **41 passed** (`12.60s`) | **0** | Test infrastructure (prior `TestClient(app)` shutdown) |
| **Subtotal (5 rerun modules)** | **165** | Mixed (72 failures across modules) | **165 passed, 0 failed** | **0** | **100% test-harness lifecycle** |

*(Note: The other three modules from Stage 0—`test_cart_and_orders.py`, `test_b3_product_chat_integration.py`, and `test_admin_overview.py`—totaled 71 tests and passed in Stage 0; `test_b3_product_chat_integration.py` ran second and triggered the mid-session shutdown.)*

### Corrected Baseline Summary
Combining Stage 0 verified offline/frontend/other suites with Stage 1 independent-process integration reruns:
- **Frontend (`apps/web`):** `14` test files, `108` Vitest tests passed; `npx tsc --noEmit` passed.
- **Backend Offline Unit & Reliability:** `395` passed (`5.94s`).
- **Disposable-Stack Targeted Integration (8 modules, 236 tests):**
  - Stage 0 combined run: `164 passed, 72 failed` (all 72 attributable to shared-process lifespan teardown).
  - Stage 1 independent-process verification of the 5 affected/subsequent modules: **165 passed, 0 failed**.
- **Genuine Application Failures Remaining:** **0** in the tested suites.

---

## 4. Test-Lifecycle Findings

### Exact Mechanism of Failure
1. `services/api/tests/conftest.py` (lines 246–250) defines a `session`-scoped fixture:
   ```python
   @pytest.fixture(scope="session")
   def client():
       _require_test_database()
       with TestClient(app) as test_client:
           yield test_client
   ```
   Entering `TestClient(app)` runs `app.main:lifespan(app)` once for the entire pytest session, initializing `app.state.db`, `checkpoint_pool`, `app.state.provider_limiters`, `app.state.chat_graph`, `auth_executor`, `cpu_executor`, and storage executors.
2. `services/api/tests/test_b3_product_chat_integration.py` (lines 188, 227, 250) creates **additional** `with TestClient(app) as client:` context managers directly against the same global `app` instance inside individual test functions. (`services/api/tests/test_phase_7_chat_units.py` line 264 has the same pattern.)
3. When `test_b3_product_chat_integration.py` exits `with TestClient(app) as client:`, Starlette invokes `lifespan(app)`'s `finally:` block (`services/api/app/main.py#L145-L165`), which:
   - Closes `app.state.db` (`PoolClosed`) and `checkpoint_pool`
   - Closes `limiters`, `cpu_executor`, `storage_executors`
   - Calls `close_auth_executor()`, setting `_auth_executor` to closed so subsequent `get_current_user` calls fail with `BoundedExecutorClosed` (`"JWT verification refused: shutdown in progress"` → HTTP `503`).
4. Because the session-scoped `client` fixture in `conftest.py` never re-enters `lifespan(app)`, every subsequent test module in the same pytest process that uses `client` or `app.state.db` fails with `503` / `PoolClosed`.

### Application vs. Test-Infrastructure Classification
- **Restricted to Test Harness:** In `services/api/app/auth.py#L132-L138`, `start_auth_executor()` explicitly resets a previously closed `_auth_executor` when a new `lifespan(app)` starts, and `init_db(app)` opens a fresh pool. In production (single Uvicorn worker, single lifespan), `lifespan(app)` runs once from startup to process shutdown.
- **No Application Lifespan Defect Found.**

---

## 5. Remaining Verification Blockers

1. **Live Gemini API Benchmarks:** Not executed (no authorized live-provider budget; `-Offline` mode intentionally clears `GEMINI_API_KEY`). Live P50/P95 wall-clock latency and semaphore queuing remain unmeasured.
2. **Phase 18A Session-Loss Incident (F-008):** Historical ~285s hang (`docs/roadmap.md#L147-L153`) remains un-reproduced in current code; requires targeted Playwright stress/network-fault investigation if it recurs.
3. **Full 1,526+ Test Suite & Playwright E2E:** Only the targeted integration modules were rerun in Stage 1.

---

## 6. Required Test-Infrastructure Remediation (Prerequisite for Implementation)

Before running multi-module integration suites in a single pytest process during implementation:
1. **Eliminate nested `TestClient(app)` on the global `app`:** Update `services/api/tests/test_b3_product_chat_integration.py` (lines 188, 227, 250) and `services/api/tests/test_phase_7_chat_units.py` (line 264) to either:
   - Use the shared `client` fixture from `conftest.py` (preferred), **or**
   - Pass `TestClient(app)` without context-manager lifespan teardown when the session fixture already owns lifespan, **or**
   - Make the `client` fixture module-scoped (or use a dedicated `app` factory per isolated test).
2. **Add a CI/conftest guard (optional):** Fail fast or warn if `app.state.db` is closed while `conftest.client` is active.

---

## 7. Readiness Conclusion

**Yes — the regression baseline is sufficiently reliable for target architecture specification and subsequent implementation**, with **0 genuine application failures** in the rerun integration modules and a clear, isolated test-harness remediation prerequisite.
