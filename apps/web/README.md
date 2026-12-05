# ShopPilot AI web app

Next.js App Router frontend. All data access goes through the FastAPI
service; Supabase provides Auth only (no database grants are relied on
from the browser).

## Environment

| Variable | Used by | Purpose |
| --- | --- | --- |
| `NEXT_PUBLIC_SUPABASE_URL` | browser, RSC, proxy | Supabase URL the browser can reach. Also defines the auth cookie name. |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | browser, RSC, proxy | Supabase anon key. |
| `SUPABASE_SERVER_URL` | RSC, proxy | Optional server-reachable Supabase URL. Defaults to `NEXT_PUBLIC_SUPABASE_URL`. |
| `NEXT_PUBLIC_API_URL` | browser | FastAPI base URL (`http://localhost:8000` locally). |
| `API_URL` | RSC | FastAPI base URL reachable from the Next server. |

`lib/supabase/env.ts` reads the Supabase settings and `lib/api.ts` uses
the server and browser FastAPI URLs. All three Supabase
clients (browser, RSC, proxy) pin one cookie name derived from the
**public** URL: `sb-<first hostname label>-auth-token`. A separate
server URL therefore cannot split the session.

### Host-based development (`npm run dev` on the host)

```dotenv
NEXT_PUBLIC_SUPABASE_URL=http://127.0.0.1:54321
NEXT_PUBLIC_SUPABASE_ANON_KEY=<local anon key>
NEXT_PUBLIC_API_URL=http://localhost:8000
```

Leave `SUPABASE_SERVER_URL` unset: it defaults to the public URL. Setting
it to a container-only host such as `host.docker.internal` while running
on the host breaks session verification.

### Docker Compose

The browser still uses `NEXT_PUBLIC_SUPABASE_URL` (the host's
`127.0.0.1`), while the container reaches Supabase through the Docker
host. `docker-compose.yml` sets `SUPABASE_SERVER_URL` and adds the
`host.docker.internal:host-gateway` mapping; keep the public URL
unchanged or the browser cookie name changes.

### Upgrading an existing checkout

The pinned cookie name equals what `@supabase/supabase-js` already
derived from `NEXT_PUBLIC_SUPABASE_URL`, so existing browser sessions
stay valid. Changing the *hostname* of `NEXT_PUBLIC_SUPABASE_URL`
changes the cookie name and signs every user out once.

## Commands

```bash
npm run dev        # http://localhost:3000
npm run lint
npm run build
npm test           # unit tests (vitest)
npm run test:e2e   # browser acceptance (Playwright, installed Chrome)
```

`npm run test:e2e` expects the Next app (`:3000`), FastAPI (`:8000`) and
the Supabase stack (`:54321`) to be running. It creates isolated
`e2e+*@example.test` users through the local admin API and deletes them
afterwards (chat data cascades). Override with `E2E_BASE_URL`,
`E2E_PUBLIC_SUPABASE_URL`, `E2E_SERVICE_ROLE_KEY`, `E2E_JWT_SECRET`,
`E2E_CHANNEL` when the defaults do not apply.

### Customer orders and tickets

Products remain public. Customer navigation adds `/orders`, `/tickets`, and
`/chat`; all three private route families verify the existing session and
customer role on the server. Order totals are decimal strings with no assumed
currency. Order chat displays a verified order card and restores owned
conversation history via `c=`. The AI does not see the order card.

Ticket creation from the form or chat uses a per-attempt UUID. After an
uncertain result, retry with the original key or explicitly abandon the
attempt. If the page was refreshed or closed, check My Tickets before
starting again; drafts are not stored in the browser.

Run commerce Playwright coverage with the disposable runner from the
repository root. It starts the API and web processes, uses local fixture
accounts, and cleans up the disposable stack:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -DockerWeb
```

The browser checks cover plain-text chat and citation rendering, account
switches, the ticket handoff workflow, and retrying a sanitized temporary
admission rejection with the original message key. Use the disposable
runner for the Phase 14 guardrail checks.

The host run builds the web app with the disposable endpoints. Run it
separately from other Next builds or dev servers in the same checkout.

### Conversation memory

After reloading an owned conversation, a follow-up can use its recent
customer topics. Fresh public knowledge is still required for an answer.
Starting a new conversation does not carry over the previous context.
No additional browser configuration is needed. The disposable host
Playwright run includes a reload and follow-up with deterministic evidence.

Phase 11 chat can look up catalog items, your orders, and your tickets. Ask
for a displayed order by position (for example, “show me the second one”)
in the same conversation after reloading. The order card itself stays outside
the model; include an order ID in the chat if you want to refer to it directly.
Old replies are snapshots and a new lookup rechecks current access.

Opening or editing a ticket draft creates no ticket. The existing form
creates it only on submission and retries an uncertain submission with the
same request key and content. Chat can discuss general return policy, but
cannot establish eligibility for an individual order or determine, approve,
or issue a refund. Historical order totals and merchandise subtotals are
informational.

### Phase 12 ticket interaction

Ticket detail can show an actual queued, processing or paused state and
persisted AI responses. Status refresh is bounded; use **Refresh ticket** to
continue after polling stops. Customer replies are offered only for the
current clarification, with an owned order picker when requested. Retry an
uncertain reply from the same form to preserve its request ID. A synthetic
internal refund approval does not mean money was paid.

### Phase 13 administrator support

`/dashboard` is the Phase 16 Part 1 administrator overview. Its workspace nav
links to the existing Tickets and Escalations pages. Counts are loaded on the
server for the currently verified administrator. **Refresh** requests a fresh
database snapshot; the UTC snapshot time and refresh status are shown on the
page. An unavailable or denied snapshot has no counts. Account changes clear
the old workspace before it is loaded for the new account.

For focused host browser verification with disposable fixtures:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -OverviewBrowser -Offline -PortOffset 3791
```

From `apps/web`, run the standalone checks serially with any Next build:

```powershell
npm.cmd test
.\node_modules\.bin\next.cmd typegen
.\node_modules\.bin\tsc.cmd --noEmit
npm.cmd run lint
npm.cmd run build
```

### Knowledge base and AI operations (Phase 16 Part 2)

`/dashboard/knowledge-base` lists documents from the server with exact
status/visibility filters, stable pagination links and a UTC snapshot time.
Uploads reuse the multipart endpoint: one PDF up to 20 MiB, internal visibility
by default, public only after an explicit confirmation. The title comes from the
filename. The result distinguishes ready, failed, refused and unknown; nothing
is retried automatically, and an unknown result offers one list reconciliation.
Visibility and deletion re-read the exact document and report the observed
state; deletion `204` means the database record is gone and stored-file cleanup
is best effort. There is no detail page, title search or chunk count.

`/dashboard/ai-operations` shows one queue/budget snapshot with diagnostics and
the generation then embedding budgets, plus a separately timestamped,
process-local metrics section. Worker health is always `unknown`; a missing
budget policy is distinct from a malformed one.

The focused host runner above also covers document refresh, delayed exact-ID
reconciliation, authorization loss, and successful multipart ingestion.

### Existing ticket and escalation workflows

Use `/dashboard/escalations` for pending/terminal reviews and
`/dashboard/tickets` for assignment, takeover, replies, notes, and nonfinancial
return to AI. These routes require a current administrator account on the
server. A human clarification appears on the customer's ticket even when the
message is outside the current page. Its reply does not schedule AI work.
Ticket status, assignment, job observation and escalation review are displayed
separately. Use **Refresh ticket** or **Refresh review** to recheck. A pending
review may have become stale or invalid, and the server revalidates each action.

An approval reserves only the reviewed synthetic amount internally. It does
not settle a payment. If the operation may have committed, use **Retry same
request** on the current view. A full reload, navigation, or account change
discards the in-memory request; inspect current review, ticket and message
state before attempting a new operation. See
[`services/api/README.md`](../../services/api/README.md#phase-16-operator-acceptance--pending)
for the disposable browser runner and the three release acceptance workflows.

### Historical analytics (Phase 17)

Open **Analytics** in the administrator navigation (`/dashboard/analytics`).
Nothing is queried on page entry or when the date selection changes. The
selection defaults to the last 30 completed UTC days. You can also choose the
last 1 or 7 completed UTC days. The current UTC day is excluded.
Charts have exact-value tables; gaps in duration series mean no qualifying
sample.

Press **Generate report** to request the selected interval. While it runs, the
page shows an animated skeleton, a spinner and a live-region message; the query
buttons are disabled. The date choice stays in the URL.
**Refresh** re-reads the same interval after the database-wide 30-second
cooldown. A `429` shows the remaining `Retry-After` time. A same-range refresh
keeps the previous snapshot labelled with its original `as_of`; changing the
range removes it. Stale responses, signed-out sessions and account changes do
not restore old data. The same-origin handler keeps the bearer on the server.
There is no polling or automatic retry. The existing native browser back-forward
restoration limitation still applies.

The page labels recorded and retained history and distinguishes zero,
insufficient data, limited coverage, unavailable sources and errors. Current
ratings belong to the assistant-message creation cohort, and tool metrics are
recorded executions only. Live backlog and budgets remain in Overview and AI
Operations. See the [API runbook](../../services/api/README.md#historical-administrator-analytics-phase-17)
for metric definitions and the three disposable operator workflows.

Release acceptance for this page is blocked on the mixed-workload performance
gate. The three operator workflows are pending developer confirmation. See the
[Part 3 record](../../docs/roadmap.md#part-3--final-regression-and-release-acceptance).
