# ShopPilot AI Web App (`apps/web`)

Next.js App Router frontend for ShopPilot AI. Uses React Server Components by default for authenticated route protection and communicates exclusively with the FastAPI backend; Supabase is used only for browser/SSR authentication (no direct browser database writes).

For system architecture, see [docs/architecture.md](../../docs/architecture.md). For backend setup and API details, see [services/api/README.md](../../services/api/README.md).

## Installation & Environment

Install dependencies from `apps/web/`:

```bash
npm ci
```

Create `apps/web/.env.local` (or `.env`) with the following variables. Never expose `DATABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, or `GEMINI_API_KEY` to the frontend.

| Variable | Used by | Purpose |
| --- | --- | --- |
| `NEXT_PUBLIC_SUPABASE_URL` | Browser, RSC, `proxy.ts` | Public Supabase URL reachable by the browser. Defines the pinned auth cookie name (`sb-<first hostname label>-auth-token`). |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | Browser, RSC, `proxy.ts` | Supabase anonymous/publishable key. |
| `SUPABASE_SERVER_URL` | RSC, `proxy.ts` | Optional server-reachable Supabase URL (defaults to `NEXT_PUBLIC_SUPABASE_URL`). Leave unset for host `npm run dev`; set to `http://host.docker.internal:54321` inside Docker Compose. |
| `NEXT_PUBLIC_API_URL` | Browser | FastAPI base URL reachable by the browser (`http://localhost:8000` locally). |
| `API_URL` | RSC | FastAPI base URL reachable from the Next.js server (`http://api:8000` in Docker Compose). |
| `NEXT_PUBLIC_MAX_DOCUMENT_SIZE` | Browser | Optional max PDF upload size in bytes (`20971520` = `20 MiB` dev default; set `5242880` = `5 MiB` when paired with Render Free). |

## Local Startup

Ensure local Supabase (`:54321`) and FastAPI (`:8000`) are running, then start the Next.js dev server from `apps/web/`:

```bash
npm run dev      # http://localhost:3000
npm run build    # Production build
npm run start    # Production server
```

## Pages & Workflows

### Public & Customer Pages

- **Public:** `/` (landing), `/login`, `/signup`, `/products`, `/products/[id]`
- **Customer (server-verified):** `/cart`, `/orders`, `/orders/[id]`, `/tickets`, `/tickets/new`, `/tickets/[id]`, `/chat`, `/account`
- **Account Scope:** Supports sign-up, Supabase email confirmation (when enabled), sign-in, and sign-out. Self-service password recovery, social login, profile editing, and account deletion are excluded in the current release.

### Administrator Pages

- `/dashboard` (operational overview with UTC snapshot timestamp)
- `/dashboard/orders`, `/dashboard/orders/[id]` (fulfilment transitions and return inspection disposition: `restocked` or `damaged_discarded`)
- `/dashboard/tickets`, `/dashboard/tickets/[id]` (assignment, takeover, public replies, private notes, nonfinancial return-to-AI)
- `/dashboard/escalations`, `/dashboard/escalations/[id]` (pending/terminal escalation review and refund reconciliation)
- `/dashboard/knowledge-base` (PDF upload up to `NEXT_PUBLIC_MAX_DOCUMENT_SIZE` — `20 MiB` dev default / `5 MiB` Render Free, `internal`/`public` visibility toggle, deletion)
- `/dashboard/knowledge-assistant` (admin RAG assistant across public + internal docs)
- `/dashboard/ai-operations` (queue diagnostics, generation/embedding budgets, process-local metrics)

### Chat, Confirmations & Commerce Workflows

- **Chat & SSE (`app/chat/`, `lib/sse.ts`):** Streams incremental UTF-8 SSE frames from `POST /conversations/{id}/messages`, restores owned conversations via `?c=<id>`, and links order-scoped chat via `?order=<id>`.
- **Durable Confirmation Cards (`app/chat/confirmation-card.tsx`):** Renders inline confirmation cards (10-minute TTL) for AI-prepared orders, cancellations, returns, and ticket creation.
- **Shopping Cart & Simulated Payment:** `/products/[id]` and `/cart` support **Add to Cart** and **Buy Now**, creating `pending` orders via `POST /orders`. Simulated payment is customer-initiated from `/cart` or `/orders/[id]` (`POST /orders/{id}/payments`).
- **Idempotency:** Ticket creation, chat sends, and admin escalation actions use per-attempt `client_request_id` / `client_message_id` UUIDs so uncertain requests can be retried safely without duplicates.

## Backend Integration

- `apps/web/lib/api.ts` centralizes REST calls to FastAPI (`API_URL` on server, `NEXT_PUBLIC_API_URL` in browser).
- `apps/web/lib/supabase/env.ts` pins a single auth cookie name from `NEXT_PUBLIC_SUPABASE_URL` across browser, RSC, and `proxy.ts`.
- `apps/web/proxy.ts` refreshes Supabase Auth cookies with `AUTH_CHECK_TIMEOUT_MS = 5000`, failing closed with `503` without clearing session cookies if the auth gateway stalls.
- `AccountBoundary` clears stale client views on sign-out or account switch.

## Testing & Verification Commands

Run unit, type, lint, and build checks from `apps/web/`:

```bash
npm test                     # Vitest unit tests
npx next typegen             # Generate Next.js route types
npx tsc --noEmit             # TypeScript check
npm run lint                 # ESLint
npm run build                # Production build
```

Run Playwright browser acceptance against a running local stack (`:3000`, `:8000`, `:54321`):

```bash
npm run test:e2e
```

Or run the full isolated Playwright suite using the disposable test runner from the repository root:

```powershell
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -Offline -PortOffset 4121
.\services\api\tests\Invoke-Phase610Tests.ps1 -Mode Browser -DockerWeb -Offline -PortOffset 4141
```

## Docker Support

From the repository root (uses `docker-compose.yml` and `apps/web/Dockerfile`):

```bash
docker compose up --build web
```

The Compose configuration maps `host.docker.internal:host-gateway`, sets `API_URL=http://api:8000`, and sets `SUPABASE_SERVER_URL=http://host.docker.internal:54321` while keeping `NEXT_PUBLIC_SUPABASE_URL` at the host URL so browser session cookies remain valid.

## Vercel Hobby Deployment (Phase 18C)

1. Set Root Directory to `apps/web` in Vercel.
2. Configure environment variables:
   - `NEXT_PUBLIC_SUPABASE_URL`: `https://cdbthvuglpezdnhhmgkp.supabase.co`
   - `NEXT_PUBLIC_SUPABASE_ANON_KEY`: Supabase anon/publishable key
   - `NEXT_PUBLIC_API_URL`: `https://<your-render-service>.onrender.com`
   - `NEXT_PUBLIC_MAX_DOCUMENT_SIZE`: `5242880` (`5 MiB`, matching `render.yaml`)
   - Leave `API_URL` and `SUPABASE_SERVER_URL` **unset** on Vercel so both browser and SSR requests use `NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_SUPABASE_URL`.
3. In Supabase Auth URL Configuration, set Site URL to `https://<your-vercel-domain>` and add `https://<your-vercel-domain>/**` to Redirect URLs.
4. Set `CORS_ALLOWED_ORIGINS=https://<your-vercel-domain>` on Render.
