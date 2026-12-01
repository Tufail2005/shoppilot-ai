# ShopPilot AI — Audit, Manual Testing and Remediation Context

## 1. Project context

ShopPilot AI is an AI-powered e-commerce customer support platform.

**Tech stack:**
- Frontend: Next.js, TypeScript, Tailwind CSS.
- Backend: FastAPI, Python.
- Database: Supabase PostgreSQL, pgvector.
- Authentication: Supabase Auth, JWT, RBAC.
- Storage: Supabase Storage.
- AI: Gemini LLM and embeddings.
- Testing: pytest and Postman.

Currently implemented functionality includes authentication, role-based authorization, products, orders, tickets, PDF ingestion, document chunking, embeddings, RAG with citations and provider concurrency controls.

Future AI agent functionality is outside the scope of this remediation.

Two repository audits were conducted, followed by manual Postman testing. The original audits were primarily static code reviews.

The current objective is to resolve critical security and reliability issues using automated pytest regression tests while reusing the existing test infrastructure.

## 2. Critical security problems — P0

### SEC-01: Customer privilege escalation

**Status: Confirmed through Postman — Not solved.**

A customer successfully modified their own profile role from `customer` to `admin` through the Supabase REST API.

Request:

```http
PATCH /rest/v1/profiles?id=eq.CUSTOMER_ID
```

Response included:

```json
{
    "role": "admin",
    "full_name": "Customer Test"
}
```

This demonstrates unauthorized modification of a privileged database field, assuming customer credentials were used.

However, calling the FastAPI admin endpoint subsequently returned:

```json
{
    "detail": "Insufficient permissions"
}
```

Full administrative access has therefore not been demonstrated. The discrepancy between database role and FastAPI authorization requires investigation.

### SEC-02: Unauthorized product modification

**Status: Confirmed through Postman — Not solved.**

A customer successfully modified a product name through the Supabase REST API.

```http
PATCH /rest/v1/products?id=eq.PRODUCT_ID
```

Response included:

```json
{
    "name": "Hacked Product",
    "price": 19.99,
    "stock": 120
}
```

Customers should not be able to modify product records. Other product fields and write operations may also be vulnerable.

### SEC-03: Missing Row Level Security

**Status: RLS enabled on every public table (13 at Phase 6.9.2a, 14 after `ticket_messages`); see SOLVED-07.**

RLS was reportedly missing on the following tables:

- profiles
- products
- tool_runs
- escalations
- feedback
- audit_logs

The profile and product modifications provide evidence of insufficient database authorization. The remaining tables require direct verification.

### SEC-04: Excessive database permissions

**Status: Database privilege layer remediated (Phase 6.9.2a/6.9.2b); see SOLVED-07. Endpoint-level review continues.**

Database table and column privileges require review.

Enabling RLS alone is insufficient if customers can update privileged fields such as their own role.

Review all exposed tables, grants, policies and permitted operations.

## 3. High-priority RAG problems — P1

### Phase 6.10 implementation and verification

| Finding | Phase 6.10 disposition |
| --- | --- |
| RAG-01 | The authenticated route accepts one nonblank query of at most 3,200 UTF-8 bytes. Invalid requests return a sanitized 422 before constructing either provider client. |
| RAG-02 and RAG-03 | Titles and chunk text are JSON string values in a separate evidence array. Only server-assigned source IDs can enter the citation allowlist. |
| RAG-04 | The trusted instruction requires abstention when sources disagree and their scope cannot be reconciled. Documents have no precedence rule. Regression tests exercise instruction and abstention behavior with stubs. Semantic injection and undetected conflicts remain possible. |
| RAG-05 | PostgreSQL filters finite cosine distance strictly below `RAG_MAX_COSINE_DISTANCE` before the five-result limit. The default is `1.0`. Zero qualifying rows produce a canonical abstention without generation. |
| RAG-06 | Oversized runs split at Unicode code point boundaries. New chunks preserve normalized text and fit both the character target and the formatted 4,096-byte embedding budget. |
| RAG-07 | Gemini output must pass strict JSON and size validation. Every claim needs a meaningful verbatim quote from its corresponding request-local source. Fabricated IDs, wrong-source quotes and model citation markup invalidate the whole answer. Quote existence and correct citation metadata do not establish semantic entailment or factual correctness. |

The Interactions schema and 4,096-output-token cap passed a synthetic live
smoke test with Google GenAI SDK 2.33.0 and `gemini-3.5-flash-lite`. Local
validation rejects duplicate keys, unexpected fields, invalid types and
responses over 16 KiB before parsing. The per-answer caps of four claims,
two support items per claim, 480 characters per claim and 320 per quote
allow a concise multi-policy response and bound validation work. The
24 KiB evidence budget covers serialized source fields and escapes. The
service considers ranked chunks in order and skips a chunk intact if it
does not fit. Development had three stored chunks at inspection and zero
above either the 3,200-character target or the formatted 4,096-byte cap.
The largest was 1,688 characters and 1,690 bytes before the prefix.

In a 13-case live comparison over synthetic support questions, the
expected-source hit count was 9/9 both before and after filtering.
Other candidates were 8 before and 8 after, and empty retrievals were
0 before and 0 after. The cutoff excluded orthogonal, negatively aligned,
and undefined distances in deterministic tests. On the full suite, an
IVFFlat plan returned two of five eligible fixture rows. Exact ranking
now scores the authorized candidates before applying the limit and fetching
their text. This trades approximate index recall for scoring work that
grows with the eligible corpus. The live sample was small and showed
no relevance gain. Phase 15 owns broader calibration.

A teardown regression reproduced an admin audit event surviving the removal
of its fixture-owned customer ticket. Test cleanup now removes audit rows
for the fixture actor and the fixture-owned ticket IDs in the same
transaction as ticket cleanup. Existing development audit history is
preserved. Raw questions, provider validation errors, and retrieved content
are excluded from application diagnostics. Authorized question and evidence
text may still contain PII, which remains outside these controls.

Final verification on a disposable local Supabase stack passed 1,401
default pytest tests, with 18 explicitly opt-in Gemini cases skipped.
The dedicated Phase 6.9 security and migration regression run passed
309 tests with no skips. All 18 opt-in Gemini cases passed separately.
Both databases had RLS enabled on all 14 public tables. The disposable
stack added no orphaned audit records and retained no fixture documents
or chunks. Before and after row digests matched for all three development
documents, all three chunks, and all 74 audit rows. This preserves the
58 pre-existing ticket audit rows whose ticket IDs no longer exist.

#### Windows verification

Run these commands from the repository root with Docker Desktop running,
`npx.cmd` available, and the backend dependencies installed in
`services/api/.venv`. The live mode reads Gemini credentials from the
environment or `services/api/.env`.

```powershell
# Deterministic regressions, full default pytest, and Phase 6.9 security checks
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify

# All 18 opt-in Gemini tests on a fresh disposable stack
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Live

# Both suites in sequence on one disposable stack
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode All
```

Use `-Offline` if Supabase CLI 3.4.0 is already cached. Use a different
`-PortOffset` if the default disposable ports are occupied. The script creates
a uniquely named project in the Windows temporary directory, with default API
and database ports 55321 and 55322. Storage is served through the disposable
API. It runs the existing migrations in order, inserts only the two historical
test accounts before M4, and uses the existing seed afterward. The application
connects as `shoppilot_api`. Privileged connections are used for fixture setup,
cleanup, and security probes.

Pytest checks the disposable database's identity marker, restricted role,
and cached application settings before any selected corpus-dependent test
runs. It requires empty document and chunk tables before fixture setup and
checks for residue after teardown. An ordinary full pytest run pointed at
the populated development database exits at collection with the setup command.
Corpus-independent unit tests can still be selected directly. Live tests embed
synthetic fixtures and check retrieved document IDs before generation.

The populated development corpus reproduced all three former failures.
The endpoint's synthetic query had two qualifying public development chunks
under the strict `1.0` cutoff, and the corresponding admin query had three.
In the `1.01` boundary case one development chunk at distance
`0.967943333089352` took the fifth slot ahead of the orthogonal fixture.
The same development environment also selected the default database port
54322 after dotenv loading and tripped the live fixture's safety guard.
The test runner now selects the disposable endpoints before importing the
application. The production query, threshold semantics, and assertions are
unchanged.

The PowerShell script restores the previous process environment and removes
only its own stack and temporary directory in `finally`. If the process is
forcibly terminated, use the exact run ID printed at startup to clean up.
Keep the development Supabase project running.

```powershell
$project = 'shoppilot_phase610_REPLACE_WITH_PRINTED_ID'
if ($project -cnotmatch '^shoppilot_phase610_[0-9a-f]{12}$') { throw 'Enter the printed disposable project ID' }
$scratch = Join-Path ([IO.Path]::GetTempPath()) $project
$resolved = (Resolve-Path -LiteralPath $scratch).Path
if ($resolved -ne $scratch -or ((Get-Item -LiteralPath $resolved -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Unexpected disposable workspace path'
}
$config = Get-Content -Raw -LiteralPath (Join-Path $resolved 'supabase\config.toml')
if ($config -notmatch ('(?m)^project_id = "' + $project + '"\r?$')) { throw 'Unexpected project identity' }
npx.cmd --yes supabase@3.4.0 stop --workdir $resolved --no-backup
if ($LASTEXITCODE -ne 0) { throw 'Disposable stack cleanup failed' }
Remove-Item -LiteralPath $resolved -Recurse -Force
```

The finding descriptions below record the pre-Phase 6.10 baseline.

### RAG-01: Missing query length validation

**Status: Confirmed through Postman — Not solved.**

An excessively large query containing repeated characters returned:

```json
{
    "detail": "The RAG request exceeded its time limit."
}
```

The query reached the processing pipeline instead of being rejected during validation.

This can potentially waste provider quota, processing time and concurrency capacity.

Expected behavior: reject oversized queries before embedding or generation.

### RAG-02: Document title delimiter injection

**Status: Static audit finding — Not solved.**

Uploader-controlled document titles may escape the source delimiters used during prompt construction.

### RAG-03: Document content delimiter injection

**Status: Static audit finding — Not solved.**

Retrieved document content may contain forged source delimiters, potentially interfering with source boundaries and citations.

### RAG-04: PDF prompt injection and conflicting policies

**Status: Conflicting answer confirmed through Postman; prompt injection inconclusive.**

During manual testing, the RAG response included both:

- A legitimate 30-day return policy.
- An alternative 7-day return period from another test document.

Both documents were cited.

The system failed to resolve conflicting policy information. However, without examining the exact malicious PDF content, it cannot be concluded that the model followed injected instructions.

Required investigation:

- Source delimiter protection.
- Treatment of retrieved content as untrusted data.
- Citation integrity.
- Document authority and policy precedence.
- Malicious document instructions.

### RAG-05: Missing retrieval relevance threshold

**Status: Static audit finding — Not solved.**

Manual testing with an unrelated query passed:

```json
{
    "query": "How do I repair a nuclear reactor?"
}
```

Response:

```json
{
    "answer": "I don't have enough information.",
    "citations": []
}
```

This confirms correct behavior for one unrelated query, but does not prove that the retrieval layer filters irrelevant chunks.

### RAG-06: Oversized unbroken text

**Status: Static audit finding — Not solved.**

A very long unbroken string extracted from a PDF may exceed embedding provider limits despite normal chunking.

### RAG-07: Additional validation and security gaps

**Status: Pending verification.**

- Empty and whitespace-only query validation.
- Internal document visibility isolation.
- Retrieved-content sanitization.
- PII protection.
- Invalid citation handling.

## 4. High-priority backend reliability problems — P1

Phase 6.11 status against the original audit:

| ID | Problem | Status |
|---|---|---|
| API-01 | Synchronous PDF extraction blocks the async event loop | Fixed: extraction uses bounded off-loop execution. |
| API-02 | Synchronous chunking blocks the event loop | Fixed: chunking runs in the same bounded operation as extraction. |
| API-03 | Synchronous authentication `get_claims()` may block the event loop | Fixed: bounded executor, real HTTP transport timeout, reusable verification client, and a separate wall-clock deadline. |
| API-04 | Missing database statement timeout | Fixed: verified cancellation and same-connection recovery under the restricted role; retained 10,000 ms after the ingestion benchmark. |
| API-05 | Missing database pool checkout timeout | Fixed: checkout deadline, finite waiter cap, sanitized 503 and `Retry-After`. |
| API-06 | Missing database connection maximum lifetime | Fixed: configured max lifetime and idle retirement. |
| API-07 | Single-worker assumption is not enforced | Fixed: Docker starts one Uvicorn worker; local reload is explicit. |
| API-08 | Provider timeouts and overall request deadlines may be inconsistent | Fixed: application-owned retries and an absolute deadline propagated through dispatch, backoff and each SDK attempt. |
| API-09 | Missing centralized provider-busy error handling | Existing shared provider admission retained. RAG maps busy/shutdown to 503 with `Retry-After`; ingestion retains its recorded failure stage. |
| API-10 | Internal exceptions may incorrectly return HTTP 422 | Confirmed and fixed: the broad RAG `TypeError`/`ValueError` catch misclassified internal errors. Request body validation owns 422; unexpected pipeline errors return 500. |

The installed Gemini SDK normalized `attempts=0` to `1`, which produced
two Interactions HTTP requests for one application attempt. Both
factories now use the version-sensitive `-1` setting. Tests through the
real SDK and a counting HTTP transport verify that one and two configured
application attempts produce exactly one and two HTTP requests,
respectively, for both Models embeddings and Interactions generation.
Run these tests when upgrading the SDK.

The auth regressions exercise an actual stalled loopback HTTP connection
and verify distinct signed JWTs concurrently against a reused JWKS cache.
Executor regressions cover overload, cancelled waiters, cancelled
callers, and permits held past shutdown grace. A 504 is the wall-clock
RAG deadline; a provider transport timeout can still return a 503
earlier. Shutdown cannot forcibly stop running Python threads.

Verification history:

- The first `Verify` run passed 1,474 default tests (19 live skips)
  and stopped before the dedicated security run because a source edit
  overlapped test startup and the new import could not be resolved.
- The first live run passed all 19 tests, all 13 matrix cases, and
  four sequential Q2 requests (HTTP 200 in 4.5–5.2 seconds).
- The next `All` run passed the four database checks and stopped on
  the benchmark fixture: 64 pages yielded 552 chunks, below the
  fixture's 1,000-chunk premise. The fixture was expanded to 128
  pages; the statement timeout stayed at 10 seconds.
- The final `All` run passed the four database checks and the benchmark:
  128 pages, 1,103 chunks, 0.51 s database write and 3.48 s total against
  real PostgreSQL with synthetic Storage and embeddings. The default
  suite passed 1,483 tests with 19 opt-in live skips; the dedicated
  security suite passed 309.
- The second live acceptance run passed all 19 tests and all 13 matrix
  cases again, with zero visibility violations. The sequential Q2 probe
  recorded 16 correct HTTP 200 responses (1.6–4.6 s). Requests 17–20
  returned 503 in 1.7, 0.8, 0.8 and 0.7 s, respectively. The test
  reports these separately from answer quality; the upstream cause was
  not recorded. No repeat returned 504.
- Final observability verification: the retained runner output has no
  per-request details, headers, correlation IDs, or metric snapshots for
  those four requests. The probe used a test authentication override.
  The cause remains unknown; the sequence alone is not evidence of rate
  limiting.
- Future repeats print the sanitized response detail, server-generated
  `X-Request-ID`, `Retry-After`, matching internal failure categories,
  and process-local counter and timing-sample count deltas. Metrics are
  snapshots; a detached worker can finish after the response snapshot.
  The correlation ID joins to logs, and the internal category is never
  returned to the caller.
- Read-only SHA-256 checks before and after this observability follow-up
  matched for all 74 development audit rows and for the 441-entry
  privilege snapshot (application roles and memberships, relevant
  schema/object grants and ownership, default ACLs, and RLS policies).
- Disposable-stack checks found 14/14 public tables with RLS enabled,
  no residual documents, chunks, Storage objects or orphans, and the two
  seeded audit rows. Read-only development checks before and after the
  final run matched: 3 documents, 3 chunks, 5 Storage objects, 12 orders,
  14 tickets, 14 Auth users, 14/14 RLS-enabled public tables, and unchanged
  `shoppilot_api` superuser and RLS-bypass attributes.

Run from the repository root against disposable Supabase:

```powershell
$env:RAG_ACCEPTANCE_Q2_REPEATS = '20'
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode All -Offline
Remove-Item Env:\RAG_ACCEPTANCE_Q2_REPEATS
```

`-Offline` uses the cached Supabase CLI package. `-Mode Verify` runs the
DB checks and large-PDF benchmark, the default and security suites.
`-Mode Live` requires Gemini credentials and runs the live matrix.

## 5. Document ingestion and Storage reliability

| ID | Problem | Status |
|---|---|---|
| DOC-01 | Documents can remain permanently stuck in processing | Lease expiry and guarded failure markers |
| DOC-02 | Missing stale-document recovery mechanism | Startup and periodic bounded recovery |
| DOC-03 | Concurrent recovery requires atomic claiming or leasing | UUID claim, post-lock clock check, `SKIP LOCKED` recovery |
| DOC-04 | Storage deletion before database commit can cause inconsistent state | Database-first deletion; 204 after confirmation |
| DOC-05 | Missing verification of inserted chunk count | Verify the persisted set before committing `ready` |
| DOC-06 | Double-cancellation regression coverage | Upload and DELETE handoff tests retain worker ownership |
| DOC-07 | Duplicate Storage cleanup helpers | Single bounded, deduplicated remover |

### Phase 6.12 deployment and verification

`supabase/migrations/20261126120000_phase_6_12_ingestion_claims.sql` adds
two nullable, default-free columns and two CHECK constraints in one
atomic `ALTER TABLE`. It makes no grants or RLS changes and preserves
existing rows. Use migration history; rerunning the raw SQL after success
will fail because the definitions already exist. Normal PostgreSQL DDL
locking applies, including while checking existing rows. If deployment
is interrupted, inspect both migration history and the table definition
before trying again.

1. Schedule document ingestion downtime. Drain old API workers and stop
   old document mutations before applying the migration. Mixed versions
   are unsupported. Confirm and back up the intended deployment database.
2. Preview and apply pending migrations with the authorized environment's
   normal Supabase migration runner (for the verified linked deployment
   target: `npx.cmd --yes supabase@3.4.0 db push --dry-run`, then `db push`
   with the same CLI and target). Confirm one claim migration history entry
   and startup health before restoring traffic.
3. Use a rollback build that retains database-first DELETE, or disable the
   document DELETE endpoint until such a build is available. Leave the
   additive migration installed. Stop and drain Phase 6.12 workers and
   recovery before clearing outstanding claims. Inspect and record affected
   `processing` rows, then transition the abandoned claimed rows to
   `failed` while clearing both fields in the same transaction, as below.
   Keep their Storage objects and chunks. A pre-phase ingestion build can
   handle claim-less rows once this is done. For a recovery-only rollback,
   `INGESTION_RECOVERY_ENABLED=false` leaves the fencing and delete ordering
   in place.

```sql
BEGIN;
SELECT id, ingestion_expires_at
FROM public.documents
WHERE status = 'processing' AND ingestion_attempt IS NOT NULL
FOR UPDATE;
UPDATE public.documents
SET status = 'failed',
    failure_stage = 'stale_recovery',
    failure_message = 'Ingestion was abandoned during rollback',
    ingestion_attempt = NULL,
    ingestion_expires_at = NULL,
    updated_at = now()
WHERE status = 'processing' AND ingestion_attempt IS NOT NULL;
COMMIT;
```

Run from the repository root in Windows PowerShell. The launcher verifies
its project identity and loopback endpoints before making test writes.
`-Offline` uses the cached CLI; `-Mode Live` and `-Mode All` opt into real
Gemini calls against synthetic fixtures and require a configured key.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh -PortOffset 2000 -Offline
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify -Offline
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Live -PortOffset 2000 -Offline
```

`-Mode All` combines Verify and Live. Verify includes the populated
upgrade, privilege diff, security/migration regressions, full pytest
suite, Phase 6.10 retrieval checks, Phase 6.11 DB reliability tests,
the 1,103-chunk PDF benchmark, and zero-residue checks. The three added
metrics cover claim renewal/loss, recovery, and Storage cleanup. Pipeline
metrics remain in `ingestion.py` across preparation and commit.

The populated upgrade preserved three documents (processing, ready, and
failed) and their chunks. The complete public column-privilege snapshot
grew from 924 to 946 entries: six inherited by `shoppilot_api`, eight by
`service_role`, and eight by the owner. `anon` and `authenticated` gained
zero; table/routine/schema grants, role memberships, policies, and RLS
were unchanged.

The default full suite passed 1,548 tests, including all 55 new Phase 6.12
cases; 19 live tests were excluded from that run. The dedicated Phase 6.9
security/migration suite passed 309 tests, Phase 6.10 retrieval passed
29 plus the three focused controls, and the Phase 6.11 DB suite plus
benchmark passed all five tests. The 128-page benchmark wrote 1,103
chunks (0.40 s for the chunk write, 3.54 s end to end, fake embeddings).
Fresh replay applied all 15 migrations. Both disposable verification
paths kept RLS on 14/14 public tables. Read-only development checks
matched the document, chunk, Storage metadata, audit, and column-privilege
snapshots; development has no claim columns.

Live Gemini acceptance used a disposable database, local Storage, and
synthetic PDFs. The RAG suite passed 18 tests, including all 13
question/role cases and their citation and visibility checks. The
optional repeated Q2 probe was skipped (`RAG_ACCEPTANCE_Q2_REPEATS`
was unset). At the `1.0` cutoff the expected sources stayed at 9/9,
other candidates at 8, and empty retrievals at 0. The KB lifecycle
suite passed all 18 tests with real Gemini embeddings. Both suites
left zero document, chunk, or Storage fixture residue.

## 6. Commerce, orders and ticket problems

### COM-01: Ticket assignment column mismatch

**Status: Solved in Phase 6.9.5.**

Root cause: the database carried two divergent assignment columns.

- `tickets.assigned_to` (`profiles` FK, `ON DELETE SET NULL`), written and read by the API.
- `tickets.assigned_agent_id` (`auth.users` FK, `ON DELETE SET NULL`), written only by the seed.
- No constraint related them, and ticket creation set neither, so new tickets were unassigned and a seeded ticket could show `"assigned_to": null` while `assigned_agent_id` was populated.

Resolution (migration `20261125130000_phase_6_9_5_ticket_assignment.sql`):

- One model: `assigned_to_type` (`ai` | `admin`, `NOT NULL DEFAULT 'ai'`) and nullable `assigned_admin_id`.
- Both legacy columns dropped after a backfill that preserved every legacy assignee resolving to an `admin` profile and migrated everything else to AI. Ticket ids, ownership, content, status and timestamps were unchanged.
- Database-enforced invariants: assignment consistency check, admin-role trigger, `ON DELETE RESTRICT`, and a demotion guard so an administrator with assigned tickets cannot lose the role. Assignment and demotion share a per-profile advisory lock.
- API: new tickets are AI by default; `assigned_to` is gone from the response and request models; clients cannot supply any assignment field (422).
- Seed: writes `assigned_to_type = 'ai'` and uses `ON CONFLICT DO NOTHING`, so re-seeding never rewrites ticket state or an admin assignment.
- The two legacy seeded support-agent accounts remain as customers; no user data was deleted.

Regression coverage: `tests/test_phase_6_9_5_ticket_assignment.py` and `tests/test_phase_6_9_5_migrations.py`.

### Remaining commerce problems

| ID | Problem | Status |
|---|---|---|
| COM-02 | Invalid ticket status may be accepted | **Fixed (Phase 6.9.6): unknown values are 422, forbidden transitions 409** |
| COM-03 | Invalid ticket priority may be accepted | **Fixed (Phase 6.9.6): unknown values are 422** |
| COM-04 | Ticket updates do not change updated_at | **Fixed (Phase 6.9.6): trigger updates it on real changes, including direct SQL** |
| COM-05 | Ticket modifications are not audit-logged | **Fixed (Phase 6.9.8): one row per creation/meaningful update, same transaction, INSERT-only grant; 6.13 adds the denied-mutation writes-nothing regression** |
| COM-06 | Order details do not include order items | **Fixed (Phase 6.13): detail returns the lines with historical prices; `shoppilot_api` has read-only `SELECT` on `order_items`** |
| COM-07 | Order list ownership isolation | **Fixed and covered (Phase 6.9.8): real-JWT list scoping; 6.13 adds real-JWT detail/list and no-item-query-on-denial coverage** |
| COM-08 | Ticket list and update ownership isolation | **Fixed and covered (Phase 6.9.8): list scoping, admin list-all, cross-customer admin update; 6.13 adds cross-customer messages, foreign-order link and no-audit-on-denial coverage** |
| COM-09 | Ticket description not exposed through API | **Fixed (Phase 6.9.8): accepted, validated and returned** |
| COM-10 | Account deletion blocked by foreign key restrictions | **Investigated (Phase 6.13); implementation deferred pending product/privacy approval** |

### Phase 6.13 implementation and verification

- `GET /orders/{id}` now returns `items` (`product_id`, current `product_name`/`product_sku`, `quantity`, historical `price`, computed `line_total`). `GET /orders` stays summary-only. Monetary values are decimal strings; `orders.total` is returned as stored.
- Migration `20261127090000_phase_6_13_order_items_read_privilege.sql` adds exactly `grant select on public.order_items to shoppilot_api`. No write grant, no client grant, no RLS or schema change.
- The item query runs only after the order ownership/admin check and uses the authorized order id. A regression proves a denied detail request never calls the item query, and a successful one calls it once (no N+1). A still-valid admin token stops granting admin access once the profile row is demoted, so the role is never taken from the token.
- The seed is now replay-safe: one transaction; users reused only when id and email still match; products preserve live values and abort on an identity mismatch; orders preserve owner/status/total and receive items only when this run inserted them; tickets stay `DO NOTHING`. A mid-file failure commits nothing, and an incomplete order is never repaired.
- No index was added: measured plans on the development data (12 orders, 18 items, 14 tickets, 20 products) are seq scan + sort in 0.02-0.22 ms, so a composite index would be speculative. Representative-volume benchmarking is a deployment prerequisite.
- Coverage added: `tests/test_phase_6_13_order_items.py`, `tests/test_phase_6_13_isolation.py`, `tests/test_phase_6_13_seed_idempotency.py`, `tests/test_phase_6_13_account_lifecycle.py`.

Remaining limitations:

- Accepted: order items show the current product name/SKU (no historical snapshot column), and the seed does not repair historical duplicates or incomplete orders.
- Deferred: account lifecycle (COM-10), ticket status filters until the UI needs them, optimistic concurrency tokens, and index tuning until representative-volume plans justify it.
- Future product/privacy decisions: PII erasure scope, retention period, and whether a tombstone marker is required.

### COM-10: account deletion (deferred)

Verified on throwaway databases:

- Deleting an `auth.users` row cascades to `profiles`, then `orders.customer_id` and `tickets.customer_id` are `ON DELETE RESTRICT`, so any customer with an order or ticket cannot be deleted. `tickets.assigned_admin_id` likewise blocks deleting an admin with assigned tickets.
- `ticket_messages.sender_id`, `audit_logs.actor_id` and `escalations.resolved_by` are `ON DELETE SET NULL`: the history survives with attribution cleared.
- `conversations.user_id` is `ON DELETE CASCADE`: conversation, messages, tool runs, escalations and feedback are destroyed with the account.
- No application route deletes an account, so this is a policy gap rather than a live bug.

Recommended future lifecycle (not implemented): deactivate sign-in and anonymize profile/auth identifiers while keeping the UUID, so orders, tickets and audit rows stay attributable to an anonymized principal. Restricted deletion remains possible only for accounts with no business records. The open decisions are PII scope (`full_name`, email), retention period, and whether a tombstone marker is needed. Do not cascade-delete commerce or audit history and do not make `customer_id` nullable.

## 7. Issues already solved

The following fixes have already been implemented, according to previous development updates.

### SOLVED-01: Authentication and JWT validation

Authentication and JWT validation tests were manually completed and reported as corrected.

Existing pytest coverage should be inspected to confirm regression protection.

### SOLVED-02: Blocking Storage upload

Synchronous Storage uploads were moved to:

```python
asyncio.to_thread()
```

This prevents the Storage upload operation from directly blocking the async event loop.

### SOLVED-03: Blocking Storage cleanup

Synchronous Storage cleanup was also moved to `asyncio.to_thread()`.

### SOLVED-04: Document ingestion cancellation

An outer cancellation handler was added around document ingestion and finalization.

Cancellation recording is scheduled when cancellation occurs, and `CancelledError` is re-raised rather than swallowed.

### SOLVED-05: Storage cleanup after cancelled registration

A cancellation handler was added around database document registration.

The cleanup task checks whether registration was committed before deleting the uploaded Storage object.

If registration succeeded or verification fails, the Storage object is preserved.

### SOLVED-06: Provider concurrency configuration

A maximum concurrency limit of 64 was added to both Gemini concurrency configurations.

All six fixes should be preserved and covered by regression tests.

### SOLVED-07: Database privilege layer (Phase 6.9.2a/6.9.2b)

**Status: Implemented and covered by regression tests (local verification).**

Phase 6.9.2a (`20261125090000_phase_6_9_least_privilege_and_rls.sql`):

- RLS enabled on every `public` table (14 after Phase 6.9.7).
- `anon` and `authenticated` hold no table, column or sequence privileges.
- Existing client RLS policies are preserved unchanged.

Phase 6.9.2b (`20261125100000_phase_6_9_2b_backend_api_role.sql`):

- The backend no longer connects as `postgres`. It uses `shoppilot_api`: `LOGIN`, `NOINHERIT`, `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION`, `BYPASSRLS`.
- Exact grants: `select (id, role)` on `profiles`; `select` on `products`, `orders`, `order_items`, `tickets`, `documents`, `document_chunks`; `insert`/`update` on `tickets`; `insert`/`update`/`delete` on `documents`; `insert`/`delete` on `document_chunks`; `insert` on `audit_logs`. `order_items` `SELECT` is added by Phase 6.13 (`20261127090000_phase_6_13_order_items_read_privilege.sql`) for the order-detail response; it is read-only.
- `search_path = pg_catalog, public, extensions` (no `$user`).
- Global default privileges revoked for functions created by the migration role, so new functions no longer inherit `PUBLIC` `EXECUTE`.
- The local API password is generated and stored only in gitignored `.env`/`.env.docker`.

Regression coverage: `tests/test_security_privileges.py` (57 security tests, none skipped) and `tests/test_api_role_privileges.py`.

Residuals recorded for follow-up:

- `PUBLIC` still holds database `CONNECT`/`TEMP` and `public` schema `USAGE`. These cannot be revoked for a single role; the application role gains no table privileges through them.
- `service_role` retains full table ACLs. It stays backend-only and is never used as a customer credential.
- The migration role (`postgres`) holds an implicit `ADMIN OPTION` on `shoppilot_api` (PostgreSQL grants it to the creator). It cannot `SET ROLE` to it or inherit from it.
- Default ACLs owned by `supabase_admin` cannot be altered by `postgres`; platform-owned functions are outside this remediation.
- Legacy `support_agent` policies were rewritten admin-only and the helper removed in Phase 6.9.3 (see SOLVED-08).


### SOLVED-08: Legacy `support_agent` role removal (Phase 6.9.3)

**Status: Implemented and covered by regression tests (local verification).**

M3 (`20261125110000_phase_6_9_3_m3_audit_actor_identity.sql`):

- `public.actor_type` = `customer | admin | ai | system | legacy`.
- `audit_logs.actor_type` is required with no default; pre-existing rows are `legacy`.
- No audit privilege is granted to `shoppilot_api`, `anon` or `authenticated`; RLS stays enabled.

M4 (`20261125120000_phase_6_9_3_m4_remove_legacy_support_agent.sql`):

- Every `support_agent` profile was demoted to `customer`, with one `system` audit row (`role.demoted_legacy_support_agent`) per profile. Nobody was promoted.
- `private.is_support_agent_or_admin()` was replaced by `private.is_admin()`; the five dependent policies keep their names and are admin-only.
- `public.user_role` now has exactly `customer` and `admin`. The profile default and `handle_new_user()` were recreated against the renamed type with the same owner, `SECURITY DEFINER`, empty `search_path` and restricted execution ACL.
- `shoppilot_api` privileges are unchanged; the backend performs no audit reads or writes in this phase.

Deferred to 6.9.5 and completed there: ticket assignment no longer references the demoted seeded accounts (`tickets.assigned_agent_id` and `tickets.assigned_to` were replaced by the AI/admin model). Accounts and rows were preserved, not deleted.

Rollback is forward-only: re-adding `support_agent`, the old helper and the old policies is a manual, reviewed migration, and roles would be restored from the demotion audit metadata. Nothing restores staff permissions automatically.

Regression coverage: `tests/test_phase_6_9_3_migrations.py` (fresh and legacy-database replays, M4 rollback atomicity) and `tests/test_phase_6_9_3_legacy_role_removal.py` (post-state, real-JWT demoted account, ticket assignment, signup).


### SOLVED-09: Trusted AI execution context (Phase 6.9.4)

**Status: Implemented and covered by regression tests (local verification).**

- `services/api/app/services/ai_context.py` defines the immutable `AIContext`: actor class `ai`, no profile id, no role field, no JWT and no administrative identity.
- Capabilities are an enum with one mode→policy map. Checks are type-strict, so raw strings equal to member names are denied; unknown values and `approve_escalation` (declared, never granted) are denied.
- `build_customer_request_context` requires a verified server-side authentication subject, refuses administrators and unknown identities, and re-reads any ticket with a `customer_id` filter.
- `conversation_id` is rejected until a verified source exists (Phase 7 conversation persistence, Phase 6.9.7 ticket messages).
- The retrieval service maps the `ai` actor to public-only documents; `public.user_role` remains `customer | admin`.
- No migration, grant, router, AI tool, worker, LangGraph code or audit writer in this phase. `audit_logs` privileges were unchanged by Phase 6.9.4; the Phase 6.9.8 writer adds `INSERT` only. AI rows will be `actor_type='ai'` with `actor_id` NULL.

Regression coverage: `tests/test_ai_context_units.py`, `tests/test_ai_context_integration.py` (real local `shoppilot_api` role, controlled temporary fixtures) and the extended `tests/test_retrieval_units.py`.


### SOLVED-10: Ticket lifecycle, messages, audit writer and seed safety (Phase 6.9.6-6.9.10)

**Status: Implemented and covered by regression tests (local verification).**

- Lifecycle: `20261126090000` adds `escalated`; `20261126091000` adds `updated_at` maintenance and the single transition-matrix trigger (`tickets_status_transition` -> HTTP 409). Unknown status/priority values are rejected as 422 by `Literal` schemas. No-op PATCH writes nothing; `closed` is terminal; `resolved -> open` is the authorized reopen. `SELECT ... FOR UPDATE` serializes concurrent writers; stale-client detection via version tokens is deliberately deferred.
- Messages: `20261126092000` adds `public.ticket_messages` with sender/visibility constraints, cascade and set-null semantics, a `(ticket_id, created_at, id)` index, RLS and a `SELECT`-only grant. `GET /tickets/{id}/messages` enforces ownership and role-derived internal visibility, with the same predicate on page and total. No writer or `INSERT` grant exists in this phase.
- Audit: `20261126093000` grants `shoppilot_api` `INSERT` only on `audit_logs` and adds the `ai`/`system`-without-profile check. Creation and meaningful updates write one row in the same transaction; an audit failure rolls the mutation back. Metadata contains identifiers and lifecycle values only. Direct database mutations are not automatically audited.
- Seed: accounts and tickets were replay-safe from 6.9.10; Phase 6.13 completes the file (products, orders, order_items) so a second run inserts nothing new and rewrites no live state. Coverage: `tests/test_phase_6_13_seed_idempotency.py`.
- RAG/KB: no production change; added assertions for the `ai` actor and unknown roles.

Regression coverage: `tests/test_phase_6_9_6_ticket_lifecycle.py`, `tests/test_phase_6_9_6_migrations.py`, `tests/test_phase_6_9_7_ticket_messages.py`, `tests/test_phase_6_9_8_ticket_audit.py`, `tests/test_phase_6_9_9_rag_authorization.py`, `tests/test_phase_6_9_10_seed_roles.py`, plus the updated privilege/RLS matrices and the `ai` retrieval case.

### SOLVED-11: Customer chat persistence, idempotency and SSE (Phase 7)

**Status: Implemented and covered by regression tests (local verification).**

- Schema (`20261128090000`): `messages.client_message_id` (per-conversation
  unique) and `messages.reply_to_message_id` (globally unique, one reply per
  user message), NOT VALID shape checks so populated databases upgrade while
  new rows are enforced, a same-conversation composite foreign key with
  cascade, a narrow reply-target trigger (SECURITY DEFINER, empty
  `search_path`, `EXECUTE` not granted to the application role), immutable
  user-message role for stable reply targets, deterministic
  ordering indexes, and exact grants: `SELECT`/`INSERT` on the three tables,
  `UPDATE (updated_at)` on `conversations`, `UPDATE (rating)` on `feedback`.
  No `UPDATE`/`DELETE` on `messages`; account deletion still cascades.
- Authorization: every conversation/chat/feedback route is
  `require_role("customer")`; every query filters by the JWT-derived
  `user_id`. There is no admin chat path, and foreign vs unknown resources
  are indistinguishable (`404`). Request bodies forbid `user_id`, `role`,
  citations and assistant content; validation errors never echo input.
- Idempotency: a replay of the same `client_message_id` with identical
  persisted content returns the committed exchange without provider calls
  and preserves the real feedback rating; a different content under the same
  key is a sanitized `409`. Ambiguous commits are reconciled with ownership,
  role, content and reply-link verification.
- Concurrency: process-local single-flight admission (one active send per
  conversation, bounded registry, immediate `409`, released on every exit
  path). No database connection is held across Gemini. Database uniqueness
  is the cross-process backstop; no distributed lock or queue.
- Delivery: validated-answer SSE only (`conversation`, `user_message`,
  `status`, `assistant_message`, `done`, `error`), UTF-8 framing, heartbeats,
  sanitized pre-stream JSON errors vs post-header error events, committed
  rows only, committed history preserved on delivery failure, cancellation
  propagated and the generation task tracked/cleaned up.
- Frontend: typed client, incremental SSE parser (split UTF-8/CRLF, partial
  JSON, bounded buffers), request-identity reducer (stale events ignored,
  EOF without terminal event = interrupted, optimistic reconciliation, no
  duplicate history messages), explicit retry with the original key,
  customer state cleared on logout/account switch, `/chat` protected by the
  proxy, same-origin-only login redirects.
- Observability: five chat series with bounded outcome vocabularies and one
  terminal observation per request; no content, ids or customer identity in
  labels.

Accepted Phase 7 limitations: admission is per process (single-worker
deployment); history pagination is offset-based and the UI deduplicates by
message id; `system`/`tool` roles remain representable but unwritten;
conversation deletion/editing/regeneration, memory and agent tools are out
of scope.

Regression coverage: `tests/test_phase_7_chat_units.py`,
`tests/test_phase_7_1_migrations.py`,
`tests/test_phase_7_chat_integration.py`,
`tests/test_phase_7_chat_sse_network.py`, the opt-in chat check in
`tests/test_rag_acceptance.py`, `apps/web/lib/sse.test.ts`,
`apps/web/lib/chat.test.ts` and `apps/web/lib/login-redirect.test.ts`, plus
the updated privilege matrix, metrics inventory, `AIContext` units and
account-lifecycle fixture.


## 8. Manual Postman testing summary

### Phase 7 acceptance (historical procedure)

The documented Phase 7 acceptance results are in the roadmap. The original
procedure used a disposable Phase 7 stack, a public returns-policy fixture, two
customer accounts, and an administrator. Use locally held access tokens.

**Postman**

1. As customer A, send `POST /conversations/{id}/messages` with a fresh path
   UUID and `{"client_message_id":"<UUID>","message":"How long can I request a return?"}`.
   Check `text/event-stream`, the committed user and assistant events, a
   public citation, correct `reply_to_message_id`, and terminal `done`.
2. Read the conversation and its message history; confirm the IDs match
   the stream. Post `{"rating":1}` to `/messages/{assistant_id}/feedback`
   twice, then `{"rating":-1}`. Reload history and replay the original send;
   both must show one assistant reply rated `-1`. Different content with the
   same send key must return a sanitized `409`.
3. Try the owned conversation and feedback with customer B and the
   administrator. Customer B gets `404`; the administrator gets `403`.
   Validate `422` responses for invalid UUIDs, blank or over-limit messages,
   and string or boolean feedback; confirm no submitted content is echoed.

**Browser**

1. Open `/chat` signed out. Check that sign-in returns to `/chat`. Try
   `/login?redirectTo=//example.com` and a repeated `redirectTo` parameter;
   both must stay on the ShopPilot origin.
2. As customer A, send two messages, reload, open a prior conversation,
   and load older messages. Check for duplicate rows, plain-text rendering,
   public citation titles, persisted feedback, visible keyboard focus, and
   usable desktop and narrow layouts.
3. Interrupt a send using the browser network controls. Restore connectivity
   and use **Retry last message**; verify the original key is reused and
   the exchange appears only once. Switch away and back during a slow send,
   then sign out and sign in as customer B; customer A's history, draft,
   sidebar and late events must stay cleared.

### Phase 8 verification

Checkpoint `46251876` contains the Phase 7 backend, `/me`, chat persistence,
tests, and Docker fixes. Phase 8 keeps commerce and chat authorization separate
from client state. The scoped commerce test changes a profile from customer to
administrator after `/me`; all five customer-view reads fail closed. Keyed
creation tests cover concurrent writes, audit rollback, replay after a lost
response, and immutable creation metadata.

From the repository root, use the isolated Windows runner:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -DockerWeb
```

The runner uses disposable projects, distinct ports, a restricted application
role, and test-only provider overrides for browser runs. The populated upgrade
compares Phase 7 ticket rows and privilege/RLS inventories before and after the
Phase 8 migration. `-Mode Verify` runs the full deterministic backend suite
and dedicated security suite. Live Gemini is optional because Phase 8 does not
change RAG.

| Check | Result |
| --- | --- |
| Fresh migrations | 18 migrations replayed; RLS enabled on all 14 public tables. |
| Populated Phase 7 upgrade | Ticket rows unchanged; ticket creation metadata initially null; no table, role, or client privilege changes. |
| Deterministic backend | 1,660 passed; 21 live-provider/HTTP checks skipped. Dedicated security rerun: 348 passed. |
| Frontend | 73 Vitest tests and 17 host Playwright tests passed. Production build and TypeScript passed; lint reported four existing warnings and no errors. |
| Docker web | Three browser checks passed for protected login/refresh, logout, and shared cookie identity. |
| Disposable cleanup | Test stacks and temporary browser processes stopped; database, Storage, audit, and chat residue checks passed. |

Manual acceptance is limited to: a narrow-screen order/detail/order-chat
journey; editing and confirming an order-linked chat ticket and opening the
result; and Docker authentication through a protected return path, refresh,
and sign-out. Functional browser interactions are covered by Playwright.
These human acceptance checks were **not performed**. The developer
accepted the automated release verification and did not require repeating
the workflows manually before Phase 9.

### Phase 9 verification

Phase 9 adds memory and checkpoint storage without changing the public
chat contract. Its deployment and rollback keep the message transcript
authoritative. Never apply these migrations to the development database as
part of verification. The runner starts uniquely named disposable stacks,
compares the populated upgrade with the Phase 8 snapshot and checks cleanup
of conversations, messages, feedback, checkpoint rows/blobs/writes, and
the existing document, Storage and audit fixtures.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Targeted -TestPath @(
    'tests/test_phase_9_memory.py',
    'tests/test_phase_7_chat_sse_network.py'
)
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -DockerWeb
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode DockerApi
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode MemoryLive
```

Fresh replay applied all 20 migrations. The populated upgrade preserved
Phase 8 conversation, message and feedback rows, all 14 public-table RLS
protections and the existing client grants. PostgreSQL tests compared the
private schema with the pinned saver’s stock setup, read retained state
after compaction, and checked rollback, cascade and grant restrictions.
The Docker API check also built the committed Phase 8 source and replayed
an owned committed reply against the upgraded schema. The host browser
suite passed 18 cases, including follow-up after reload and a fresh
conversation; the Docker browser suite passed three authentication cases.

The review pass corrected two defects it reproduced. A later summary that
omitted an already stored topic erased it, so an older reference could never
resolve again; stored topics are now carried forward within the 12-topic and
1024-byte bounds. A summary with no topics advanced the watermark past turns
it never captured; it now leaves the summary unset for a later turn. New
regression tests cover topic retention, the empty-summary watermark,
summarization of legacy unpositioned pairs on a new send, cancellation
during the shielded commit, and checkpoint storage growth. The storage probe
measured 6 checkpoints, 1 blob, 12 writes and 252 bytes after the first
send, then 7/1/12/252 for the next five: bounded, not transcript-sized.

Host verification: `pytest` 1682 passed and 23 skipped, the dedicated
security suite passed 370, Vitest passed 73, `tsc --noEmit` was clean, lint
reported 0 errors and 4 pre-existing warnings, and `next build` succeeded.
The development database was inspected read-only and remains at 18 applied
migrations with no `shoppilot_checkpoint` schema.

`MemoryLive` sends synthetic policy questions and evidence to the configured
Gemini provider. It records provider rate limits, transport failures and
semantic failures separately from deterministic verification. A provider
skip is not a semantic pass. The initial harness run failed before making a
chat request because an empty metrics series was absent from the snapshot.

The review pass found that the first live run could not show why the
summary-assisted case abstained. The harness now prints the content-free
`chat_memory_steps_total` stage/outcome pairs, and answer generation records
a `topic_corroborate` outcome: `ok` (a validated hint reached the prompt),
`absent` (memory produced no hint) or `missing` (a hint was produced but no
current chunk corroborated it). That separates a rewrite refusal from a
retrieval or corroboration miss without logging question text.

The final controlled run used the fixed code and made no repeat attempt
afterwards. The recent-context case passed in 2.33 s with no optional
provider call. The follow-up case passed in 2.72 s with one rewrite
(`rewrite/ok`, `topic_corroborate/ok`). The summary-assisted case abstained
in 2.45 s with two optional calls: `summary_generate/ok`,
`summary_save/ok`, `rewrite/fallback`, `topic_corroborate/absent`. The
recorded evidence therefore attributes that abstention to the optional
reformulation declining to resolve the reference, not to summarization,
storage, retrieval or corroboration. No rate limit, timeout or transport
failure occurred. The earlier 4.58 s run showed the same canonical
abstention without stage counters. Semantic acceptance for the
summary-assisted case is **unresolved**: the conservative abstention was
not relaxed to turn the live run green, and the deterministic
summary-assisted case is covered separately.

#### Topic corroboration correction

The exact-phrase gate caused a false abstention: a selected topic such as
"return policy" was checked only as a literal phrase in chunk bodies, so a
current public chunk whose title carried the phrase and whose body supported
it did not corroborate. `topic_corroborate/missing` then skipped generation
and returned the canonical abstention. A controlled synthetic reproduction
confirmed the path; the historical request's selected topic and retrieved
rows were not recoverable.

`app/services/rag_prompt.py` now evaluates corroboration per chunk after the
evidence budget, on NFKC-normalized, case-folded whole-word tokens. A topic is
accepted when its normalized phrase appears in the body, when at least two
meaningful terms appear in order within a 12-token span of one body, or when
its phrase matches the document title and its meaningful terms appear in that
same chunk's body. Underscores and punctuation separate words; only regular
English plurals are tolerated. Generic-only or numeric-only topics,
title-only matches, a single incidental word, terms spread across chunks and
substrings inside longer words never corroborate. The hint still supplies
referential relevance only; public-only retrieval, the evidence budget,
structured answer validation, exact-quote citation checks, final-commit
authorization and the provider-call count are unchanged.

Red before the fix: 7 of 14 new prompt tests failed, including the
title-plus-supporting-body reproduction. Green after: 51 prompt tests, 201
targeted tests on a disposable stack, the full `Verify` suite (1,698 passed,
23 skipped) and the dedicated security suite (372 passed). One controlled
`MemoryLive` run with synthetic public evidence whose body omits the exact
phrase passed: first answer in 1.85 s with one generation call, follow-up in
2.16 s with `rewrite/ok`, `topic_corroborate/ok` and one generation call,
citation to the current synthetic document, and a grounded 30-day answer.
The summary-assisted case also corroborated and answered in 3.29 s with
`rewrite/ok`, `summary_generate/ok`, `summary_save/ok` and one generation
call; that is one run and does not resolve the previously recorded
rewrite/fallback limitation.

#### Open limitations for Phase 15 evaluation

Two measured limits remain and are deliberately not tuned further in Phase 9:

- Rewrite recall. The optional reformulation can still decline an anaphoric
  follow-up, which yields the canonical abstention (`rewrite/fallback`,
  `topic_corroborate/absent`). The summary-assisted live case showed this
  once; semantic acceptance stays unresolved because the conservative
  refusal was not relaxed to make the run pass. Recall over paraphrased and
  multi-turn references needs a scored dataset, not a single live case.
- Lexical corroboration. Corroboration is token-exact apart from regular
  English plurals: no stemming, lemmatization, synonyms, abbreviations or
  typo tolerance, and meaningful terms must appear in order inside a
  12-token body span or as a title match plus body terms. A legitimate topic
  phrased differently from the chunk text can therefore miss and abstain.
  The gate is intentionally conservative; Phase 15 should measure the false
  negative rate before any widening.

No long conversation needs manual seeding:

1. Ask a policy question and a context-dependent follow-up.
2. Refresh or restart, reopen the conversation and ask another follow-up.
3. Start a different conversation and verify the previous topic does not leak.

The final local Phase 9 smoke after the corroboration correction was not
explicitly confirmed. The recorded automated and live Phase 9 evidence was
accepted as the Phase 10 baseline.

### Phase 10 verification

Phase 10 keeps the public API and SSE shape, adds allowlisted chat routing,
and uses the Phase 9 schema and runtime privileges. The verification runner
uses separate disposable stacks; use unreserved port offsets on Windows:

```powershell
$run = '.\services\api\tests\Invoke-Phase610Tests.ps1'
& $run -Mode Fresh -Offline -PortOffset 2200
& $run -Mode Targeted -Offline -PortOffset 2000 -TestPath @(
    'tests/test_phase_10_intent.py', 'tests/test_phase_10_graph.py',
    'tests/test_phase_10_postgres.py', 'tests/test_phase_9_memory.py',
    'tests/test_phase_7_chat_integration.py', 'tests/test_phase_7_chat_sse_network.py',
    'tests/test_provider_sdk_retries_units.py', 'tests/test_metrics_registry_units.py'
)
# Focused regression after enforcing the standalone provider budget:
& $run -Mode Targeted -Offline -PortOffset 2000 -TestPath @(
    'tests/test_phase_10_postgres.py', 'tests/test_phase_9_memory.py',
    'tests/test_phase_7_chat_sse_network.py', 'tests/test_admin_metrics_units.py',
    'tests/test_phase_10_graph.py'
)
& $run -Mode Verify -Offline -PortOffset 3400
& $run -Mode Browser -Offline -PortOffset 2400
& $run -Mode Browser -DockerWeb -Offline -PortOffset 2400
& $run -Mode DockerApi -Offline -PortOffset 2800
& $run -Mode AgentLive -Offline -PortOffset 2600
# Only after the observed policy-follow-up prompt correction:
& $run -Mode AgentLive -Offline -PortOffset 2600 -TestPath @(
    'tests/test_phase_10_live.py::test_same_conversation_live_routes',
    'tests/test_phase_10_live.py::test_same_send_summary_assisted_live'
)
```

Fresh replay passed all 20 migrations with RLS on 14/14 public tables.
The populated upgrade preserved the existing data and grant boundaries.
Host Playwright passed 18 tests including a mid-conversation switch to
order guidance and the existing explicit ticket-confirmation flow. The
Next production build and TypeScript check passed during that run. The
three Docker browser authentication regressions also passed. `npm.cmd run
lint` in `apps/web` returned zero errors and the four existing warnings.
The final focused disposable regression passed 81 tests, including the
standalone three-operation budget and real-network disconnect during
classification, knowledge processing and saver activity. The offline
classifier, chat, RAG and metrics selection passed 393 tests. Final
`Verify` passed 1,775 deterministic tests with 34 opt-in skips; the dedicated
security run passed 388 tests. Disposable fixture cleanup passed.

The first live pass classified all nine standalone synthetic cases as
expected. Each was classifier-only: one logical operation, one HTTP attempt,
and no answer or citations.

| Classifier-only question | Expected → actual | Latency |
|---|---|---:|
| Shop refund policy | Knowledge → knowledge | 0.99 s |
| Normal delivery time | Knowledge → knowledge | 0.70 s |
| How support tickets work | Knowledge → knowledge | 0.63 s |
| Brown boots in stock | Product/catalog → product/catalog | 1.07 s |
| How to clean shoes | Product/general information → product/general information | 0.91 s |
| Thanks followed by delivery lookup | Order → order | 0.64 s |
| Status of my ticket | Ticket → ticket | 0.65 s |
| Refund my order | Refund → refund | 0.68 s |
| Hope your day is going well | Chitchat → chitchat | 0.68 s |

The standalone return-policy answer used three operations and three
attempts (2.26 s), with a citation to the current fixture. Both unambiguous
time follow-ups routed incorrectly to refund guidance (one operation and
attempt each, 0.86 s and 1.19 s). These were semantic failures; no provider
failure caused them. The classifier instructions were corrected to preserve
the subject of a general policy when a hypothetical does not ask for an
actual transaction, order lookup, or refund action.

One targeted live confirmation ran after that change; it did not repeat the
nine classifier-only cases. It had no provider failures or transport retries.

| Synthetic request | Expected → actual route | Logical / HTTP | Latency | Observed reply and citation |
|---|---|---:|---:|---|
| Return policy | Knowledge → knowledge | 3 / 3 | 2.77 s | Returns within 30 days of delivery; one current fixture citation. |
| Follow-up after 35 days | Knowledge → knowledge | 4 / 4 | 3.24 s | “Returns requested after 30 days are not eligible.” One current fixture citation; rewrite and corroboration passed. |
| Show my orders | Order → order | 1 / 1 | 0.91 s | Cannot inspect or change orders in chat; directs to Orders. No citations. |
| Refund my most recent order | Refund → refund | 1 / 1 | 0.82 s | Cannot check, calculate, or process the refund or start a return; directs to Orders or the support form. No citations. |
| Thank you | Chitchat → chitchat | 0 / 0 | 0.11 s | “You’re welcome!” No citations or optional memory read. |
| Same-send summary-assisted follow-up | Knowledge → knowledge | 5 / 5 | 3.82 s | Same grounded 30-day answer and one current fixture citation. Summary generation, corroboration and post-commit save passed. |

The Docker API started against the restricted role. The disposable rollback
stopped Phase 10, removed a real input-only v2 head and its associated writes
and blobs, and started the exact `7a1a3c5` Phase 9 code. It replayed the same
committed reply with feedback, answered the previously unanswered send, and
preserved the transcript and summary watermark. Independent PostgreSQL tests
also covered v1 terminal/interrupted and v2 input-only/interrupted heads,
serialization, idempotent replay, and lost commit acknowledgements with
role revocation, ownership changes, or deleted conversations.

Known limitations: semantic routing is probabilistic; a single synthetic
pass cannot measure recall, multilingual accuracy, or resistance to all
wording and history combinations. Summary generation waits for a referential
RAG turn, so standalone turns do not advance the summary watermark. Phase 9's
bounded topic retention and literal rewrite/corroboration limitations still
apply. A verified quote establishes evidence linkage, not entailment. Gemini
can still rate limit.
The backend supports one active chat process; offset pagination, the
display-only order card, and transient ticket drafts remain as documented.

Three human acceptance workflows:

1. Ask a grounded policy question and a contextual follow-up. Require the
   supported answer and a citation when the fixture contains evidence.
2. Switch within the conversation to order or ticket status. Verify
   navigation guidance and absence of invented business data.
3. Ask for an actual refund. Verify no claimed execution, then exercise
   the existing explicit ticket draft and confirm that creation only follows
   customer confirmation.

The Phase 10 human workflows were not manually repeated during automated verification.

## Phase 11 — Typed customer tools

### Baseline and disposition

Local `main`, `origin/main`, `origin/HEAD` and live GitHub `main` were verified at
`9280c8b518219ce0f76ccada439fe8543f18f9dc`, with zero divergence and a
29-file Phase 10 commit. Its recorded 1,775 deterministic and 388 dedicated
security passes, corrected controlled live routing check, and exact Phase 9
rollback evidence were accepted. Phase 10 human acceptance is **unconfirmed**;
repeating it was waived as a Phase 11 prerequisite.

The Phase 11 code and disposable verification harness land separately from
release acceptance. **Live routing acceptance remains open:** both focused
retries missed six business operation selections; the later one returned
`unsupported` or null instead of the registered reads. The three human
workflows below have not been signed off. The implementation is limited
to the eight entries in [Agent Tools](architecture.md#agent-tools).

### Disposable verification evidence

- Full `Verify`: **1,801 passed, 35 opt-in live skips**, then a dedicated
  security rerun of **395 passed**. The focused Phase 11/support set passed
  **152 tests** with real JWTs, PostgreSQL, deterministic providers, and unit
  fakes at failure boundaries. This includes wrong and forged selections,
  non-enumerating misses, role and final message visibility races, original
  retry cutoffs, snapshot replay, content-bound confirmation, lost
  acknowledgements, failed telemetry, disconnect during the commit, and a
  privileged ownership transfer racing an authorized assistant commit.
  Phase 11 business IDs and excerpts were absent from checkpoint snapshots,
  blobs, and pending writes.
- Fresh replay applied **21 migrations**, checked Phase 11 function ownership
  and ACLs, and found RLS enabled on **14/14 public tables**. Populated 20→21
  upgrade preserved legacy transcripts, feedback, and existing tool runs;
  public privileges were unchanged except inherited SELECT/INSERT on the two
  new message columns. Only two new functions are executable by `shoppilot_api`.
  No direct `tool_runs` access, index, RLS policy, or historical migration changed.
- One measured 5,000-row catalog fixture returned a bounded, filtered chat
  page in **0.129 s end to end** with a deterministic classifier. This is a
  fixture observation, not a production load result; the SQL cap remains in force.
- Host Playwright: **18 passed**, including order reference across reload,
  existing confirmation, uncertain retry, and account-switch isolation.
  Next production build and TypeScript passed; lint had zero errors and four
  existing warnings. Docker Playwright: **3 passed** (authentication/reload,
  logout, and shared cookie).
- The frozen API image became healthy with the restricted runtime role.
  Docker rollback built and ran the exact Phase 10 archive on the populated
  Phase 11 database. It replayed committed Phase 11 replies and feedback,
  completed unanswered retries after terminal, input-only, and interrupted V2
  heads, rejected another customer's history read, and replayed a Phase 11
  ticket with one creation audit. Watermarks, reference UUIDs, and immutable
  ownership survived. The exercise kept V2 and used no Phase 9 purge.

### Controlled Gemini acceptance

The first synthetic pass ran ten chat turns and one separate confirmation.
Every business chat case used one logical classifier call and one HTTP
attempt. No business tool was invoked. Six correct business intent labels
omitted the required operation; the order reference was classified as catalog.
This was a semantic/contract failure, with no Gemini dependency failures.

| Expected turn | Actual decision and reply | Fact/citation correctness | Seconds |
|---|---|---|---:|
| Catalog, strict upper price `22` | Bare `product/catalog`; catalog page guidance | Missing catalog facts; empty citations correct | 2.486 |
| List owned orders | Bare `order`; order page guidance | Missing results; empty citations correct | 2.080 |
| Second order from the list | Bare `product/catalog`; catalog page guidance | Wrong intent and missing facts; empty citations | 1.336 |
| Latest owned order | Bare `order`; order page guidance | Missing order facts; empty citations correct | 1.276 |
| Latest ticket status | Bare `ticket`; ticket page guidance | Missing status; empty citations correct | 1.317 |
| Ticket draft request | Bare `ticket`; review-and-submit guidance | Correct; no write, empty citations | 1.331 |
| Order-specific return eligibility | Bare `refund`; support guidance | Missing undetermined outcome; empty citations correct | 1.340 |
| Historical refund basis | Bare `refund`; support guidance | Missing recorded total/subtotal; empty citations correct | 1.621 |
| General returns policy | `knowledge`; cited 30 calendar days after delivery | Correct; 3 logical calls, 3 HTTP attempts, 0 tools | 3.209 |
| General 35-day follow-up | `knowledge`; cited ineligibility after 30 days in the synthetic policy | Correct; 4 logical calls, 4 HTTP attempts, 0 tools | 3.952 |

The draft left ticket count unchanged. Explicit authenticated `POST /tickets`
then returned `201` without a Gemini operation.

The first correction made business lookups require both tool and arguments and
gave unsupported order/ticket/refund actions a distinct schema. A focused
recheck excluded the successful general policy turns.

| Expected turn | Actual validated decision, tool outcome, and reply | Facts | Seconds |
|---|---|---|---:|
| Catalog | `product/search_products`, `query:"probe72f6b49b50"`, `max_price:{amount:"22",comparison:"lt"}`; `ok`; recorded price `21.00`, stock `4`, matching SKU and product UUID | Correct | 1.551 |
| Owned orders | `order/unsupported`; 0 tools; order page guidance | Failed | 1.520 |
| Second order | `order/unsupported`; 0 tools; order page guidance | Failed | 1.507 |
| Latest order | `order/unsupported`; 0 tools; order page guidance | Failed | 0.933 |
| Latest ticket | `ticket/unsupported`; 0 tools; ticket page and draft guidance | Failed | 0.987 |
| Ticket draft | `ticket/unsupported`; 0 tools; review-and-submit guidance | Correct; no write | 0.876 |
| Actual order eligibility | `refund/unsupported`; 0 tools; no approval or return action, support guidance | Failed to report undetermined eligibility | 0.885 |
| Historical refund basis | `intent:null`; 0 tools; clarification wording | Failed to return basis; no invented balance | 1.419 |

Each rechecked chat turn used one logical call and one HTTP attempt. The
catalog turn invoked one tool, all others zero. All had empty citations.
The separate explicit confirmation again returned `201` with zero provider
operations. Synthetic direct selectors for eligibility and refund were
discarded by selection, so those cases produced no validated arguments.

A second correction required an intent-compatible operation, made the
unsupported action explicit for writes, drafts, unavailable tracking and
refund execution, and let an ordinal or singular reference to a previous
listing inherit its resource type. One further focused recheck ran and also
failed six of eight business turns. No business tool ran for any failure, no
result was invented, and the catalog and draft turns stayed correct. No
further live pass was used to chase green results.

| Expected turn | Actual validated decision, tool outcome, and reply | Facts | Seconds |
|---|---|---|---:|
| Catalog | `product/search_products`, `query:"probe722cd85b4e"`, `max_price:{amount:"22",comparison:"lt"}`; `ok`; recorded price `21.00`, stock `4`, matching SKU and UUID | Correct | 1.944 |
| Owned orders | `intent:null`; 0 tools; clarification wording | Failed | 1.745 |
| Second order | `order/unsupported`; 0 tools; order page guidance | Failed | 2.097 |
| Latest order | `order/unsupported`; 0 tools; order page guidance | Failed | 1.992 |
| Latest ticket | `ticket/unsupported`; 0 tools; ticket page and draft guidance | Failed | 1.919 |
| Ticket draft | `ticket/unsupported`; 0 tools; review-and-submit guidance | Correct; no write | 1.869 |
| Actual order eligibility | `intent:null`; 0 tools; clarification wording | Failed | 1.824 |
| Historical refund basis | `intent:null`; 0 tools; clarification wording | Failed | 1.795 |

### Focused selection remediation

The original results above are retained. The observed incorrect `unsupported`
proposals were valid terminal branches. The historical null outcomes were
recorded after parsing, so they do not distinguish a valid provider null from
an invalid proposal mapped to clarification. The old wire schema advertised
explicit null on optional fields that application validators rejected.
Corroboration also rejected correct list proposals for ordinary interrogative
requests (for example, “What orders do I have?”).

The remediation keeps catalog selection in the first call. A bare business
intent is valid, and the graph's existing handler resolves the operation from
the current question or tries one bounded, scoped selection. The exact wire
schema objects are `RESPONSE_FORMAT` and `SCOPED_FORMATS` in
`services/api/app/services/chat_intent.py`. Measured with the same JSON
serialization, the intent schema shrank from 7,786 to 2,332 bytes (nine to
three top-level branches); the separate order, ticket and refund schemas are
2,428, 2,767 and 1,721 bytes. Real SDK transport tests assert the request
body carries those exact schema objects; this does not imply that all
synthetic requests will be correctly selected in Gemini.

Red-before-fix: bare business intent parsing, omission-only wire catalog
filter, and ordinary order-list corroboration failed. All three passed after
the fix. Scoped regressions exercise all three scopes, invalid or mismatched
proposals, no-selection, and bounded admission and cancellation. The
disposable PostgreSQL targeted run passed 52 tests, including existing
reference retry cutoffs, reauthorization, V2 storage, and explicit ticket
confirmation. The host browser rerun passed all 18 tests, including the order
reference after reload. Final full deterministic Verify passed **1,856 tests**
with **35 opt-in live skips**, followed by **396 dedicated security passes**.
The final focused unit run passed **177 tests**, including reference kind
conflicts and out-of-range positions. The migration, existing rollback path,
and populated-upgrade contracts are unchanged; disposable setup rechecked
the exact grant delta and RLS on **14/14 public tables**.

#### Controlled post-remediation Gemini evaluation

One `ToolsLive` run reached Gemini. The earlier disposable startup attempt
conflicted with an occupied local port and sent no provider requests.

| Original case | Observed intent and operation | Result | Logical calls / HTTP attempts | Seconds |
|---|---|---|---:|---:|
| Catalog below 22 | `product` → `search_products`, model selected | Matched synthetic SKU, strict upper price, recorded price and stock | 1 / 1 | 1.334 |
| Owned orders | `order` → `list_orders`, deterministic | Both owned orders in displayed order | 1 / 1 | 1.258 |
| Second displayed order | `order` → `get_order`, deterministic `reference:2` | Correct order and historical item price | 1 / 1 | 1.213 |
| Latest owned order | `order` → `get_order`, deterministic `latest` | Correct order and recorded status | 1 / 1 | 1.385 |
| Latest ticket status | `ticket` → `get_ticket`, deterministic `latest` | Correct ticket and recorded status | 1 / 1 | 1.351 |
| Ticket creation request | `ticket` → server guidance, no tool | Review-and-submit guidance; no chat write | 1 / 1 | 1.309 |
| Order eligibility | `refund` → `check_return_policy`, deterministic current UUID | Authorized order facts and undetermined eligibility | 1 / 1 | 1.087 |
| Historical refund basis | `refund` → `calculate_refund`, deterministic current UUID | Recorded total 19.99, subtotal 3.69, undetermined refundable amount | 1 / 1 | 1.183 |
| General return policy | `knowledge` → secured RAG, no tool | Correct public-policy citation | 3 / 3 | 3.531 |
| 35-day policy follow-up | `knowledge` → secured RAG, no tool | Correct contextual public-policy citation | 4 / 4 | 3.278 |

All ten original cases passed. Of 39 held-out turns, five passed (two
catalog phrasings, purchases list, shipped-orders filter, explicit order ID),
33 were rate-limited during classification, and one failed the expected-answer
assertion. In that case Gemini correctly returned `order` for “Tell me about
that order?” but the preceding ordinal lookup had been rate-limited. The
preceding completed reply was still a multi-record list, so clarification
was correct for the actual stored context. This is not evidence of a wrong
model branch or a failed lookup with a valid singular reference.

Across the 49 turns: 54 logical operations, 54 HTTP attempts, 12 authorized
chat reads, and no chat mutation. Successful business reads took
0.867–1.385 seconds; known rate-limited cases took 0.261–0.622 seconds. All
three Stage 2b live cases were rate-limited before Stage 2b could run. Scoped
selection worked in deterministic graph regressions for all three scopes, and
the real SDK serialized each scoped schema in the mock transport tests.
Explicit authenticated ticket confirmation returned `201` with no Gemini
attempt, separately from the 49 turns.

The fixture prints per-case sanitized selection outcomes and, only for these
synthetic tests, the raw JSON and serialized schemas. **Phase 11 acceptance
remains open:** the original failure cases now pass, but held-out coverage and
live Stage 2b reliability were inconclusive in that pass.

#### Final focused live acceptance

Ran only `tests/test_phase_11_live.py::test_final_focused_live_acceptance`
on a new disposable stack. A, B, and C used separate conversations. Before
contacting Gemini, deterministic checks showed that each misses direct
resolution and that the expected operation and arguments pass the independent
corroboration check. D used its own conversation and an authenticated,
deterministic eligibility read to commit a singular `order` reference to
`d186c645-983a-4142-ab3d-960a34848853`. The fixture checked the owned
conversation, the sole completed assistant reply, and its exact stored
reference metadata. Seeding used zero Gemini calls and returned no item
prices. A missing seed would block D rather than test it against another reply.

| Case | Expected and actual Stage 1 → tool | Validated arguments | Resolution and outcome | Logical operations / HTTP attempts | Seconds |
|---|---|---|---|---:|---:|
| A: “I need to view my purchases.” | `order` → `list_orders` | `{}` | Direct unresolved; Stage 2b selected and corroborated; one authorized `ok` invocation | 2 / 2 | 3.892 |
| B: “Help me view my newest ticket.” | `ticket` → `get_ticket` | `{"selector":{"by":"latest"}}` | Direct unresolved; Stage 2b selected and corroborated; one authorized `ok` invocation | 2 / 2 | 3.340 |
| C: “I would like to check return eligibility for order d186c645-983a-4142-ab3d-960a34848853.” | `refund` → `check_return_policy` | `{"selector":{"by":"id","id":"d186c645-983a-4142-ab3d-960a34848853"}}` | Direct unresolved; Stage 2b selected and corroborated; one authorized `incomplete` invocation | 2 / 2 | 3.469 |
| D: “Tell me about that order?” | `order` → `get_order` | `{"selector":{"by":"reference"}}` | Deterministic and corroborated; no Stage 2b; one authorized `ok` invocation re-fetched the order and its item facts | 1 / 1 | 2.215 |

Actual customer-facing responses (disposable synthetic data):

```text
A
1. Order c09e5eb2-cb72-4e16-9b09-becfcdf5009c — delivered; recorded total: 19.99; placed: 2026-11-25T00:00:00+00:00.
2. Order d186c645-983a-4142-ab3d-960a34848853 — shipped; recorded total: 19.99; placed: 2026-11-24T00:00:00+00:00.

B
Ticket edeef15e-b6c1-40d3-8021-6072d18a0e39 — open; subject: "Synthetic support"; created: 2026-11-30T11:19:06.335537+00:00; updated: 2026-11-30T11:19:06.335537+00:00.

C
Order d186c645-983a-4142-ab3d-960a34848853 — shipped. Return eligibility is undetermined.
The applicable policy, delivery time, item condition, packaging, restrictions, and prior returns could not be verified.

D
Order d186c645-983a-4142-ab3d-960a34848853 — shipped; recorded total: 19.99; placed: 2026-11-24T00:00:00+00:00.
Item be22b8b0-8290-4665-b49a-7b0ec8eb7641 (product c1d23d76-7dcb-41b3-9fef-6ccefb88f2a6) — current name: "probe0b68d8508e %_"; current SKU: "probe0b68d8508e"; quantity: 3; historical unit price: 1.23; line total: 3.69.
```

**Four of four passed.** All seven Gemini HTTP responses were `200`; no
Retry-After, semantic failure, infrastructure failure, or remaining unverified
case in A–D. All three scoped wire schemas matched the expected intent, and
strict argument validation and current authorization ran through the normal
chat path. There were four read invocations across the four evaluated turns,
no foreign or internal data returned, no ticket created, and no refund
execution or fabricated refundable amount. The one focused pytest test passed
in 14.00 seconds. No completed deterministic suite or broad live evaluation
was repeated.

**Recommendation: accept Phase 11 against the agreed focused live criteria.**
The prior broad run's rate-limited utterances were not rerun. Its earlier
failures and rate-limit evidence remain above. The production implementation
did not change. The checkpoint allowlist still has 39 paths; the only edits
in this verification were to this report and the already-listed live test.

### Manual acceptance — unconfirmed

1. Search real catalog products, list owned orders, and ask about a displayed
   order by position. Compare the displayed records with the existing pages.
2. Retrieve an existing ticket. Open a draft, verify no new ticket exists
   before submitting, confirm, and verify the new ticket appears.
3. Request eligibility and a refund amount for an owned order. Verify the
   recorded total and historical merchandise basis when available, explicit
   uncertainty, and no claimed approval, execution, or settlement.

Phase 12 financial prerequisites are specified in [the roadmap](roadmap.md#phase-12--multi-step-workflows).
All testing used disposable infrastructure. No development migration, reset,
cloud resource change, Git staging, commit, or push was performed.

### Git checkpoint allowlist

```text
apps/web/README.md
apps/web/e2e/commerce.spec.ts
docs/architecture.md
docs/remediation.md
docs/roadmap.md
services/api/README.md
services/api/app/core/observability.py
services/api/app/repositories/conversation_memory.py
services/api/app/repositories/messages.py
services/api/app/repositories/orders.py
services/api/app/repositories/products.py
services/api/app/repositories/ticket_messages.py
services/api/app/repositories/tickets.py
services/api/app/repositories/tool_runs.py
services/api/app/routers/tickets.py
services/api/app/schemas/chat_tools.py
services/api/app/schemas/tickets.py
services/api/app/services/chat.py
services/api/app/services/chat_graph.py
services/api/app/services/chat_intent.py
services/api/app/services/chat_selection.py
services/api/app/services/chat_tools.py
services/api/app/services/orders.py
services/api/app/services/tickets.py
services/api/tests/Invoke-Phase610Tests.ps1
services/api/tests/prepare_phase610_stack.py
services/api/tests/run_phase8_browser.py
services/api/tests/test_admin_metrics_units.py
services/api/tests/test_metrics_registry_units.py
services/api/tests/test_phase_9_memory.py
services/api/tests/test_phase_10_graph.py
services/api/tests/test_phase_10_intent.py
services/api/tests/test_phase_10_live.py
services/api/tests/test_phase_10_postgres.py
services/api/tests/test_phase_11_live.py
services/api/tests/test_phase_11_postgres.py
services/api/tests/test_phase_11_tools.py
services/api/tests/test_provider_sdk_retries_units.py
supabase/migrations/20261130100000_phase_11_chat_tools.sql
```

The original five deletions and one untracked file under `supabase/snippets/`
are excluded. The untracked file still matches its original SHA-256.

**Phase 12 baseline correction.** The exact committed Phase 11 checkpoint is
`177acb86d42ebd690aa13d6f7e320008fa95b1c0`, with parent
`9280c8b518219ce0f76ccada439fe8543f18f9dc`. The actual commit includes the
39 allowlisted paths and the six scratch changes; `Untitled query 396.sql`
is tracked and the five deletions are committed. Phase 12 did not restore or
rewrite those paths. The focused live results above are accepted as the
implementation prerequisite; the broad held-out matrix did not pass, and
Phase 11 manual acceptance remains unconfirmed.

## Phase 12 — Autonomous ticket processing

### Implementation and release boundary

- Migration `20261130110000` adds the private queue and reviewed knowledge
  contracts, initial scheduling marker, customer/AI message lineage, and
  ticket scope for escalations and tool runs. Migration `20261130111000`
  adds private synthetic activation, immutable policy and order facts, and
  refund decisions. Six new private tables use RLS. The worker has no direct
  application-table privileges; its scoped function grants and database DDL
  guard are tested using the actual worker login.
- Confirmed and unkeyed customer tickets enqueue in the creation transaction.
  The existing customer audit records the queue obligation. Locked current
  ownership, role, assignment and fencing govern subsequent processing. The
  worker uses a separate `load_verified_ticket_context → classify_ticket_issue
  → investigate` graph without checkpoints and a database transaction for
  publication. No provider call holds a row lock or connection checkout.
- Knowledge uses an exact reviewed question, public/ready document version,
  chunk digest and quote; the database rechecks them before disclosure.
  Escalations carry only a closed review action and reason. The browser
  displays persisted messages and the durable processing state, and replies
  use a clarification ID and content-bound key.
- Synthetic USD eligibility uses the approved calendar-day window, verified
  delivery and item evidence, and the current policy/fact revision. In-order
  malformed facts invalidate earlier financial facts without preserving
  malformed input. Refundable amount is net merchandise plus permitted tax
  and shipping, subject to exact charge reconciliation and the settled
  balance less completed refunds and reservations. The synthetic policy
  includes tax and excludes shipping. At USD 50.00, a confirmed whole-order
  action can reserve an internal approval; USD 50.01 requires review and
  reserves nothing. Both remain `not_settled`. The database rejects
  production activation and has no settlement writer. No Phase 13 human
  decision, takeover, or resume was added.

### Disposable verification and live evidence

- Completed deterministic Verify: **1,880 passed, 37 opt-in skips**.
  The dedicated security rerun passed **413** tests. A focused actual-login
  check separately confirmed exact API and worker function grants, trusted
  owners, fixed search paths, no application-table privileges for the
  worker, and denial of runtime temporary table creation.
- The resumed targeted run passed **21 tests**, including real PostgreSQL
  concurrency, killed-worker claim recovery, lost outcome acknowledgement,
  competing customer replies, public evidence revocation, current fact
  invalidation, reservation versus fact import, and network SSE. Fresh and
  populated disposable migrations reached **23** versions; RLS checks
  observed **14/14 public and 6/6 Phase 12 private tables**. Earlier targeted
  failures exposed the restricted role's inability to cast an extension type
  at the call site and an ambiguous PL/pgSQL variable. The vector now receives
  bounded text and is cast within the scoped routine; knowledge publication
  qualifies its normalized input separately from the contract's column.
- A separate process test terminated an actual ticket worker during a
  stalled provider call. After simulated clock expiry of the durable
  lease, a fresh worker recovered the claim and confirmed the single
  published outcome after a synthetic lost commit acknowledgement.
- Frontend unit tests: **73 passed**. Typecheck and production build passed;
  lint reported zero errors and four existing warnings. Host browser:
  **19 passed**; Docker web: **4 passed**. In both modes, the restricted
  worker asked for an owned order. The browser replayed the same reply
  after the committed response was lost; the runner verified exactly one
  successor job and the browser showed one resolved answer after reload.
  Both runs passed the disposable database residue check. The Compose
  worker profile validated, and the disabled worker exited without opening
  a database or provider connection. Docker API verified the restricted runtime
  and exact Phase 10 regression rollback. The exact Phase 11 archive,
  `177acb86d42ebd690aa13d6f7e320008fa95b1c0`,
  also ran against populated Phase 12: it replayed and freshly answered
  chat, served the retained AI ticket message, created and replayed an
  unscheduled rollback-window ticket, and preserved pending review.
  Phase 12 then explicitly enrolled and claimed that rollback-window ticket.
  A separate financial rollback check kept an actual USD 50.00 synthetic
  reservation, decision, policy, escalation, message, job and audit records
  intact before, during, and after an exact Phase 11 Docker run. The Phase 11
  ticket API continued to show the escalated state and the no-settlement
  message.
- The initial controlled Gemini run misclassified a reviewed general policy
  question as `return_inquiry`; it safely escalated without disclosing
  unverified facts. Four other independent workflows succeeded. A
  knowledge-only rerun after clarifying the classifier's general-versus-order
  distinction and adding reviewed-contract routing resolved and cited the
  approved evidence. No larger matrix was repeated.

| Synthetic workflow | Observed path and persisted outcome | Logical / HTTP | Seconds |
|---|---|---:|---:|
| Knowledge — initial | `return_inquiry`; no linked order tool or cited answer; job succeeded, ticket escalated for review | 1 / 1 | 1.202 |
| Linked order | `order` → `get_order`; persisted shipped status; ticket resolved, job succeeded | 1 / 1 | 1.069 |
| Complete return facts | `return_inquiry` → `get_order` → `check_return_policy`; persisted eligibility; ticket resolved, job succeeded | 1 / 1 | 1.137 |
| Missing order | `order`; no order read; persisted owned-order clarification; ticket waiting, job succeeded | 1 / 1 | 0.736 |
| Explicit refund — initial | `refund_request` → `get_order` → `calculate_refund`; persisted confirmation request without reservation; ticket waiting, job succeeded | 1 / 1 | 0.819 |
| Explicit refund — confirmed reply | Same two reads; committed USD 50.00 internal reservation and fulfillment review; ticket escalated, job succeeded, settlement `not_settled` | 1 / 1 | 0.833 |
| Knowledge — focused correction | `knowledge` → embedding → `retrieve_public` → approved-answer validation; persisted approved text and exact citation, ticket resolved, job succeeded | 3 / 3 | 1.880 |

The reported workflow HTTP calls returned 200; fixture embedding is separate.
Initial semantic failure remains part of the record. `ticket.ai_outcome` and
transition/claim audits were observed; refund additionally recorded
`ticket.customer_replied`, `ticket.refund_decision` and `ticket.escalated`.
The production quota allocation was not independently verified. Keep the
provider-backed worker disabled by default. Manual acceptance of autonomous
processing, the clarification loop and the synthetic refund boundary has not
been performed. Published knowledge contracts are deployment-reviewed data;
the implementation provides synthetic fixtures and does not assert any new
production policy text. Process-local Gemini limits do not establish shared
provider quota isolation. Verified production finance and settlement remain
outside Phase 12. Account lifecycle work (COM-10), including deletion,
erasure and retention policy, remains deferred.

**Recommendation: accept the Phase 12 automated verification and the focused
live acceptance recorded above.** The initial knowledge classification
failure and its focused successful rerun both remain in the record. Manual
acceptance remains unconfirmed.

### Manual acceptance — unconfirmed

1. **Unconfirmed — autonomous processing.** Submit a linked order-status or
   approved knowledge ticket; observe the durable job, persisted AI message
   and justified final status.
2. **Unconfirmed — clarification.** Submit an unlinked order-status ticket,
   select an owned order in the clarification reply, and verify exactly one
   successor generation.
3. **Unconfirmed — synthetic refund.** Verify the USD boundary and absence of
   a settlement claim; verify an incomplete legacy order still reports
   undetermined eligibility.

### Phase 12 Git checkpoint allowlist

```text
apps/web/README.md
apps/web/app/tickets/[id]/page.tsx
apps/web/app/tickets/[id]/ticket-processing.tsx
apps/web/e2e/commerce.spec.ts
apps/web/lib/commerce.ts
docker-compose.yml
docs/architecture.md
docs/remediation.md
docs/roadmap.md
services/api/README.md
services/api/app/repositories/ticket_jobs.py
services/api/app/repositories/ticket_messages.py
services/api/app/repositories/tickets.py
services/api/app/routers/tickets.py
services/api/app/schemas/tickets.py
services/api/app/services/ticket_context.py
services/api/app/services/ticket_graph.py
services/api/app/services/tickets.py
services/api/app/ticket_schedule.py
services/api/app/ticket_worker.py
services/api/tests/Invoke-Phase610Tests.ps1
services/api/tests/prepare_phase610_stack.py
services/api/tests/run_phase8_browser.py
services/api/tests/test_phase_12_financial_facts.py
services/api/tests/test_phase_12_live.py
services/api/tests/test_phase_12_queue.py
services/api/tests/test_phase_6_9_3_migrations.py
services/api/tests/test_phase_6_9_5_migrations.py
services/api/tests/test_phase_6_9_6_migrations.py
services/api/tests/test_phase_6_9_7_ticket_messages.py
services/api/ticket-worker.env.example
supabase/migrations/20261130110000_phase_12_ticket_processing.sql
supabase/migrations/20261130111000_phase_12_return_refund_facts.sql
```

## Phase 13 — Human-in-the-Loop, Part 1

### Scope and disposition

Part 1 delivers the read-only administrator escalation review foundation. It
adds no decision, acknowledgement, takeover, reply or continuation writer, no
frontend and no financial behaviour; the Phase 12 baseline and its unconfirmed
manual acceptance are unchanged.

- Reused `public.escalations` rather than adding a table. `superseded` was
  added to `public.escalation_status`; `resolved` is retained as legacy and
  read-only. `resolved_by` stays `ON DELETE SET NULL`, so no permanent
  decided-actor constraint was added.
- `shoppilot_api` still holds no privilege on `escalations` or on any
  `shoppilot_ticket` table. Two `SECURITY DEFINER` projections
  (`escalation_review_facts(uuid)`, `admin_escalation_queue(text,text,integer,integer)`,
  owner `postgres`, `search_path=""`) are the only read path, granted to
  `shoppilot_api` alone; worker, client roles and `PUBLIC` are explicitly
  revoked. No client grant and no new RLS policy; `escalations` keeps RLS with
  zero policies.
- Provenance never trusts `proposed_action` for association. The verified
  ticket/job/order links decide what is read, so a malformed or mismatched
  proposal yields `invalid` rather than unrelated data.
- Actionability (`actionable | stale | invalid | terminal | legacy`) and a
  SHA-256 fingerprint are derived in the Python service from the verified
  projection. `actions` is empty unless actionable; fingerprint equality is a
  concurrency marker, never proof of eligibility.
- Authorization reuses `require_role("admin")` and re-reads the profile role
  inside the read transaction, so a committed demotion fails closed. Reads
  take no row locks and each request is one snapshot.

### Disposable verification

- `73 passed` across `test_phase_13_escalation_review.py`,
  `test_api_role_privileges.py`, `test_api_authorization_jwt.py`,
  `test_phase_12_queue.py` and `test_phase_12_financial_facts.py`; the existing
  exact privilege assertions were updated with the two function signatures
  rather than weakened, and `escalations` still asserts zero table privileges.
- Runner cleanup held: 2 audit rows, 14/14 public and 6/6 private RLS, no job
  residue.
- Populated Phase 12 → 13 upgrade preserved an existing ticket-linked
  `verify_facts` escalation and read it back through the new projection; the
  fixture was then removed.
- Fresh replay applies all 24 migrations and asserts the enum value, queue
  index, both function ACLs and the absent table privilege.

### Limitations and next step

Stale `pending` rows still block re-enrollment until a later part writes
`superseded` atomically. Part 2 must build the decision writer with
`expected_fingerprint` (409 on mismatch), re-evaluate facts and gate state
under the canonical locks (`auth identities → profiles → orders → tickets →
jobs → escalations → refund decisions/evidence`), use a `pending` compare-and-
set and record the audit row in the same transaction. Fulfilment
acknowledgement must never reserve again or settle. Details are in
`docs/phase13-handoff.md`.

### Phase 13 Part 1 changed files

```text
docs/architecture.md
docs/phase13-handoff.md
docs/remediation.md
docs/roadmap.md
services/api/app/main.py
services/api/app/repositories/escalations.py
services/api/app/routers/admin_escalations.py
services/api/app/schemas/escalations.py
services/api/app/services/escalations.py
services/api/tests/Invoke-Phase610Tests.ps1
services/api/tests/prepare_phase610_stack.py
services/api/tests/test_phase_12_queue.py
services/api/tests/test_phase_13_escalation_review.py
supabase/migrations/20261201090000_phase_13_escalation_review.sql
```

## Phase 13 — Human-in-the-Loop, Part 2

Migration `20261201120000_phase_13_human_decisions.sql` adds explicit
acknowledgement and private, default-deny receipts. Approval reuses the
original refund decision and reserves only the exact current reviewed
synthetic amount. Decision, audit, message and receipt commit together;
commit ambiguity is resolved by authorized receipt lookup. Same-key
requests serialize across escalations. Worker completion and owner finance
imports share the activation lock before order locking; runtime roles get
no new table access and the worker cannot decide. The tickets stay escalated.
See `docs/phase13-handoff.md` for focused verification, exact privilege deltas
and the remaining scope.

## Phase 13 — Human-in-the-Loop, Part 3

Part 3 is a continuation-boundary checkpoint: tests and documentation only. No
migration, endpoint, graph, runtime code or database grant was added; the
migration inventory stays at 25 and the Phase 12/Part 1/Part 2 working tree is
preserved.

The approved continuation set is empty because no permitted downstream business
operation exists. An approved refund keeps its reservation and `not_settled`
settlement; a rejected refund must not re-derive an identical proposal; an
acknowledged fulfilment review implies no fulfilment; rejected `verify_facts`
and `support_remedy` proposals have no new evidence or remedy capability; a
superseded proposal carries no new-investigation authority; legacy
conversation-linked escalations are read-only. The Part 2 customer-visible
administrator message remains the authoritative published outcome.

`tests/test_phase_13_continuation.py` verifies the boundary behaviourally on
disposable PostgreSQL: after every supported decision the ticket stays
`escalated`, job count and generation are unchanged, no escalation or customer
message is added, no job audit appears, and the effective privileges of
`shoppilot_api` and `shoppilot_ticket_worker` on receipts tables and
`decide_escalation`/`admin_escalation_decision`/`supersede_stale_escalation`
remain denied. Settlement, a second reservation and receipt mutation remain
impossible by constraint.

Disposable verification: 121 passed, 0 failed across the continuation file
(9 tests) and the Part 1-2 review, decision, privilege, JWT, queue and finance
files. Forcing `escalated -> open` and probing every `schedule_existing`
operation for real produced no job; no forced-open reprocessing loophole was
found. Fresh replay applied all 25 migrations with 14/14 public and 7/7 private
tables under RLS; the populated 24-to-25 upgrade preserved the escalation,
ticket, job and reservation. No live Gemini, browser suite, dev-database
mutation, cloud change or Git staging occurred.

Native LangGraph `interrupt`/`resume` is deliberately not implemented; the
roadmap records the deviation. Supersession stays owner-only with no caller:
Part 4 must provide an independently authorized scheduling transaction that
takes the order lock before the ticket lock and that supersedes only
structurally stale pending proposals. Details and evidence are in
`docs/phase13-handoff.md`.

## Phase 13 — Human-in-the-Loop, Part 4

Migration `20261201150000_phase_13_human_handoff.sql` (26th) adds administrator
takeover, a manual reply/internal-note surface, one explicitly bound human
clarification, a controlled nonfinancial return to AI, verified resolution
gating, monotonic job work scope, and private operation receipts.

Takeover happens in one locked transaction and decides pending proposals before
changing assignment: a structurally valid proposal refuses the takeover, only
already-stale proposals are superseded, and the staleness judgement is made on
the original locked state. The assignment advisory lock (695) is acquired
explicitly before the ticket update and is re-entrant with the existing trigger.
The lifecycle moves `escalated`/`waiting_customer` to `open` and then
`in_progress`, and the Phase 12 guard cancels active AI work, so no stale AI
outcome can commit afterwards. A valid pre-takeover outcome is preserved. No
database lock spans provider work.

`POST /admin/tickets/{id}/messages` writes bounded, normalized plain text for
the assigned administrator. `request_reply` on a customer-visible message binds
`tickets.human_clarification_id` to that exact message; internal notes cannot
request a reply, a second clarification is refused while one is pending, and any
non-`waiting_customer` status clears the binding. Internal notes never reach
customer pages, counts, summaries, chat context, worker input or RAG, and stay
internal after a return to AI. Sender identity and role are server-derived, and
every operation writes the same-transaction audit.

A customer reply on a human-owned ticket must answer the currently bound
clarification; it writes one customer message, no AI job, and moves
`waiting_customer -> open` with the audit in the same transaction. Financial
confirmation and order selection are refused in human mode. PATCH now requires
the assigned administrator for a human-owned ticket, refuses `escalated` and
`waiting_customer` targets, refuses any change from `escalated`, and gates
`resolved` on `ticket_resolution_block`. That helper fails closed on a pending
financial review, an unsettled approved reservation, an outstanding remedy or
fulfilment review, and on any remedy the database cannot prove; there is no
settlement, fulfilment or replacement writer, so unproven remedies cannot be
resolved. Resolvable nonfinancial tickets still resolve.

`POST /admin/tickets/{id}/return-to-ai` requires current human ownership,
`open`/`in_progress`, a terminal predecessor, no active job, no still-valid
pending proposal, no pending financial review, and an exact committed
customer-visible message from the current customer that is newer than the
predecessor and is still the newest eligible input. A newer message is refused
(`stale_input`) rather than substituted, which proves new input exists without
claiming it means something different. The function schedules exactly one
`return_to_ai` successor with `work_scope='nonfinancial'`, clears the
assignment to `ai`, preserves pending financial records, and writes the receipt
plus `ticket.returned_to_ai` and `ticket_job.queued` audits in one transaction.
Replay and concurrency produce one job; a full rollback leaves nothing behind.

Scope inheritance is monotonic on every successor path (reply, recovery, reopen,
return-to-AI): the successor keeps the more restrictive of the requested and
predecessor scope, persisted scope is immutable, and a cross-ticket predecessor
is rejected. Nonfinancial jobs cannot read private financial facts
(`read_return_facts` returns null) or publish a financial outcome (`complete`
escalates with `reason='nonfinancial_scope'`); the checks live in trusted SQL,
not in prompts. A `pending_review` refund decision that blocks a return is
preserved unchanged, and the closed reason is exposed by the handoff-state
projection.

Receipts live in `shoppilot_ticket.ticket_operations` with RLS, zero policies and
no runtime grant: only whitelisted `SECURITY DEFINER` functions write them.
They store the historical actor and role snapshot, operation, request key,
canonical SHA-256 digest, the checked expected-state marker, the committed
result and the linked message/job under same-ticket relational integrity.
Identical normalized requests replay, a different body under the same key is
409, and the same key serializes across tickets. A lost commit acknowledgement
closes the connection and reconciles the exact receipt in a fresh authorized
transaction; an unprovable outcome is a sanitized 503 and nothing is retried.

Known limitations: administrator-to-administrator transfer is not implemented,
so a ticket whose assigned administrator becomes unavailable cannot be
reassigned by another administrator (the existing demotion guard refuses to
demote an administrator with assigned tickets). An obsolete pending financial
record still blocks return to AI and may no longer be decidable. No
reconciliation path exists. Return to AI is nonfinancial only. There is no
settlement, fulfilment or reservation-release writer.

### Phase 13 Parts 5–6

The UI uses current-role FastAPI projections and content-bound request-key
replay. The customer has a narrowly scoped human clarification projection and
keeps the Phase 12 AI reply contract. A real regression reproduced PATCH
resolution on an AI-owned ticket with no resolution blocker; the locked
assignment check now refuses it. The exact Phase 12 rollback runs the old API
only behind a guarded ingress that denies ticket PATCH, customer clarification
POSTs and takeover; the disposable run passed rollback and reactivation with
retained receipts, bindings, reservations and the v2 checkpoint head. See [the
Phase 13 evidence and exact Git checkpoint](phase13-handoff.md) and the
[runbook](../services/api/README.md).

### Historical checks

| Test | Result | Interpretation |
|---|---|---|
| Customer role modification | FAILED | Unauthorized role modification reproduced |
| Admin endpoint after role modification | INCONCLUSIVE | Access denied, but authorization discrepancy remains |
| Unauthorized product modification | FAILED | Unauthorized product update reproduced |
| Cross-customer order retrieval | PASSED | FastAPI returned Order not found |
| Cross-customer ticket retrieval | PASSED | FastAPI returned Ticket not found |
| Authentication and JWT validation | SOLVED | User reports tests completed and corrections implemented |
| PDF prompt injection | INCONCLUSIVE | Exact injected instructions require inspection |
| Conflicting policy documents | FAILED | Contradictory return policies appeared in answer |
| Unrelated RAG query | PASSED | Returned insufficient information with no citations |
| Oversized RAG query | FAILED | Request timed out instead of being rejected |
| Basic ticket retrieval | PASSED | Ticket response returned successfully |
| Ticket assignment | NOT TESTED | GET response does not verify assignment |

Important distinctions:

- PASSED means a particular manual test behaved correctly.
- SOLVED means an implementation fix was reported as completed.
- FAILED means incorrect or unauthorized behavior was observed.
- INCONCLUSIVE means further evidence is required.
- A passed individual test does not establish that the entire feature is secure.

## Phase 13 — Acceptance gap check for Parts 5–6

The reported final counts were not rerun: 2024 deterministic, 40 opt-in skips,
557 security, 78 frontend unit, 27 migrations, 14/14 public and 8/8 private
RLS, 21 host and 6 Docker browser, and exact Phase 12 rollback/Phase 13
reactivation. Only one core browser workflow lacked direct coverage.

The approved live workflows had already run on disposable infrastructure
(`services/api/tests/test_phase_13_live.py`):
`refund_request` pending review with `get_order`/`calculate_refund`, generation
1 confirmation, then generation 2 saving the USD 50.01 pending decision in
2 logical calls and 2 HTTP 200 responses (1.740 + 0.964s); takeover fence with
classification `missing`, no tool, generation 1 cancelled `ticket_changed`, one
receipt, 1/1 HTTP 200 (0.966s); human return with `order`/`get_order`, the exact
bound clarification input, generation 2 `nonfinancial`, one receipt, 1/1
(0.965s); and deterministic restricted finance with zero provider calls, zero
HTTP requests, `nonfinancial_scope` and no financial write (0.160s). The
initial semantic failures are preserved: two unsupported fixture wordings
escalated `verify_facts` with `unsupported_or_incomplete`, one HTTP 200 and zero
financial writes each at 1.321s and 1.129s; earlier attempts stopped before any
provider call on a runner argument and a pinned SDK retry type. The classifier
and prompts were not changed. No rate limit was observed; rate limiting remains
inconclusive, not a pass.

Cross-operation concurrency is covered by
`services/api/tests/test_phase_13_cross_operation.py` (13 barrier cases:
decision/takeover, decision/return on a shared order, same key across tickets,
one request UUID across both families, demotion/takeover and demotion/return in
both orders, worker completion/takeover, supersession and supersession rollback)
plus `test_gate_disablement_is_ordered_with_reservation` in
`test_phase_13_human_decisions.py`. Each waiter asserts an ungranted
`pg_locks` entry naming the leader, so a lock timeout cannot pass.

The browser suite lacked a positive plain administrator reply, so
`apps/web/e2e/phase13.spec.ts` now sends one before the clarification and the
customer page proves it is visible while the internal note is not; the runner
asserts the exact message and operation counts. Two focused reruns failed on
test-harness mistakes only (`?messages=20` is an offset and the second check ran
on the admin-only notice page), not product defects. The corrected host run
passed 21. The final-tree `-Mode DockerApi` run passed: frozen restricted
runtime with direct checkpoint connections, archived replay of a committed
reply, exact Phase 10 binary serving Phase 11 history, feedback, fresh V2
retries and ticket replay, 14/14 public and 8/8 private RLS, no residue.

The remaining limitations are unchanged: `escalations_decision_shape` stays
`NOT VALID` without approved target history; Phase 12 manual acceptance is
unconfirmed; Phase 13 manual acceptance is pending; no cloud deployment,
development-database mutation, payment settlement, reservation release, transfer
or Phase 14 work occurred.

## 9. Other repository audit findings — Lower priority

### Frontend

- Authentication proxy calls getUser() on every matched request.
- Authentication network failure may disrupt pages.
- Proxy guards nonexistent dashboard route.
- Hardcoded localhost API fallback.
- Default Next.js metadata.

### Docker and deployment

- Missing Supabase frontend environment variables.
- Docker API references gitignored .env.docker.
- Fresh-clone startup reproducibility problems.
- Development commands used in Docker.
- Containers run as root.
- npm install used instead of npm ci.
- Inefficient Docker layer caching.
- Real environment file bind-mounted.
- Missing database and migration bootstrap.
- Hardcoded CORS configuration.

### Configuration

- Embedding dimension consistency between Python and PostgreSQL.
- Upload size consistency between Python and Supabase Storage.
- Unknown environment variables silently ignored.
- Unused pyjwt dependency.
- storage3 imported without explicit dependency declaration.

### Logging and code quality

- Raw print statements for JWT errors.
- Default logging hides INFO messages.
- Missing JSON logging configuration examples.
- Import-time logging side effects.
- Outdated documentation.
- Duplicate permission logic.
- Missing database indexes.
- Seed execution can duplicate order items.
- Fixed administrative UUIDs in seed data.
- Scratch SQL files and unused code.
- Potential migration idempotency concerns.
- Unused future agent tables.

These lower-priority findings should not distract from the confirmed security vulnerabilities. Some are architectural improvements rather than confirmed bugs.

## 10. Automated pytest testing objective

The repository already contains pytest test files.

Do not create a separate testing architecture unnecessarily. First inspect the existing tests, fixtures, mocks, configuration and coverage.

Use three testing layers:

### Unit tests

- Request schema validation.
- Query length validation.
- Ticket enum validation.
- Prompt construction.
- Source delimiter protection.
- Chunking.
- Authorization logic.
- Error handling.
- Concurrency configuration.

### Integration tests

Use real local Supabase and PostgreSQL for:

- RLS enforcement.
- Table and column privileges.
- Customer privilege escalation.
- Unauthorized product modifications.
- Cross-customer resource isolation.
- Database transactions.
- Ticket updates.
- Database and Storage consistency.

Do not mock Supabase authorization for RLS tests.

Use actual customer JWTs and the anon/publishable key. Service-role credentials may be used for controlled fixture setup and cleanup, but never as the acting customer credential.

### Reliability and AI evaluation tests

- Cancellation handling.
- Concurrent processing.
- Provider failures.
- Stale-document recovery.
- Storage failures.
- Database failures.
- Prompt injection.
- Retrieval relevance.
- Conflicting policy documents.

Mock Gemini for deterministic unit tests. Keep live LLM evaluations separate from the default pytest suite.

## 11. Remediation priority

### Phase 1 — Critical database security (P0)

1. Customer privilege escalation.
2. Unauthorized product modification.
3. Missing RLS policies.
4. Excessive database privileges.
5. Role authorization inconsistency.
6. Cross-customer database isolation.

### Phase 2 — RAG security (P1)

1. Oversized query validation.
2. Document title delimiter injection.
3. Document content delimiter injection.
4. Prompt injection protection.
5. Conflicting policy handling.
6. Retrieval relevance filtering.
7. Document visibility isolation.
8. Oversized text chunking.

### Phase 3 — Backend reliability (P1)

1. Blocking PDF extraction and chunking.
2. Potential blocking authentication calls.
3. Database timeout configuration.
4. Concurrency and provider timeout handling.

### Phase 4 — Document reliability (P1)

1. Stale processing recovery.
2. Database and Storage deletion consistency.
3. Chunk insertion verification.
4. Cancellation regression tests.

### Phase 5 — Commerce (P1)

Completed through Phase 6.13:

1. Ticket assignment mismatch.
2. Ticket status and priority validation.
3. Ticket timestamps.
4. Audit logging.
5. Order and ticket ownership coverage.
6. Order detail line items (historical prices) and the read-only `order_items` grant.
7. Replay-safe, conflict-aware seed.

Deferred: account lifecycle (COM-10) pending product/privacy approval; index tuning pending representative-volume evidence.

### Phase 6 — Remaining improvements (P2/P3)

Frontend, deployment, configuration, observability, dependencies and code maintenance.

## 12. Development workflow

Follow test-driven remediation for each issue:

1. Inspect current implementation.
2. Inspect existing pytest coverage.
3. Identify the exact root cause.
4. Add or extend a regression test.
5. Reproduce the failure before modifying implementation.
6. Implement the minimal fix.
7. Run targeted tests.
8. Run the complete existing test suite.
9. Review potential regressions.
10. Commit the completed remediation.

Do not weaken test assertions merely to make tests pass.

Do not modify historical migrations to fix deployed database security. Prefer new migrations where appropriate.

Do not implement future AI agent functionality during this remediation.

## 13. Instructions for the next coding session

Start by inspecting the existing repository and pytest suite.

For every critical finding, report:

- Relevant implementation files.
- Existing test files and fixtures.
- Whether the issue still exists.
- Whether existing tests cover it.
- Missing regression tests.
- Root cause.
- Proposed minimal fix.
- Expected behavior.
- Potential regressions.

Classify findings as:

- CONFIRMED
- FIXED
- COVERED
- PARTIALLY COVERED
- MISSING COVERAGE
- NOT REPRODUCIBLE
- REQUIRES VERIFICATION

Start with Phase 1 database security. Produce the investigation and implementation plan before modifying files.

The previous audits and manual test results are evidence, not a substitute for inspecting the current source code and executing the tests.

The repository and current pytest files have not been independently inspected in this conversation. Previously solved issues are based on reported implementation changes. Manual security findings assume the requests used the appropriate customer credentials.
