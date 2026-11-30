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

For disposable verification, `Invoke-Phase610Tests.ps1 -Mode DockerApi`
includes the exact Phase 9 rollback exercise; `-Mode AgentLive` is opt-in and
sends synthetic data to Gemini. See `docs/remediation.md` for results and
manual acceptance.
