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

Use `/dashboard/escalations` for pending/terminal reviews and
`/dashboard/tickets` for assignment, takeover, replies, notes, and nonfinancial
return to AI. These routes require a current administrator account on the
server. A human clarification appears on the customer's ticket even when the
message is outside the current page. Its reply does not schedule AI work.

An approval reserves only the reviewed synthetic amount internally. It does
not settle a payment. If the operation may have committed, use **Retry same
request** on the current view. A full reload, navigation, or account change
discards the in-memory request; inspect current review, ticket and message
state before attempting a new operation. See
[`services/api/README.md`](../../services/api/README.md) for the disposable
browser runner and manual acceptance.
