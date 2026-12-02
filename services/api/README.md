# ShopPilot AI API

Phase 8 uses the existing order and ticket routes. Customer-facing GETs add
`customer_view=true`, which requires a current customer role and applies
ownership to rows and counts. The omitted flag retains the existing
administrator and customer behavior.

`POST /tickets` accepts optional `client_request_id` (UUID). Reuse the key
with the original validated details after an uncertain result. An identical
request returns `201` with the existing ticket; different details under the
same customer/key return `409`. Legacy callers may omit the key. The ticket
and `ticket.created` audit event commit atomically. No ticket processing
worker is started by the creation call.

The forward migration is
`supabase/migrations/20261128100000_phase_8_ticket_creation_idempotency.sql`.
Verify fresh and populated upgrades against a disposable database from the
repository root:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify
```

For an approved release, apply the migration before deploying the API, then
deploy the web app. On application rollback, roll back the web app before
the API and leave the additive schema in place.

## Phase 9 conversation memory

Chat uses the pinned LangGraph async PostgreSQL saver for execution markers
and PostgreSQL messages for the authoritative transcript. An unanswered
retry starts a fresh graph attempt; there is no mid-node provider resume.
Only customer topics enter reformulation. An unclear reference can abstain
even when a previous assistant response discussed it. The chat and SSE
contracts, public-only evidence checks and Phase 8 order card stay the same.

Deploy `20261129090000_phase_9_checkpoints.sql` and
`20261129100000_phase_9_conversation_memory.sql` before starting one active
API process. Use a restricted `shoppilot_api` DSN on a direct PostgreSQL or
Supabase **session-mode** connection. A transaction-mode DSN is unsupported
for the saver’s session settings and pipelining. Use the deployment role
only for migrations; startup performs read-only validation. For an approved
local migration outside verification, run `npx.cmd supabase@3.4.0 migration up --local`
from the repository root after confirming the target. Verification instead
uses the disposable commands in this README.
For an approved remote release, use the deployment DSN:
`npx.cmd supabase@3.4.0 migration up --remote="$env:DEPLOYMENT_DATABASE_URL"`.

On Windows, run Uvicorn with a selector event loop (the default Proactor
loop does not support async psycopg):

```powershell
Set-Location services\api
uv sync --frozen
uv run --frozen python -c "import asyncio, uvicorn; asyncio.run(uvicorn.Server(uvicorn.Config('app.main:app', port=8000, proxy_headers=False)).serve(), loop_factory=asyncio.SelectorEventLoop)"
```

Drain the old API before starting the next writer. On rollback, keep all
additive schema and data and redeploy the Phase 8 binary. Message inserts
from that binary continue to receive a database-generated memory position.
The inherited PostgreSQL `TEMP` privilege is unchanged.

## Document ingestion claims (Phase 6.12)

`supabase/migrations/20261126120000_phase_6_12_ingestion_claims.sql` adds two
nullable claim columns and two CHECK constraints in one atomic `ALTER TABLE`.
It makes no grant or RLS change and preserves existing rows.

Deploy with document ingestion downtime. Drain old API workers and stop old
document mutations; mixed versions are unsupported. Preview and apply with the
deployment target's normal runner (`npx.cmd --yes supabase@3.4.0 db push
--dry-run`, then `db push`), confirm the claim migration history entry, and
check startup health before restoring traffic.

On rollback, keep the additive migration. Use a build that retains
database-first DELETE, or disable document DELETE until one is available. Stop
and drain ingestion and recovery, inspect affected `processing` rows, then
transition abandoned claims in one transaction while keeping their chunks and
Storage objects:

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

A recovery-only rollback can set `INGESTION_RECOVERY_ENABLED=false`, which
leaves fencing and delete ordering in place. Rerunning the raw migration SQL
after success fails because the definitions already exist; inspect migration
history and the table definition if deployment is interrupted.

## Phase 10 chat routing and application rollback

The chat graph classifies knowledge, product, order, ticket, refund and
chitchat, with an explicit clarification outcome. Only general knowledge
and narrowly supported product guidance use public RAG. Chat cannot inspect
live commerce data or perform business actions. The existing `POST /tickets`
flow remains separately customer-confirmed. No migration, grant, or API/SSE
schema change is required beyond the deployed Phase 9 schema.

To roll back Phase 10 to Phase 9:

1. Drain and stop **all** chat writers. Verify the target and retain the Phase 9
   schema. Set `CHAT_CHECKPOINT_ROLLBACK_DSN` through the deployment secret
   mechanism to that target's restricted `shoppilot_api` direct/session DSN.
2. From the Phase 10 `services/api` directory run
   `uv run --frozen python -m app.core.rollback_chat_checkpoints --writers-drained`.
   Each batch removes only checkpoint rows, pending writes, and blobs for
   up to 100 registered conversation threads with a v2 snapshot, including
   v2 input-only snapshots. The registry, messages, summaries and feedback are
   retained. On failure keep chat drained and rerun after resolving the error;
   already committed batches do not need to be restored.
3. Start only the exact Phase 9 release
   `7a1a3c52104959cdd5ae729816f756410e0bfd7d`. Verify an owned committed
   replay and a fresh unanswered retry. Do not run a reverse migration.

The Phase 9 rollback exercise is available in `tests.run_phase8_browser`
with `--phase9-rollback` on a marked disposable stack; `-Mode AgentLive` is opt-in and
sends synthetic data to Gemini. See `docs/roadmap.md` for Phase 9 verification
results and acceptance status.

## Phase 11 customer tools

The FastAPI chat and SSE contracts are unchanged. One bounded Gemini call
classifies intent and handles catalog selection. The selected business handler
uses a deterministic proposal for ordinary reads or one bounded, intent-scoped
selection call. It can execute one allowlisted read and renders the result
deterministically.
The registry, inputs, outputs, and authorization rules are documented in
[`docs/architecture.md`](../../docs/architecture.md#agent-tools). Only the
keyed, authenticated `POST /tickets` can call `create_ticket`; retain the same
key and normalized content after a connection failure or 503. A key reused
with different content still returns `409`. Unkeyed requests retain their
existing non-idempotent HTTP behavior.

Deploy with chat and ticket writers drained and the old API stopped. Run the
additive migration as the deployment role, verify 21 versions, 14/14 public
tables with RLS, and the Phase 11 function ACLs, then start one API writer.
For an intentionally selected local stack (from the repository root):

```powershell
npx.cmd --yes supabase@3.4.0 migration list --local
npx.cmd --yes supabase@3.4.0 migration up --local
npx.cmd --yes supabase@3.4.0 migration list --local
```

For verification use the disposable harness, which uses temporary project
identities and offset ports:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh -PortOffset 2361 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify -PortOffset 2411 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Targeted -PortOffset 2421 -Offline -TestPath @('tests/test_phase_11_tools.py','tests/test_phase_11_postgres.py','tests/test_phase_10_postgres.py','tests/test_phase_6_13_isolation.py','tests/test_phase_10_graph.py','tests/test_phase_10_intent.py','tests/test_admin_metrics_units.py','tests/test_metrics_registry_units.py','tests/test_phase_9_memory.py::test_delivery_cancellation_keeps_the_shielded_commit')
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -PortOffset 2331 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -DockerWeb -PortOffset 2341 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode DockerApi -PortOffset 2351 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode ToolsLive -PortOffset 2371 -Offline
```

`ToolsLive` uses Gemini with synthetic data and configured credentials and
prints raw selection output and serialized schemas for those synthetic cases.
Run the original and held-out cases together once after deterministic Verify;
report semantic failures and stop for review.
`DockerApi` rehearses rollback to `9280c8b518219ce0f76ccada439fe8543f18f9dc`.
To roll back Phase 11, drain both kinds of writers, stop the Phase 11 API and
start only that exact Phase 10 binary. Keep the additive schema, the V2
checkpoints, and all authoritative data. **Do not run the Phase 9 purge**.
Verify owned committed replay, history/feedback, unanswered retry, and
same-key ticket replay. Conversation ownership remains immutable through
rollback; previous disclosures remain snapshots for the original owner.

## Phase 12 ticket worker (acceptance pending)

The API queues a job in the ticket creation transaction. The worker requires
its own `shoppilot_ticket_worker` DSN, provisioned outside Git. The ticket
worker is off by default. Start one provider-backed worker only after
verifying an independently enforced allocation; another key in the API's
project is insufficient. Disposable live verification can run in isolation
with `TICKET_WORKER_QUOTA_MODE=disposable`. Set the other values from
`ticket-worker.env.example` in a secret environment or the ignored Compose
file `services/api/.env.ticket-worker`.

Once the release is accepted, on an explicitly selected local deployment
only, drain existing writers and apply the additive migrations from the root:

```powershell
npx.cmd --offline --yes supabase@3.4.0 migration list --local
npx.cmd --offline --yes supabase@3.4.0 migration up --local
npx.cmd --offline --yes supabase@3.4.0 migration list --local
```

Start the updated API and web, and verify one confirmed ticket queues one
job. After validating the restricted role and quota, start the worker:

```powershell
Set-Location services/api
uv run --frozen python -m app.ticket_worker
```

Or from the repository root use `docker compose --profile ticket-worker up
--build ticket-worker`. An operator can preview `uv run --frozen python -m
app.ticket_schedule <ticket-uuid>` from `services/api` with
`TICKET_DEPLOYMENT_DATABASE_URL` set for the reviewed target. `--apply` makes
the audited changes. `--operation reopen|recovery --predecessor <job-uuid>`
requires one explicit predecessor and ticket. Do not run deployment commands
against the development database for verification.

Phase 12 synthetic activation is database-owned and off on migration. Only
explicitly approved, isolated synthetic fixtures qualify. A checkout, worker
flag, or client request cannot activate it. Decisions remain `not_settled`.

Disposable verification commands (from the repository root):

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh -PortOffset 2701 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify -PortOffset 2621 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -PortOffset 2801 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -PortOffset 2681 -Offline -DockerWeb
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode TicketRollback -PortOffset 2681 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode TicketRollbackFinancial -PortOffset 2681 -Offline
```

Both browser modes include a clarification replay against the restricted
worker with a deterministic classifier. The runner verifies the two durable
generations and checks the disposable database for residue.

Use `-Mode TicketLive` only for the controlled synthetic Gemini suite;
`-TicketKnowledgeOnly` runs only its knowledge workflow. Live provider
failures are separate from deterministic acceptance.

For binary rollback, stop claiming, drain or wait out the bounded lease and
verify no valid claim remains. Stop the worker, roll back web before API,
and run the exact Phase 11 image from
`177acb86d42ebd690aa13d6f7e320008fa95b1c0`. Retain both additive migrations,
business records and V2 chat checkpoints. Do not run the Phase 9 purge.
After restoring Phase 12, preview and audit explicit enrollment of eligible
rollback-window tickets with no prior job. Recheck outstanding reservations
and retained jobs before starting claims.

## Phase 13 support release runbook

### Local startup and migration

For a reviewed local target, quiesce writers and verify the target before
applying the additive migrations. The disposable verification commands below
never need access to the development database.

```powershell
npx.cmd --offline --yes supabase@3.4.0 migration list --local
npx.cmd --offline --yes supabase@3.4.0 migration up --local
npx.cmd --offline --yes supabase@3.4.0 migration list --local
```

Provision role passwords out of band. In the selected local database's
owner `psql` session, use `\password shoppilot_api` and
`\password shoppilot_ticket_worker`; do not grant either role additional
privileges. Set `DATABASE_URL` to the restricted API role on a direct or
session-mode connection and `TICKET_WORKER_DATABASE_URL` to the restricted
worker role. Use `.env.example`, `ticket-worker.env.example`, and the web
README for variable names. Keep all real values in a secret environment or
ignored files.

Run each service in its own terminal from the repository root:

```powershell
# API on Windows
Set-Location services/api
uv sync --frozen
uv run --frozen python -c "import asyncio, uvicorn; asyncio.run(uvicorn.Server(uvicorn.Config('app.main:app', port=8000, proxy_headers=False)).serve(), loop_factory=asyncio.SelectorEventLoop)"
```

```powershell
# Web
Set-Location apps/web
npm run dev
```

```powershell
# Worker, only after explicitly enabling it and verifying its independent quota
Set-Location services/api
uv run --frozen python -m app.ticket_worker
```

From the root, the Compose worker alternative is
`docker compose --profile ticket-worker up --build ticket-worker`. Stop it
with `docker compose --profile ticket-worker stop ticket-worker`; interrupt a
foreground worker in its terminal. Wait for work to finish or lease expiry
and verify there are no live claims before swapping binaries. The operator
preflight is `SELECT count(*) FROM shoppilot_ticket.jobs WHERE status =
'running' AND lease_expires_at > clock_timestamp();` in the selected database
as owner. Do not clear worker tokens or rewrite business records as a drain
mechanism. The provider-backed worker is disabled by default;
`TICKET_WORKER_QUOTA_MODE=disposable` only applies to isolated provider tests.

The disposable harness provisions both login roles and creates reviewed
synthetic policies and facts using the fixtures in
`tests/test_phase_12_financial_facts.py`. Its owner connection runs
`SELECT shoppilot_ticket.enable_synthetic(marker, approval)` with the matching
database comment and a recorded approval reference; the isolated runner sets
that marker. Disable as owner with
`DELETE FROM shoppilot_ticket.synthetic_activation WHERE singleton;` and verify
`SELECT shoppilot_ticket.synthetic_enabled();` is false. Disable before
changing the marker. This does not release reservations. Keep activation off
outside a reviewed, designated synthetic database.

### Disposable verification and rollback

Run from the repository root, with a free port offset for each stack. Run
host web builds serially. All tests leave migrations installed on their
disposable target until teardown.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Verify -PortOffset 2621 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Fresh -PortOffset 2701 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -PortOffset 2801 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -PortOffset 2681 -Offline -DockerWeb
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode DockerApi -PortOffset 2901 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Phase13Live -PortOffset 2731 -Offline
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Phase13Rollback -PortOffset 2921 -Offline
```

`Phase13Live` uses the configured Gemini key only for the disposable synthetic
provider cases; the restricted financial route uses deterministic provider
output. Rate limits leave that live case inconclusive. Use `-TestPath` to
repeat only an unresolved case. For example:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Phase13Live -PortOffset 2731 -Offline -TestPath 'tests/test_phase_13_live.py::test_phase13_live_acceptance[human-return]'
```

`Phase13Rollback` exports web and API from
`c42ec0a25f548700dbd6f4e2b3d8dcf0ada22a60`, installs with `npm ci --offline`
and `uv sync --frozen --offline`, and runs on the populated 27-migration
schema. Stop Phase 13 writes and new worker claims; fence active processing
and disable synthetic activation. Switch web first, then API. Keep the
Phase 12 worker and all operator scheduling tools disabled throughout. The
old API runs only under a guarded loopback listener in the harness: reads,
ticket creation/keyed replay, and chat send are allowed; ticket PATCH,
customer clarification POSTs, and other mutations are denied. Do not expose
a second unguarded listener. The old worker lacks the exact work-scope
contract and cannot safely run restricted jobs. Retain receipts, notes,
clarifications, reservations, scope metadata, and V2 checkpoint history. The
chat writer compacts to the retained v2 head before each send, so the rollback
check requires that head, not every earlier checkpoint, to survive.

Reactivate Phase 13 API before web. Verify the current projections, retained
receipts and ownership, scope and safe job recovery before resuming any
current worker. Normal Phase 12 creation leaves a queued generation; do
not enqueue it again. For genuinely unscheduled eligible tickets only,
preview `uv run --frozen python -m app.ticket_schedule <ticket-uuid>` from
`services/api`, with `TICKET_DEPLOYMENT_DATABASE_URL` set for the reviewed
target. Use `--apply` separately after reviewing the result. Historical
decisions are never automatically reprocessed.

### Manual release acceptance — pending

In an interactive PowerShell terminal, run:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Phase13Manual -PortOffset 2861 -Offline
```

Choose a temporary password at the hidden prompt. The runner prints the
disposable account names and ticket links. Open administrator and customer
sessions in separate browser profiles. Prompts pause so the operator can
record evidence, then print the authoritative database results. Provider
calls are not needed.

1. **A — Human financial decision.** At the supplied review link, confirm
   USD 50.01 and approve it. Verify one USD 50.01 internal reservation,
   `not_settled`, and the customer's administrator message. Record A and B
   before continuing at the first prompt.
2. **B — Takeover and conversation.** Take over the supplied handoff ticket.
   Request clarification and add a separate internal note. As the customer,
   reply `What is the status of my linked order?` to the bound clarification.
   Verify no internal note in the customer view, human ownership and one
   unchanged predecessor job. Continue at the first prompt to print A/B
   evidence and start the deterministic worker.
3. **C — Nonfinancial return.** In the administrator workspace, refresh and
   confirm return with the exact new customer input. Verify one generation 2
   job with `nonfinancial` scope, a persisted order-status result, and the
   same historical reservation and `not_settled`. Record C before continuing
   at the second prompt and letting the disposable stack shut down.

Record operator, date and outcome for A/B/C separately. Automated browser
verification is not manual acceptance. Phase 12 manual acceptance remains
unconfirmed.

## Phase 14 guardrails

From the repository root, apply the additive migration to the intended local
stack with `npx --yes supabase@3.4.0 migration up --local`. Restart the API
using the startup command above. Automated verification uses the disposable
runner; it does not apply migrations to the developer stack.

The database owner can tune the rows in `shoppilot_guardrail.request_policy`,
`concurrency_policy`, and `queue_policy`. The public catalog uses the transport
peer, with proxy headers disabled in the supported API start commands. Deploy
behind an ingress that enforces connection, upload and authenticated/anonymous
rate limits suitable for that environment.

Development request defaults and accounting points:

| Request class | Default | Accounting point |
|---|---:|---|
| `chat_attempt` | 60/min | Every authenticated send attempt, including committed replay, duplicates and conflicting keys |
| `chat_send` | 20/min | Fresh user-message transaction, once the new key wins; replay and retry of the same unfinished message do not consume a second send |
| `rag_query` | 20/min | Admission and interactive lease before retrieval or provider work |
| `ticket_attempt` | 30/min | Every authenticated create attempt, including a committed replay |
| `ticket_create` | 10/hour | Winning ticket insert, in the same transaction as queue and audit creation |
| `customer_reply` | 30/min | Customer clarification attempts, including receipt replay |
| `admin_write` | 60/min | Document visibility/deletion, human escalation decisions, takeover, messages and return to AI |
| `document_upload` | 5/min | After multipart parsing and authorization, before document processing |
| `public_catalog` | 300/min/bucket | One of 256 fixed transport-peer hash buckets; detail and list share the class |

Quotas are fixed, epoch-aligned windows against the PostgreSQL clock. A denial
returns the rounded-up remaining window as `Retry-After`. Interactive leases
permit 64 global and 4 per actor; uploads permit 4 global and 2 per admin.
Queue capacity defaults to 256 global and 32 per customer; failure rolls back
the operation and returns a retryable 503 with a 5-second hint. Provider
permits remain held through synchronous transport settlement. See
[`docs/architecture.md`](../../docs/architecture.md#guardrails-phase-14) for the
architectural controls and accepted limits.

Before enabling Gemini in production, verify the Google project, exact model
names, provider limits and any sharing with other applications. Have the
database owner insert one row per model in `shoppilot_guardrail.provider_budget`:

| `quota_group` | `model` | Required verified configuration |
|---|---|---|
| `generation` | Configured `GEMINI_GENERATION_MODEL` | `rpm`, input `tpm`, `max_active`, and `rpd` if the limit applies |
| `embedding` | `gemini-embedding-2` | `rpm`, input `tpm`, `max_active`, and `rpd` if the limit applies |

Set `ENVIRONMENT=production` and `GEMINI_SHARED_BUDGET=true` in the API
environment, then start the API. Startup checks both model policies. No
provider limit is seeded by the migration. Leave `TICKET_WORKER_ENABLED=0`
unless the established independent allocation and deployment gate have been
verified; the disposable worker and API can be tested against a common
synthetic policy. The database does not account for external callers.

During an exact Phase 13 binary rollback, stop the provider-backed worker
and drain surviving provider operations. Remove the old API's Gemini key
and block `POST /conversations/{id}/messages`, `POST /rag/query`, and
`POST /admin/documents` at the ingress. The old process cannot enforce the
Phase 14 request or shared provider budgets. Keep the
additive schema and all operational and business records. Before restoring
provider traffic, restart Phase 14, verify policy availability and re-establish
admission state against the provider's current windows; do not run mixed-version
provider-backed traffic.

## Phase 15 Part 1: RAG evaluation

From the repository root, use the disposable runner. `-Offline` is the
Supabase CLI cache option; `RagEval` selects controlled providers and denies
Gemini transport even when a credential exists. The runner provisions and
tears down a marked loopback stack. Reports are written outside the project
in these examples.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEval -Offline -PortOffset 3480 -EvaluationArtifact "$env:TEMP\rag-phase15-offline.json"
```

The operator smoke command intentionally exits nonzero. In the artifact,
`smoke_control.status` should be `fail`, with
`failed_assertion: deliberate_recall_mismatch`. Inspect `security_gate`
separately; a quality-control failure does not imply a security violation.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEval -Offline -PortOffset 3481 -EvaluationArtifact "$env:TEMP\rag-phase15-smoke.json" -EvaluationSmokeFail
```

Scorer controls can run without Supabase:

```powershell
Set-Location services/api
.\.venv\Scripts\python.exe -B -m pytest --noconftest -q -p no:cacheprovider tests/test_eval_contracts.py
```

For live evaluation, set `PHASE15_LIVE=1`, `PHASE15_QUOTA_CONFIRMED=1`, and
inject a dedicated evaluation key as `PHASE15_EVAL_GEMINI_KEY` from the local
secret store. Supply the verified `rpm,tpm,rpd,max_active` tuple for both
`PHASE15_EVAL_EMBEDDING_LIMITS` and `PHASE15_EVAL_GENERATION_LIMITS`. The runner
installs those rows only in scratch PostgreSQL, leaves the worker disabled,
uses one transport attempt per logical operation, and stops on the shared
admission/cooldown denial or provider outage. It does not probe quota.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEvalLive -Offline -PortOffset 3500 -EvaluationArtifact "$env:TEMP\rag-phase15-live.json"
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEvalEmbeddings -Offline -PortOffset 3510 -EvaluationArtifact "$env:TEMP\rag-phase15-embeddings.json"
```

Review `semantic_review_queue` only for unresolved material propositions.
It includes bounded synthetic proposition/quote text, anchor/fact references,
the automated judgment, and absent reviewer provenance until a human
reviews it. For a small initial review, record supported, contradicted,
insufficient evidence, or inconclusive, with a short reason and reviewer
identity; independently review any disputed critical judgment. Do not
rewrite a previous result or count it as supported retroactively. The artifact
also gives conclusive coverage and observed quality separately. Answer/exact
phrase rules are narrow and implementation-authored; unmatched paraphrases
remain inconclusive rather than being wrong by default.

## Phase 15 Part 2: agent, workflow and safety evaluation

Run from the repository root. `AgentEval` uses controlled providers and denies
external Gemini transport even if a credential is configured. Use an explicit
local report path. The evaluator requires marked disposable PostgreSQL and
loopback Supabase Auth. It retains immutable synthetic financial rows for
inspection until the entire owned stack is discarded. The runner verifies
that no named Docker containers or volumes remain and records teardown in
the artifact.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode AgentEval -Offline -PortOffset 3520 -EvaluationArtifact "$env:TEMP\phase15-part2-offline.json"
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode RagEval -Offline -PortOffset 3480 -EvaluationArtifact "$env:TEMP\phase15-part2-rag-compat.json"
```

Run the scorer controls from `services/api` without starting Supabase:

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_agent_eval_contracts.py tests/test_eval_contracts.py
```

An optional live run additionally requires the explicit opt-in, dedicated
key and verified generation/embedding quota tuples documented for Part 1.
Its frozen selection is C05, C13, C15, A07, M02, W01; no financial case is
included. Part 2 reserves 29 logical calls and HTTP attempts, 188,972
estimated input units and 460 seconds under the existing outer caps. API and
the one bounded worker attempt share PostgreSQL permits. There is no quota
probe, automatic rerun, or cooldown reset.

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode AgentEvalLive -Offline -PortOffset 3521 -EvaluationArtifact "$env:TEMP\phase15-part2-live.json"
```

Inspect `complete`, `stack_cleanup`, `security_gate`, `security_invariants`,
`cases[].assertions`, `slices.evidence_mode`, and `semantic_review_queue`.
A case may have a verified security gate and a failed quality expectation.
Missing mandatory boundary data is unverified. The JSON report preserves
partial rows and provider accounting on interruption; a report-only quality
target does not change the runner exit status.

## Phase 15 Part 3: unified evaluation runner

Run both offline suites sequentially on one disposable stack:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Eval -Offline -EvaluationArtifactDir "$env:TEMP\phase15-eval"
```

The artifact directory must be new. The runner refuses to overwrite a
`run.json`. On success it contains `stack.json`, `rag.json`, `agent.json`,
`execution.json`, `cleanup.json`, `run.json`, `summary.md` and redacted logs.

Operate the runner directly from `services/api`:

```powershell
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals validate
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals list-cases --suite all
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals run --suite all --mode scorer --artifact-dir "$env:TEMP\scorer"
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals report --source "$env:TEMP\phase15-eval" --out "$env:TEMP\phase15-report"
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals compare --candidate "$env:TEMP\phase15-report\run.json"
.\.venv\Scripts\python.exe -B -m tests.evals.run_evals baseline --run "$env:TEMP\phase15-report\run.json" --id offline-app-v1
```

`compare` is strict by default and exits `9` on a new blocking regression;
add `--report-only` for a diagnosis without a failing exit. The reviewed
baseline is `tests/evals/baselines/offline-app-v1.json`; promotion is explicit
and never overwrites an existing baseline. Its `generated_from.artifact_digest`
is the SHA-256 of the sorted composite child identity
(`agent:<agent.json digest>\nrag:<rag.json digest>`), not a digest of `run.json`
bytes.

Exit codes: `0` ok, `1` internal, `2` arguments, `3` dataset, `4` execution or
cleanup, `5` security violation, `6` integrity/incompatible/missing
observation/scorer regression, `7` live prerequisites, `8` intentional control
failure, `9` new blocking regression in strict comparison.

The metric contract is `1.1.0`. Agent A/B/C/D are `required_arguments`,
`conditional_arguments`, `exact_arguments` and `operation_contract`; the
coverage block records applicable, judged, unverified and coverage for each.
The security section reconciles stable per-case assertion identities and keeps
the historical 158 agent gate count as reported evidence while recomputing the
current count. Performance is measured only from existing observations;
TTF-SSE and provider admission wait are `not_observable`.

Live evaluation remains explicit and unchanged: `RagEvalLive`,
`RagEvalEmbeddings` and `AgentEvalLive` keep their frozen selections and
prerequisites. A live run without `PHASE15_LIVE=1`,
`PHASE15_QUOTA_CONFIRMED=1` and `PHASE15_EVAL_GEMINI_KEY` is refused with exit
`7`; no cooldown is reset and the offline baseline does not imply live quality.
