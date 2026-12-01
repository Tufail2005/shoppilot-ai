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
uses the disposable commands in `docs/remediation.md`.
For an approved remote release, use the deployment DSN:
`npx.cmd supabase@3.4.0 migration up --remote="$env:DEPLOYMENT_DATABASE_URL"`.

On Windows, run Uvicorn with a selector event loop (the default Proactor
loop does not support async psycopg):

```powershell
Set-Location services\api
uv sync --frozen
uv run --frozen python -c "import asyncio, uvicorn; asyncio.run(uvicorn.Server(uvicorn.Config('app.main:app', port=8000)).serve(), loop_factory=asyncio.SelectorEventLoop)"
```

Drain the old API before starting the next writer. On rollback, keep all
additive schema and data and redeploy the Phase 8 binary. Message inserts
from that binary continue to receive a database-generated memory position.
The inherited PostgreSQL `TEMP` privilege is unchanged.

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
sends synthetic data to Gemini. See `docs/remediation.md` for results and
manual acceptance.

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
