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

`lib/supabase/env.ts` is the only place that reads them. All three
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
