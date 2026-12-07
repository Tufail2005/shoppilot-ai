# ShopPilot AI web app

Next.js App Router frontend. All data access goes through the FastAPI
service; Supabase provides Auth only (no database grants are relied on
from the browser).

## Phase 18A status

The public landing, login, and signup layouts have been restored from
`d3a3f5d07d87177815fdd149b6bc7574f06fb4a1`. The customer and administrator
workspaces retain the Phase 18A redesign. Manual acceptance and the Git
checkpoint are pending; Phase 18B has not started.

Launch a disposable stack from the repository root. It applies all 31 migrations
to an isolated database (never the development or cloud database), uses offline
providers with no Gemini key, prompts for a temporary password, prints the
fixture account emails and URLs, and tears the stack down when you press Enter:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Phase13Manual -Offline -PortOffset 4311
```

Provider budget: keep `-Offline`. A run without it uses a real `GEMINI_API_KEY`
and bills each chat or knowledge question; if that is intentional, use a
low-quota key, ask only a few questions, and revoke the key afterwards.

Manual acceptance workflows (record only after developer confirmation):

1. **Public pages.** Compare `/`, `/login`, and `/signup` with the original
   captures at 1440 and 390 px. On `/`, check the plant background, tilted
   dashboard preview, workflow cards, architecture and footer, including the
   hover transitions and the status pulse while the API is online. The dashboard
   is illustrative; its controls are inactive. From `/products` at desktop
   width, click `Product`, `How it works`, and `Architecture` in the top
   navigation and confirm each scrolls to `/#product`, `/#workflow`, and
   `/#architecture` on `/`. Check the landing calls to action, the links
   between login and signup, the password visibility toggle, and the signup
   password minimum. Try signup with an unused test email on the disposable
   stack and confirm the expected email-confirmation notice if enabled.
2. **Customer workspace.** In a private browser profile open `/account` and
   sign in as the printed customer. Confirm the requested page opens. Check `/account`
   (read-only identity), `/products` (empty state: this disposable stack is
   unseeded), `/tickets`, the printed ticket details and `/tickets/new`. Check
   `/orders`: the filter form, an invalid-ID message, and the empty state. At
   390 px open and close the navigation drawer (Escape, backdrop and link click).
3. **Administrator workspace.** In a second profile open `/dashboard/orders`
   and sign in as the printed administrator. Confirm the requested page opens.
   Check `/dashboard` counts and refresh,
   `/dashboard/orders` filters and empty state (the stack has no orders;
   customer labels and order summaries are covered by the automated fixtures),
   `/dashboard/tickets` filters and the printed ticket detail,
   `/dashboard/escalations` including the printed escalation, and
   `/dashboard/ai-operations`. Upload the printed PDF at
   `/dashboard/knowledge-base`, wait for Ready, make it public. Ask one question
   in `/dashboard/knowledge-assistant`. Switch to the customer profile, send one
   question in `/chat` and confirm a deterministic offline answer is rendered.
   Return to the administrator workspace and delete the document. Collapse and
   expand the sidebar.

Run `npm run test:e2e -- public-pages.spec.ts` from `apps/web` against the
running stack to check the public pages and cross-page section links.
The broader Phase 18A browser runner checks all 22 pages at 360, 390, 768,
1024, 1440 and 1920 px. Set `E2E_PHASE18A_CAPTURE_DIR` to an absolute directory
outside the checkout to retain full-page screenshots at 390 and 1440 px.
The separately fixture-backed suites cover chat interruption and retry,
linked ticket clarification, administrator decisions and private notes,
uploads, and account switching.

The workspaces use the inspected ShopPilot walkthrough's navy rail, violet
actions, compact tables and split detail layouts. Desktop navigation can
collapse; the mobile drawer closes on navigation, Escape or backdrop click and
returns focus to its trigger. The authenticated account boundary and
server-side route checks still apply.

The disabled password-recovery placeholder and unused image-error scratch
route were removed. Password recovery/change, social login, profile editing,
avatars, notification preferences, and account deletion remain outside this redesign.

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
