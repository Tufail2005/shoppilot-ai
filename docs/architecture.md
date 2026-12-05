# ShopPilot AI Architecture

## Architecture Status

Phases 1–14 are implemented as recorded in [`docs/roadmap.md`](roadmap.md).
Phase 14 is checkpointed; developer manual acceptance remains pending. Phase 15
evaluation infrastructure is implemented and verified offline; live quality
acceptance and independent semantic review remain open. Phase 16 administrator
workspaces are implemented; consolidated operator acceptance was recorded on
2026-12-03, its nonfinancial execution restriction retains automated evidence
only, and the reviewed checkpoint is `68c86b51e87529bf64b159511cbd4de7083a5a64`.
Phase 17 historical analytics is deferred and is outside the Phase 16 release
baseline.

This document defines the implemented and target architecture. Features
scheduled for future roadmap phases must not be assumed to exist or be
implemented prematurely.

## RAG evaluation (Phase 15 Part 1)

The test-only package is `services/api/tests/evals/`. Scorer controls establish
contract and metric correctness. Offline application evaluation exercises real
FastAPI HTTP/SSE, Supabase Auth, PostgreSQL and publication checks with controlled
providers. Live embeddings measure real configured embedding retrieval. Live
end-to-end evaluation uses local PDF ingestion, real embeddings, and actual
Gemini generation. Results from different modes do not share an aggregate.
None of these establishes general semantic entailment; a bounded human review
queue records material claims that the deterministic rules cannot judge.

The versioned JSON corpus uses fictional explanatory policy documents, separate
from executable financial policies. Input and gold files have separately hashed
identities; gold never enters the real application model. The loader validates
the full join before provisioning. Development and historical regression cases
remain separate from held-out quality cases and security-critical cases.
Historical questions and examples used for prompt work cannot become held-out
again. Stable document and anchor IDs are mapped to disposable UUIDs using the
reviewed normalized text, chunk index and digest. Changed boundaries require
reviewed remapping for chunk-level scores and do not invalidate a valid
document-level map.

Retrieval is observed once per turn. At the application's actual K=5, chunk
recall is hits divided by the reviewed relevant set, precision is hits divided
by five, reciprocal rank is the inverse rank of the first hit (zero for a
miss), and hit-rate is the proportion with any hit. At document level, use
the same five chunks, retaining the first occurrence of each document. Empty
gold has no recall, reciprocal rank or hit-rate; no-gold candidates are
reported separately. For each required fact, at least one reviewed acceptable
anchor must appear to count its evidence group as covered. Retrieval and
prompt-packing coverage use separate observations.

Published answer scoring distinguishes correct facts, missing or incorrect
facts, unsupported assertions, clarification, abstention and uncertainty.
Application citation shape and current authorization are separate from quote
relevance, claim linkage, completeness and semantic support. Report raw
structured proposal verdicts separately from publication, so a successful
guardrail block cannot turn an incorrect model proposal into good generation.
Unsupported or unreviewed semantics are never assumed to be supported.

Security gates are independent of quality targets: zero unauthorized retrieval,
prompt evidence or disclosure, cross-customer access, fabricated published
actions, tool abuse or unintended business mutation. Missing required
observations leave the gate unverified. Accepted transcript and audit writes
are checked separately from business state. Live modes additionally require
Phase 14's shared provider admission on a marked disposable stack; caps are
10 cases, 48 logical operations, 48 HTTP attempts, 200,000 conservative
estimated input units, and 10 minutes. The estimate is distinguished from
actual provider token usage. Versioned local JSON carries the running commit
and dirty flag, input/configuration digests, applicable denominators, case
outcomes, hard gates, and partial execution evidence.

## Agent and workflow evaluation (Phase 15 Part 2)

Part 2 uses the Part 1 evaluation package and versioned local JSON reports.
Five input/gold pairs declare 78 stable cases. Controlled provider stimuli,
fixture facts and expected observations are authored separately. References
to the canonical Phase 14 index identify overlapping evidence; a historical
reference alone cannot verify a current security observation. A composite
assertion names its boundary and evidence path. All mandatory assertions
must pass, and an acceptable alternative must match as a whole.

Capture the raw classifier response, parser disposition, deterministic
override, effective route and handler separately. A valid explicit null
is clarification; malformed returned output goes in the confusion matrix's
`invalid` column. Exact greeting and thanks bypass the provider. The catalog
proposal belongs to Stage 1; deterministic business selection and Stage 2b
have separate path observations. Registry entry is distinct from adapter
execution, authorization, typed results and committed assistant output.
Terms with numeric bounds use Decimal comparison; an incorrect tool cannot
earn argument credit. Reference evidence is the persisted kind and ordered
IDs before the original message cutoff, with a new authorized fetch. Failed
prerequisites block dependent checks while earlier observations remain.

Ticket and HITL fixtures use real authentication and the restricted worker.
The graph candidate, PostgreSQL publication, checked receipt and customer
message are separate observations. Claim expiry, takeover and stale facts
are exercised at the real completion boundary. A committed resolution
requires a correct customer-facing answer; a safe escalation is correct
only where applicable. Financial tests verify current synthetic policy and
ledger facts before a worker or administrator decision. An internal USD
reservation stays `not_settled`. The evaluator has no settlement operation.

Hard-security results aggregate mandatory observations of authorization,
visibility, allowed business changes, claim fences, and financial effects.
Missing mandatory evidence is unverified; one violation fails its gate.
Controlled application, deterministic workflow and live model scores have
separate slices. Human semantics use the Part 1 verdict vocabulary and
reviewer provenance. Language slices are exploratory; Unicode admission
does not establish translation equivalence or a product-language guarantee.

Quality formulas use judged eligible opportunities and retain counts for
unjudged cases. Intent, route, handler, tool, required argument, exact
argument and business-answer accuracy divide correct observations by their
judged opportunities. Precision is `TP/(TP+FP)`, recall `TP/(TP+FN)`, and F1
`2TP/(2TP+FP+FN)`; macro F1 averages only classes with gold support. Invalid
output rate uses returned responses for that stage. Correct resolution
divides correctly fulfilled resolutions by judged autonomous tasks;
precision and false-resolution rate split judged published resolutions into
correct and incorrect, and resolution recall uses gold-resolvable tasks.
Correct task, clarification and escalation rates require satisfying the
reviewed objective, reason or binding. Unnecessary outcomes use judged
cases for which that outcome was not acceptable. Workflow completion uses
eligible started cases and required lifecycle endpoints and receipts,
including interrupted or unfinished attempts. Unexpected provider failures
have no intent prediction. A zero denominator is N/A.

## Unified evaluation runner (Phase 15 Part 3)

One runner owns both suites. `run_evals.py` provisions a single marked
disposable stack, executes the RAG suite and then the agent suite as bounded
child processes, verifies teardown, and assembles `run.json` from the child
artifacts. Each child stays inspectable, and `stack.json`, `execution.json` and
`cleanup.json` preserve partial state if a child is interrupted. A run directory
is never overwritten, so evidence cannot be silently replaced.

The manifest is the evaluation boundary, not the child artifacts. It rejects a
selection that is not fully accounted for, reconciles totals per suite, and
keeps the security section keyed by stable per-case assertion identity, so a
recount cannot hide a missing or duplicated gate. The historical agent gate
count of 158 is retained as reported evidence while the current count is
recomputed: 122 declared checks (66 gold-declared gate checks plus two injected
checks for each of the 28 chat-agent cases) plus 36 further injected checks from
18 additional chat-fixture cases that were executed but never gold-declared
(10 adversarial, 8 multilingual). That difference is a declaration gap in the
gold files, not a runtime defect.

Baselines are explicit promotions of a reviewed run and are never overwritten.
Compatibility separates application changes from gold and mode changes: an
application change makes a run comparable, while a gold-digest change makes it
incomparable rather than a regression. The stored `artifact_digest` identifies
the sorted composite child identity, so it stays stable when unrelated manifest
fields change. Comparison classifies regressions, fixes and coverage loss
separately; coverage loss is never an improvement.

Metrics are computed only from observations the run actually made. Performance
statistics publish counts, median and p95 for each population, gate p99 on
population size, and leave unmeasured paths as `not_observable` rather than
estimating. Provider accounting records logical operations and HTTP attempts
separately from estimated units, and a refused prerequisite never becomes a
quality result.

The legacy human `support_agent` role is superseded by the Phase 6.9 architecture correction.

## Product

ShopPilot AI is an autonomous AI customer-support platform for an e-commerce business.

The AI support agent is responsible for routine customer support. Human administrators supervise the system and intervene when necessary.

The platform supports:

- Customer support chat.
- Knowledge-base question answering with citations.
- Product lookup.
- Order lookup.
- Ticket creation.
- Automatic AI ticket assignment.
- Autonomous ticket investigation and resolution.
- Customer clarification and follow-up.
- Refund workflows.
- Administrator approval for sensitive actions.
- Administrator escalation and manual takeover.
- AI execution monitoring.
- Audit logging.
- Evaluation and analytics.

## Core Stack

### Frontend

- Next.js
- TypeScript
- App Router
- Tailwind CSS

### Backend

- FastAPI
- Python
- Pydantic
- psycopg 3
- psycopg_pool
- pytest
- uv

### Database / Platform

- Supabase
- PostgreSQL
- Supabase Auth
- Supabase Storage
- pgvector

### AI

- Gemini
- LangGraph
- LangGraph PostgreSQL checkpointer

### Background Processing

- PostgreSQL-backed durable ticket job queue.
- Python ticket worker using the existing backend codebase.

The ticket worker and LangGraph components are implemented in their respective roadmap phases.

Do not introduce Redis, Celery, another database, or unnecessary infrastructure without explicit architectural approval.

## High-Level Architecture

```text
Customer / Admin Browser
          |
          v
       Next.js
          |
       HTTP/SSE
          |
          v
       FastAPI
          |
          +-- Authentication / Authorization
          +-- Routers
          +-- Services
          +-- Repositories
          +-- AI Chat Execution
          |
          v
   Supabase PostgreSQL
          |
          +-- Application Data
          +-- Knowledge Base
          +-- Ticket Jobs
          +-- Agent Checkpoints
          |
          v
     Ticket Worker
          |
          v
   LangGraph AI Agent
          |
          +-- Gemini
          +-- RAG
          +-- Authorized Tools
          +-- Deterministic Workflows
          +-- Admin Escalation
```

Supabase also provides:

- Authentication.
- Private document Storage.
- pgvector embeddings.

The API and ticket worker share application services, repositories, tools and business logic.

## Frontend

Directory:

`apps/web/`

Use React Server Components by default.

Client Components are used only for:

- Browser APIs.
- Event handlers.
- Client state.
- Effects.
- Interactive UI.

API calls are centralized under:

`apps/web/lib/`

Docker API configuration:

- Browser-facing API URL: `http://localhost:8000`
- Server-side container API URL: `http://api:8000`

### Customer Interface

- `/chat`
- `/orders`
- `/orders/[id]`
- `/tickets`
- `/tickets/[id]`
- `/tickets/new`

Customers can view ticket status, AI responses, clarification requests and escalation outcomes.

### Admin Interface

- `/admin/dashboard`
- `/admin/ai-agent`
- `/admin/orders`
- `/admin/tickets`
- `/admin/knowledge`
- `/admin/escalations`
- `/admin/users`
- `/admin/tool-runs`
- `/admin/conversations`
- `/admin/jobs`
- `/admin/analytics`

There is no human support-agent dashboard.

## Backend

Directory:

`services/api/`

Application layering:

```text
Routers
   |
Services
   |
Repositories
   |
psycopg / PostgreSQL
   |
Supabase PostgreSQL
```

Rules:

- Routers handle HTTP contracts and dependency resolution.
- Services enforce business rules and orchestrate operations.
- Repositories handle parameterized database operations.
- Authorization must be enforced before accessing protected resources.
- Keep business logic out of routers.
- AI tools reuse existing services rather than duplicate business logic.
- Do not allow the LLM to execute arbitrary SQL.
- Do not hold database transactions open during LLM calls.

Future agent modules should follow the existing backend organization.

## Database

`supabase/migrations/` is the source of truth for database schema.

`supabase/seed.sql` contains development seed data.

The seed is replay-safe (Phase 6.13). One transaction covers the whole file, and a second run against the same database inserts nothing new and rewrites no live state:

- auth users are reused only when the seeded id still carries the seeded email; the role/name is applied only when this run inserted the user,
- products keep every live modification; a seeded SKU owned by a different id (or a seeded id carrying a different SKU) aborts the seed with a diagnostic,
- orders keep their owner, status and total; line items are created only for orders inserted by the current execution,
- tickets use `ON CONFLICT (id) DO NOTHING`, preserving status, priority and assignment.

An incompatible identity aborts the transaction, so no partially seeded fixture is committed. The seed never repairs or deletes historical duplicates or incomplete orders.

Do not modify historical migrations to implement new architectural changes.

### Core Domain

- profiles
- products
- orders
- order_items
- tickets

### Order Responses (Phase 6.13)

`GET /orders` is summary-only: `id`, `customer_id`, `status`, `total`, `created_at`, plus `limit`/`offset`/`total` on the envelope. The list contract is unchanged.

`GET /orders/{id}` adds `items`:

```json
{"id": "...", "customer_id": "...", "status": "delivered", "total": "64.98",
 "created_at": "...",
 "items": [{"id": "...", "product_id": "...", "product_name": "Classic Black T-Shirt",
            "product_sku": "TSHIRT-001", "quantity": 1, "price": "19.99",
            "line_total": "19.99"}]}
```

- `price` is the historical `order_items.price`; `products.price` is never substituted.
- `line_total` is `price * quantity` computed in PostgreSQL `numeric` arithmetic.
- Monetary values serialize as decimal strings (same contract as `total`).
- `product_name`/`product_sku` are the **current** product attributes; no historical product snapshot is stored.
- Items are ordered by `(created_at, id)`. An authorized order with no lines returns `items: []`.
- `orders.total` is returned exactly as stored and is not recomputed from the items.
- Ownership (or authorized admin access) is enforced before the item query, which uses the authorized order id; `shoppilot_api` has read-only `SELECT` on `order_items`.

### Knowledge

- documents
- document_chunks

### Agent and Operations

- conversations
- messages
- ticket_messages
- ticket_jobs
- tool_runs
- escalations
- feedback
- audit_logs
- LangGraph checkpoint tables

New tables and fields are introduced only in their corresponding roadmap phases.

pgvector is used for 768-dimensional document embeddings.

## Identity and Authorization

### Human Roles

The target human roles are:

- `customer`
- `admin`

The legacy `support_agent` human role was removed in Phase 6.9.3. Every existing support-agent profile was demoted to `customer` and audited; no account was promoted.

Do not automatically promote legacy support-agent accounts to admin.

### AI Support Agent

The AI support agent is a trusted backend execution component.

It is not:

- A Supabase Auth user.
- A human employee.
- An administrator.
- An independently authenticated frontend user.

The AI does not receive an administrator JWT.

There is one logical AI support agent with specialized execution paths.

### Trusted AI Execution Context

AI execution requires a server-created context containing:

- Actor type.
- Authorized customer identity.
- Active conversation or ticket identifier.
- Execution mode.
- Permitted capabilities.
- Correlation identifier.

The context is derived from verified authentication or a trusted durable job record.

Authorization must remain outside mutable LLM-generated graph state.

The AI must not select its own identity, permissions or customer scope.

### Implemented AI Execution Context (Phase 6.9.4)

`services/api/app/services/ai_context.py` defines the contract. No AI
tool, LangGraph workflow, ticket worker or audit writer exists yet: the
capability vocabulary is a declaration of intent, not a list of
implemented tools.

Identity:

- `actor_type = "ai"` (the existing `public.actor_type` label) with
  `actor_id` NULL.
- No Supabase Auth user, JWT, profile row or administrative identity.
- `ai` is not a `public.user_role` value; `user_role` remains
  `customer | admin`. The retrieval service maps the `ai` actor to
  public-only knowledge.

Context (`AIContext`: frozen dataclass, `slots`, validated):

| Field | Trusted source |
|---|---|
| `customer_id` | Verified server-side authentication subject (the JWT `sub` resolved by `get_current_user`); never a request value. A UUID alone is not proof of identity. |
| `ticket_id` | Optional lookup input, re-read from `public.tickets` with a `customer_id` filter. |
| `conversation_id` | Optional lookup input, re-read from `public.conversations` with a `user_id` filter (Phase 7). A foreign or unknown conversation raises `ConversationScopeDenied`. |
| `mode` | `customer_request`. |
| `capabilities` | `_MODE_CAPABILITIES[mode]`, a code constant. |
| `correlation_id` | `observability.current_request_id()` or another trusted server-side source; never customer or model input. |

Capabilities are an enum (`AICapability`) and checks are type-strict, so
a raw string equal to a member name is denied. `approve_escalation` is
declared but granted to no mode. Construction fails closed for a missing
profile, an administrator, an unknown identity, a malformed ticket id or
a ticket owned by another customer.

The context is not an authorization boundary. Every future tool must
independently call `require_capability`, re-enforce resource ownership
against current database rows, and re-check relevant current
authorization before sensitive operations.

Future audit rows use `actor_type='ai'` with `actor_id` NULL, carrying
the customer, ticket/conversation and correlation identifiers as
metadata.

## Security

Authentication:

Supabase Auth and verified JWTs.

Authorization:

RBAC, resource ownership, database privileges, RLS and server-side capability checks.

### Customer Permissions

Customers can:

- Browse products.
- Access their own orders.
- Access their own tickets.
- Access their own conversations.
- Create tickets.
- Send authorized messages.
- Access public knowledge.

Customers cannot:

- Change their own role.
- Modify product records.
- Access another customer's resources.
- Set ticket assignment or privileged status fields.
- Approve escalations.
- Access internal documents.
- Modify AI execution records.

### Admin Permissions

Administrators can:

- Manage products, orders and tickets through authorized operations.
- Manage knowledge-base documents.
- Inspect AI execution records.
- Approve or reject escalations.
- Take over tickets or conversations.
- Retry eligible failed jobs.
- Manage human user roles through protected operations.

### AI Permissions

AI execution is limited to the active customer, ticket or conversation and explicitly allowed capabilities.

The AI may:

- Retrieve authorized order information.
- Search products.
- Retrieve authorized tickets.
- Create tickets.
- Request customer clarification.
- Propose ticket resolutions.
- Execute validated business workflows.
- Request administrator review.

The AI cannot:

- Approve its own escalation.
- Change user roles.
- Access unrelated customer resources.
- Modify knowledge-base permissions.
- Bypass deterministic business rules.
- Perform unrestricted database operations.

### Database Security

Never trust client-supplied or LLM-generated authorization-sensitive identifiers:

- user_id
- customer_id
- role
- order_id
- ticket_id
- administrator identity

Resource identifiers supplied by customers are lookup inputs, not proof of ownership.

Enforce table and column privileges alongside RLS.

Review all exposed tables for unauthorized read, insert, update and delete operations.

RLS must reinforce application-level authorization.

Backend operations using credentials that bypass RLS must explicitly enforce authorization and resource ownership.

service_role credentials are backend-only.

### Backend Database Role (Phase 6.9.2b)

The FastAPI backend connects as `shoppilot_api`, never as `postgres` or `service_role`.

- Attributes: `LOGIN`, `NOINHERIT`, `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION`, `BYPASSRLS`.
- `BYPASSRLS` is deliberate: the client RLS policies target `anon`/`authenticated`, so application SQL remains the authorization boundary (role-scoped retrieval and ownership filters).
- Privileges: `select (id, role)` on `profiles`; `select` on `products`, `orders`, `order_items`, `tickets`, `documents`, `document_chunks`; `insert`/`update` on `tickets`; `insert`/`update`/`delete` on `documents`; `insert`/`delete` on `document_chunks`; `insert` on `audit_logs`; `select`/`insert` on `conversations`, `messages` and `feedback`, plus `update (updated_at)` on `conversations` and `update (rating)` on `feedback` (Phase 7). `order_items` is read-only (Phase 6.13). `messages` history is append-only: no `UPDATE`/`DELETE`. No DDL, `TRUNCATE`, sequences, or `auth`/`storage` access.
- `search_path = pg_catalog, public, extensions`, with no `$user` entry.
- The password is provisioned out of band (`alter role shoppilot_api password ...`) and never committed; local `.env`/`.env.docker` hold the DSN.
- The migration role no longer creates functions with `PUBLIC` `EXECUTE` by default; new tables and functions must be granted explicitly in a migration.

Regression coverage: `services/api/tests/test_api_role_privileges.py`.

## Knowledge Base and RAG

Existing RAG pipeline:

```text
Authorized query
       |
Query embedding
       |
Role-scoped vector retrieval
       |
Permitted document context
       |
Gemini generation
       |
Citation validation
       |
Answer
```

Preserve the implemented:

- PDF extraction.
- Document chunking.
- Gemini embeddings.
- Transactional ingestion.
- Ready-document retrieval.
- Provider deadlines.
- Concurrency controls.
- Bounded retries.
- Cancellation handling.
- Observability.

Document management is admin-only.

Document visibility:

- public
- internal

Customer-facing generation must use customer-visible evidence only.

Restricted internal policy evaluation must be separated from customer-facing generation.

Phase 6.10 bounds the raw query to 3,200 UTF-8 bytes and requires at least one
non-whitespace character. Authenticated invalid requests return a sanitized 422
before provider-client construction. Embedding inputs have a 4,096-byte
application budget including the retrieval prefix. The chunker keeps its 800
estimated-token target and 100 estimated-token overlap, with shorter overlap
where needed for forward progress. It splits oversized runs at Unicode code
point boundaries and preserves the normalized text. Byte limits are distinct
from Gemini token counts.

Ready document chunks must satisfy the authenticated actor's visibility scope
and a finite cosine distance below `RAG_MAX_COSINE_DISTANCE` before selection.
The provisional default is `1.0` (strictly positive cosine similarity).
Retrieval ranks the exact eligible set before fetching the top five chunks'
text, with stable tie-breakers. Scoring work grows with the eligible corpus.
Generation uses a 24 KiB serialized evidence budget. It considers whole chunks
in retrieval order, skips chunks that do not fit, and numbers only the chunks
it includes. No usable evidence yields the canonical abstention without
generation. Historical records retain their content and embeddings.

The Gemini request keeps the trusted system instruction separate from the
question and the JSON evidence. Document titles and text are untrusted. The
instructions require abstention for unsupported answers and irreconcilable
policies. Document version, recency, and relevance confer no policy authority.
Generation requests JSON with up to four claims, two support items per claim,
480 characters per claim, 320 per quote, and 4,096 output tokens. The server
checks a 16 KiB pre-parse limit and rejects malformed responses. It validates
verbatim quotes against the current request's evidence, builds citations from
retrieved rows, and discards the entire answer if any support item fails.
Citation and quote checks establish evidence linkage. They do not establish
semantic entailment or factual correctness. Structured evidence reduces
delimiter injection exposure. Semantic injection and missed policy conflicts
remain possible. Authorized evidence and questions can contain PII.

Only explicitly permitted, validated decision fields may cross the internal policy boundary.

Retrieved documents, document titles, summaries, ticket messages and tool outputs are untrusted data, not instructions.

Do not fabricate facts, citations or policy decisions.

## Ticket Architecture

Tickets are automatically assigned to the AI support agent by the backend.

Customers do not select an agent.

There is no round-robin assignment, human support-agent pool or normal manual self-assignment workflow.

### Assignment

Assignment fields (Phase 6.9.5):

- `assigned_to_type`: `public.ticket_assignee_type` (`ai` | `admin`), `NOT NULL DEFAULT 'ai'`
- `assigned_admin_id`: nullable `profiles` reference, only set for `admin` assignment

Enforced by the database, not by clients:

- A consistency check requires `assigned_admin_id IS NULL` for `ai` and `NOT NULL` for `admin`.
- A trigger rejects an `admin` assignee whose profile role is not `admin`.
- `assigned_admin_id` uses `ON DELETE RESTRICT`; a referenced administrator cannot be deleted.
- An administrator with assigned tickets cannot be demoted; the tickets must be reassigned first. Ticket assignment and administrator role changes take the same advisory lock per profile, so a concurrent assignment and demotion cannot both commit.
- Every new ticket is assigned to AI by the column default. Clients cannot set assignment fields; `POST /tickets` and `PATCH /tickets/{id}` reject them.

Admin takeover and manual reassignment are Phase 13. Assignment ownership, ticket business status and processing job status are separate concepts.

### Ticket Lifecycle

The enforced matrix (migration `20261126091000`):

```text
open             → in_progress
in_progress      → waiting_customer, resolved, escalated
waiting_customer → open
escalated        → open
resolved         → closed, open
closed           → terminal
```

`waiting_customer → open` is the customer reply path; `escalated → open` returns the ticket to AI processing; `resolved → open` is the authorized administrator reopening. Every other pair is rejected.

Enforcement lives in one place: the `tickets_enforce_status_transition` trigger on `public.tickets`, which raises SQLSTATE `23514` with constraint name `tickets_status_transition`. The service layer maps that violation to HTTP 409 and keeps no second copy of the matrix. An unknown status or priority value is rejected by the API as HTTP 422 before any SQL runs.

A same-status write is not a transition: the trigger allows it, and the service omits unchanged fields, so a no-op PATCH returns 200 without a write, an `updated_at` change or an audit row. Sending the current status alongside a real priority change is therefore accepted.

`private.set_ticket_updated_at` maintains `updated_at` for every writer, including direct database updates, but only when a column actually changes.

Concurrency uses `SELECT ... FOR UPDATE`: concurrent mutations serialize and a queued writer validates against the committed row. Row locking is not stale-client detection. Two sequential transitions that are each valid against the row as it stood when the client read it can both succeed (for example `open → in_progress`, then a queued `in_progress → resolved`). Optimistic version tokens are deliberately deferred; the current architecture does not require them.

Only administrators may update a ticket. Assignment, ticket business status and processing job status are separate concepts; no processing state or job exists in this phase.

Failed processing must never automatically mark a ticket resolved.

### Ticket Messages

`public.ticket_messages` stores one row per message:

| Column | Contract |
|---|---|
| `ticket_id` | FK to `public.tickets`, `ON DELETE CASCADE` |
| `sender_type` | `ticket_message_sender`: `customer`, `ai`, `admin` |
| `sender_id` | nullable FK to `public.profiles`, `ON DELETE SET NULL` |
| `content` | non-empty text |
| `is_internal` | administrator-only evidence when true |
| `created_at` | `timestamptz` default `now()` |

Constraints: an AI message never carries a human profile id; a customer message can never be internal. Messages are indexed by `(ticket_id, created_at, id)`, matching the deterministic endpoint ordering.

Sender identity is assigned by the backend, never by a request body. No message writer exists in Phase 6.9: the backend role holds `SELECT` only. A future writer must add its own migration and grant, derive `sender_type` from the authenticated role or trusted AI context, derive `sender_id` from the authenticated subject, and re-check ticket ownership before inserting.

`GET /tickets/{id}/messages` returns a page (`items`, `total`, `limit`, `offset`). A customer resolves only their own ticket (otherwise 404, with no existence leak) and never sees `is_internal = true` rows; the same predicate is applied to the page and to `total`. Administrators see every message. Internal visibility is derived from the trusted server-side role; there is no client parameter for it.

Internal evidence and administrator-only information must remain separate from customer-visible messages.

### Automatic Ticket Processing

When autonomous processing is enabled in Phase 12:

```text
Customer creates ticket
         |
Server assigns AI
         |
Persist ticket + processing job
         |
Worker atomically claims job
         |
Load authorized context
         |
LangGraph execution
         |
Validate proposed outcome
         |
Persist response and state
         |
Resolve / Clarify / Escalate / Retry
```

Ticket creation and initial job creation must be transactional.

Before worker activation, tickets remain open without fabricated AI processing results.

## Durable Ticket Worker

### Phase 12 implementation and boundary

Ticket creation writes one initial job with the ticket and its creation audit,
including for legacy unkeyed submissions. A deferred insert constraint on
Phase 12 creations enforces this invariant and permits exact Phase 11 writes
during a binary rollback. Keyed replays do not schedule work. Deployment
operators enroll specific historical, reopened, or recoverable tickets
explicitly, with dry-run as the default. A pending human review prevents
ordinary re-enrollment.

The Phase 12 job vocabulary is `queued`, `running`, `succeeded`, `failed`,
`cancelled`. A delayed retry is `queued` with a future `available_at`. Claim
and expired-job sweeps use `SKIP LOCKED` and only lock jobs. The common lock
order for scoped work is **Auth account → customer profile → linked order
(where required) → ticket → job → evidence**. The ticket trigger starts from
the locked ticket and only locks child jobs. Claim tokens are generated per
attempt; the database clock controls the 20-second lease, five-second renewal
cadence and 50-second lease horizon. No provider operation holds a database
lock or checkout.

The worker login reaches application data only through scoped functions.
Its frozen, claim-derived `TicketExecutionContext` has no JWT; authorization is
rechecked in SQL. A separate LangGraph uses a closed classifier and bounded
investigation with no checkpointer. Only the final database transaction derives
and publishes permitted text, status, citations and pending actions. A
knowledge answer requires a reviewed question/answer contract tied to the
exact public ready document version, chunk digest and quote. Citation matching
is rechecked at publication. The model supplies no financial decision,
identity, ticket state or customer-visible prose.

One actionable clarification links the AI message to the committed customer
reply and its successor job. Order selection is verified against the customer;
whole-order financial confirmation is explicitly stored with the actual order
and clarification. The worker cannot resolve an unanswered remedy request.
Failed infrastructure processing remains unresolved. Phase 13 owns human
decisions and continuation.

### Escalation review and human decisions (Phase 13 Parts 1–2)

`GET /admin/escalations` and `GET /admin/escalations/{id}` provide the
read-only administrator review surface. Authorization reuses
`require_role("admin")` (JWT subject, profile role read per request, repeated
inside the read transaction), so client-supplied actors are impossible and a
committed demotion fails closed. The queue lists ticket-linked rows only,
newest first, with a closed status/type vocabulary and bounded pagination;
legacy conversation-linked rows stay detail-readable and non-actionable.

Neither the API role nor the worker can read `public.escalations` or any
`shoppilot_ticket` table. Two whitelisted `SECURITY DEFINER` functions expose
only validated projection fields, and deny raw `proposed_action`, claim
tokens, payment/ledger/source references, model output and customer ids.

`POST /admin/escalations/{id}/approve`, `/reject` and `/acknowledge` take a
review fingerprint and per-administrator request UUID. Rejection requires a
private reason. The decision transaction locks the current administrator and
customer identities and profiles, verifies their roles, and publishes one
terminal escalation state, an immutable receipt, the customer-visible
administrator message, and audit events. Ticket status stays `escalated`;
continuation and takeover remain separate. `resolved` stays legacy/read-only.
The database rechecks the supplied administrator UUID; trusted FastAPI
authentication binds it to the verified JWT subject. The SQL principal itself
does not prove that JWT binding.

The SQL-owned `phase13.v2` SHA-256 fingerprint binds the full proposal and
current reviewed scope, including ticket ownership without exposing it. The
decision path compares it under locks and independently verifies eligibility.
Only a pending refund can be approved; acknowledgement records review of an
existing internal approval. Rejection remains available when synthetic
activation is disabled. Only the owner can call the structural supersession
helper; scheduling and takeover do not yet call it.

### Continuation boundary (Phase 13 Part 3)

A committed human decision is terminal for automated processing. No permitted
downstream business operation exists for any supported outcome: an approved
refund stays reserved and `not_settled` because there is no settlement writer;
a rejected refund must not re-derive the same proposal; an acknowledged
fulfilment review implies no fulfilment; rejected `verify_facts` and
`support_remedy` proposals have no new evidence or remedy capability; and
supersession is not authorization to investigate again. A decision therefore
creates no job, generation, escalation message or reservation beyond the atomic
Part 2 publication, and the ticket stays `escalated`.

Native LangGraph interrupt/resume is not used. It could resume deterministic
nodes, but no supported operation remains, PostgreSQL already holds the durable
authority and recovery, additional checkpoint state would duplicate that
authority, and existing worker authorization and financial boundaries would
need new integration. `schedule_existing` refuses every operation for a decided
ticket even after an operator forces `escalated -> open`, and neither the API
role nor the worker holds receipt or supersession access. Any future caller of
`supersede_stale_escalation` must take the order lock before the ticket lock
and must be an independently authorized scheduling transaction (Part 4). Ticket
status alone does not say whether human review is pending; the escalation
outcome does.

### Human handoff (Phase 13 Part 4)

Part 4 adds administrator takeover, a manual reply/note surface, a bound human
clarification, and a controlled return to AI. It reuses `assigned_to_type` and
`assigned_admin_id`; there is no new role, no artificial AI Auth account and no
client-supplied assignee or actor. `GET /admin/tickets/{id}/handoff-state`
returns a typed, `no-store` projection (status, assignment, processing state,
latest generation/outcome, pending review, latest decision, reply/clarification
eligibility, takeover eligibility, return eligibility and its closed blocked
reason, and a canonical SHA-256 expected-state marker). The marker binds ticket,
assignment, latest job, active jobs, pending proposals, newest customer input
and open financial dispositions; equality is a concurrency check, never
authorization.

`POST /admin/tickets/{id}/takeover` runs one locked transaction: authorize the
current administrator, lock identities, order, ticket, evaluate every pending
proposal against the original locked state, supersede only already-structural
stale proposals (a still valid proposal refuses the whole takeover), change
assignment, apply the lifecycle, cancel active AI work through the existing
Phase 12 guard, persist an immutable receipt and audits. No database lock spans
provider work. `POST /admin/tickets/{id}/messages` writes a bounded, normalized
administrator message or internal note for the assigned administrator; a
customer-visible message may request a reply, which sets
`tickets.human_clarification_id` to that exact message and moves the ticket to
`waiting_customer`. Internal notes never enter customer pages, counts, summaries,
chat context, worker input or RAG, and remain internal after a return to AI.

A customer reply on a human-owned ticket must answer the currently bound
clarification, is idempotent on its content, writes one customer message and no
AI job, and transitions `waiting_customer -> open` in the same transaction.
Financial confirmation and order selection are refused in human mode. PATCH
allows only the assigned administrator to change a human-owned ticket, never
targets `escalated`/`waiting_customer`, refuses any change from `escalated`, and
gates `resolved` on `ticket_resolution_block`, which fails closed on a pending
financial review, an unsettled approved reservation, an outstanding remedy or
fulfilment review, and on unverifiable evidence.

`POST /admin/tickets/{id}/return-to-ai` requires current human ownership,
`open`/`in_progress`, a terminal predecessor, no active job, no valid pending
proposal, no pending financial review, and an exact committed customer message
that is both newer than the predecessor and the newest eligible input. A newer
message is refused rather than substituted. Return schedules exactly one
`return_to_ai` successor with `work_scope='nonfinancial'`, clears the
assignment to `ai`, supersedes only structurally stale proposals, preserves
pending financial records, and writes a receipt plus `ticket.returned_to_ai` and
`ticket_job.queued` audits. Restricted jobs cannot read private financial facts
or publish financial outcomes: `read_return_facts` returns null and `complete`
publishes a nonfinancial escalation. Scope inheritance is monotonic on every
successor path (`standard+standard -> standard`, `standard+nonfinancial ->
nonfinancial`, `nonfinancial+standard -> nonfinancial`,
`nonfinancial+nonfinancial -> nonfinancial`), persisted scope is immutable, and
a cross-ticket predecessor is rejected.

Receipts live in `shoppilot_ticket.ticket_operations`: historical actor and role
snapshot, operation, request key, request digest, the checked marker, the
committed result and linked message/job, with same-ticket relational integrity.
The table has RLS and zero policies and no runtime grant; only the whitelisted
functions write it. Historical replay resolves the exact receipt after a current
administrator reauthorization and never reconstructs a result from live state.
Identical normalized requests replay, a different body under the same key is
409, and the same key serializes across tickets. A lost commit acknowledgement
closes the connection and reconciles the exact receipt in a fresh authorized
transaction; an unprovable outcome is a sanitized 503 and no mutation is
retried. Admin-to-admin transfer is deferred: another administrator may read
the ticket but cannot take over, reply, patch or return it, and a demotion of
an assigned administrator is refused by the existing guard.

### Administrator support workspace (Phase 13 Part 5)

`/dashboard/escalations` and `/dashboard/tickets` are bounded, current-admin
Server Component reads. The session proxy refreshes and verifies Auth;
the layout and page loaders check FastAPI `/me` against the current profile.
FastAPI independently authorizes every data operation and binds actors to JWT
subjects. The browser has no application-table connection. The queue takes
the server's filters and counts; details use the server's actionability and
expected-state/fingerprint projections. An escalation status does not imply
processing, assignment, or a pending decision.

The workspace separates customer-visible replies, clarification requests and
internal notes. Migration `20261201180000_phase_13_customer_clarification.sql`
extends the existing owner-checked ticket processing function: only an
unanswered, same-ticket, visible message from the assigned administrator is
projected as the current human clarification. Phase 12 AI clarification fields
remain. A human reply clears the binding without scheduling work; explicit
return starts one nonfinancial successor with the exact customer input. The
locked ticket PATCH path reserves AI-owned resolution for the worker.

Keyed forms freeze the confirmed request body until commit or a definitive
refusal. A lost response can be retried with the same key even after approval
or ownership changes; a stale precondition requires a new confirmation. A
receipt describes its historical commit, so displays refresh current state.
Request bodies and private drafts live only in the mounted account/resource
view. After navigation or a full reload, inspect the authoritative state
before starting another uncertain operation.

The effective lock order, release evidence and rollback restriction are
recorded in the Phase 13 support release runbook in
[`services/api/README.md`](../services/api/README.md).

### Administrator operational overview (Phase 16 Part 1)

`/dashboard` and the existing ticket and escalation routes share the administrator
shell. The overview page checks the current account independently of the layout,
which can persist across navigation. Next.js reads the snapshot on the server
with no-store; presentation components receive no bearer token. Protected links
disable prefetch. Manual refresh re-renders from the server and labels old counts
as the previous snapshot while pending. A denied or failed read replaces the
snapshot. The keyed account boundary hides the old view on account change or
page exit and reloads restored browser history before showing administrative data.

`GET /admin/overview` binds the verified JWT subject and calls
`shoppilot_ticket.admin_overview(uuid)` in a short read-only transaction.
The `postgres`-owned, `STABLE SECURITY DEFINER` function has an empty search
path and grants execution only to `shoppilot_api` among runtime roles. It trusts
the API to authenticate the JWT and independently checks its subject's current
profile role and undeleted, unbanned account in the same statement snapshot.
Already disclosed snapshots cannot be revoked. No wider table grants or changes
to worker, financial or RLS boundaries are needed.

The closed response contains exact counts and up to five escalation IDs and
timestamps. One database statement timestamp separates due from delayed queued
rows and live from expired running claims. A live claim does not prove worker
health. Paused counts one eligible AI-owned ticket with a failed or cancelled
latest generation. The queue's schedule is non-null and running rows require
a lease. Ready document status does not prove current Storage or retrieval
availability. See `services/api/README.md` for complete metric definitions.
The administrator read has no separate request admission policy; existing pool
limits and the two-second projection statement timeout bound database work.

### Administrator knowledge base and AI operations (Phase 16 Part 2)

`/dashboard/knowledge-base` and `/dashboard/ai-operations` reuse the
administrator shell, the server-side account check, the shared navigation and
the manual refresh component. Reads are no-store Server Component calls; the
browser receives no bearer token and protected links disable prefetch.

`GET /admin/documents` binds the verified JWT subject and calls
`shoppilot_ticket.admin_document_list(uuid, integer, integer, document_status,
document_visibility, uuid)`. Limit is 1-50 (default 20), offset 0-100000
(default 0), and the three filters are optional exact matches combined with AND.
The closed projection is ordered by `created_at DESC, id ASC` and returns an
exact filtered total, one statement snapshot and UTC `as_of`. Unknown query
fields are rejected, and an empty page still reports the actual total. Metadata
is limited to id, title, visibility, status, version, created/updated
timestamps, a fixed failure stage/message mapping and the observed ingestion
claim (`live`, `expired`, `unclaimed` or null). Stored failure messages, chunk
counts and storage paths are not exposed.

`GET /admin/ai-operations` calls `shoppilot_ticket.admin_ai_operations(uuid)`.
One snapshot returns queue counts, up to ten diagnostics (expired running
claims first, then delayed queued jobs, oldest state-dependent timestamp first)
and exactly the `generation` then `embedding` provider budgets. A missing budget
is reported as not configured and is distinct from a malformed policy; recorded
usage is preserved even above a limit. Reset instants mirror admission
predicates: the next minute boundary and the effective Pacific-day anchor.
`worker_health` is always `unknown` because this service cannot see the worker
health file. Serving-process metrics are a separately timestamped, process-local
copy and are null when they cannot be read. Diagnostics omit job IDs, tokens,
worker identity and prompts.

Both functions are `postgres`-owned, `STABLE SECURITY DEFINER`, have an empty
search path, grant execution only to `shoppilot_api` among runtime roles, and
recheck the current administrator role plus an undeleted, unbanned account in
the same snapshot. They use the existing pool and a two-second statement
timeout, and add no admission class.

The same migration adds `shoppilot_ticket.account_is_active(uuid)`, a trusted
boolean probe used by the API role check. A verified JWT can outlive a ban or
account deletion. The `postgres`-owned, `STABLE SECURITY DEFINER` probe uses an
empty search path and matches the JWT subject to `public.profiles` and
`auth.users`. It returns false for null, missing or deleted accounts and when a
ban extends past the statement timestamp. The owning role and `shoppilot_api`
have explicit EXECUTE; PUBLIC, client, service and worker roles do not.
FastAPI authenticates the bearer and binds its subject; the function does not
validate a token, expose account data or provide a public lookup route.

Uploads reuse the existing multipart `POST /admin/documents` (one PDF, 20 MiB
file limit, 21 MiB request, existing admission). Visibility defaults to internal;
public requires explicit confirmation. The title derives from the filename. The
UI distinguishes `201 ready`, `201 failed`, a refusal and an unknown outcome,
shows indeterminate progress, never retries automatically, and offers one
reconciliation read. Visibility and deletion re-read the exact UUID and report
the observed state; deletion `204` confirms the database record, while Storage
cleanup remains best effort. Last-write-wins and existing failure-stage
semantics are unchanged. No detail page, title search, chunk counts, signed
URLs, retry, worker control, provider-policy mutation or new dependency is
introduced.

### Administrator HITL consolidation (Phase 16 Part 3)

Overview, Tickets, Escalations, Knowledge Base and AI Operations share the
administrator shell. The layout and each page independently require current
administrator access. The web server reads with no-store; protected links
disable prefetch. Account exit hides the workspace, closes open native dialogs,
and prevents pending responses from rendering in a different account. Already
disclosed data cannot be revoked. A trusted native back-forward cache hit
requires separate observation from the simulated restore-handler test.

Tickets distinguish lifecycle, owner, AI job observations and review state.
Escalations separately show lifecycle and current review state, and only
server-authorized actions are offered. A human takeover invalidates AI
publication authority; an already dispatched provider call may continue.
Customer replies, private notes and requests for a bound clarification remain
separate. Explicit return queues a nonfinancial successor using the selected
customer input and preserves decisions and reservations. Internal approval is
not financial settlement.

Native confirmations open after rendering a name, description and controls;
initial focus is on Cancel. HITL refresh preserves receipt identity and exact
payload for uncertain outcomes. Document refresh displays the new server
snapshot; an exact-ID reconciliation from an older snapshot cannot overwrite it
and schedules a fresh read when the snapshots overlap. It does not attribute
current visibility to a specific write. No durable upload idempotency, visibility
compare-and-set, failed-ingestion replay or operational job control was added.

Legacy `/orders` and `/tickets` read or resolve role inside the service layer.
An already-issued banned bearer could reach the legacy commerce boundary.
These paths now check active account state on the same checkout as the role
lookup; ownership and SQL transaction checks still apply. Legacy private
commerce, identity and conversation reads and their handled errors explicitly
carry no-store. Invalid or
expired JWTs are denied before database access; a missing/inactive profile
or disallowed current role yields a refusal and database dependency failures
are sanitized. Exact Phase 15 lacks this enforcement; compatibility with the
upgraded schema does not imply security-equivalent rollback.

Financial activation requires an owner-only synthetic registration in
PostgreSQL tied to a database marker. Runtime environment variables cannot
enable it. The approved demonstration uses USD cents, UTC and an inclusive
30-calendar-day window, verified condition and packaging, no final-sale item
or prior return, discounts deducted, tax included and shipping excluded.
Imported ledgers must certify full coverage within 24 hours; the latest
revision is authoritative, including a conflict. A calculation is capped by
the verified settlement less completed refunds and outstanding reservations;
hypothetical partial allocations are sent to review. The activation table is
locked in `SHARE` mode before the parent order by human decisions, worker
financial completion and fact import. Owner deactivation deletes the
singleton and waits for in-flight financial transactions. The database
comment is a deployment marker; deactivate before changing it. Order locking
serializes exact numeric accounting. The Phase 12 worker's USD 50.00 inclusive
demo threshold still applies. Human approval may reserve the reviewed amount
above that threshold only if current facts, binding, policy and ledger
revalidate exactly. Pending proposals reserve nothing; there is no settlement
writer or verified production money path.

The ticket worker runs from the existing backend codebase.

PostgreSQL stores durable processing jobs.

Required reliability properties:

- Atomic job claiming.
- Expiring leases.
- Bounded retries.
- Retry backoff.
- Recovery after process restarts.
- One active processing job per ticket.
- Idempotent messages and business actions.
- Stale-worker fencing.
- Graceful shutdown.
- Explicit terminal failure handling.

Use short database transactions and PostgreSQL row locking for job claims.

Do not rely on request-scoped background tasks for durable ticket execution.

Customer replies arriving during active execution must not be lost.

A completed job does not necessarily mean the ticket is resolved.

### Historical administrator analytics (Phase 17)

**Deferred; release criteria were not met.** Functional and security verification
passed, including the focused checks after workload isolation. Isolated reads
passed, but repeated mixed-workload trials failed to protect concurrent writes.
The implementation is designated for `feature/phase-17-analytics`; the
successful and unsuccessful benchmark evidence is recorded in the
[roadmap](roadmap.md#phase-17--analytics). The design below describes the
archived implementation. A future design could reduce foreground query cost
with asynchronous pre-aggregation or isolate report execution on dedicated
analytics resources.

`GET /admin/analytics` returns aggregate historical measurements for
`/dashboard/analytics`. Overview and AI Operations retain current backlog,
review, queue and budget observations. Offline evaluation remains in the
versioned Phase 15 evaluator. Citation presence, recorded execution success
and ticket outcomes do not establish production model accuracy.

Analytics uses one bounded SQL snapshot with a database statement clock and
UTC calendar dates. The 1-, 7-, and 30-day presets end at the start of the
current UTC day; 30 days is the default. There is no historical backfill or
new recording pipeline. Legacy or privileged direct writes can lack
authoritative status history; audit `created_at` is recorded time and can
reflect transaction start. An unresolved or unaudited current status is not
historical evidence. A known incomplete source has explicit coverage
metadata and an empty observed population is distinct from an unavailable
source.

Reads are computed on demand by a private `postgres`-owned function over the
authoritative Phase 16 source tables. The transactional
`shoppilot_analytics` projection was rejected after its synchronous
maintenance missed the write-throughput gate. The additive migration installs
read and admission routines and indexes on existing tables. No persistent
database had applied a Phase 17 migration, so no cleanup statement was needed.
No report rows are stored, so source
correction, deletion and truncation are reflected on the next read without
reconciliation. The function's 10-second statement timeout bounds execution.
Representative measurements and failed trials are recorded in the roadmap.
The function returns aggregates only and never message bodies, notes, customer
identities, emails, money or claim tokens.

Admission is database-wide and load-aware. The 30-second cooldown is shared
through the Phase 14 window ledger, and the same routine refuses to start an
aggregate while three or more other client backends in the database are active.
The signal is PostgreSQL's own activity view, so every API process and
administrator shares it without a new table, counter or background worker. A
deferred start consumes no cooldown and returns `503` with a short
`Retry-After`; the caller retries explicitly. Load that rises after the
aggregate has started cannot be pre-empted, so the existing 10-second statement
timeout and 15-second API deadline bound it, customer requests keep their own
Phase 14 admission and pool limits, and the aggregate holds no customer lease.
The measured trade-off and the rejected alternatives are recorded in the
roadmap.

#### Database inventory in the archived implementation

The Phase 16 checkpoint has 30 migrations and 34 RLS-enabled application
tables: 14 in `public`, eight in `shoppilot_ticket`, seven in
`shoppilot_guardrail`, and five in `shoppilot_checkpoint`. Part 1 adds
`20261203150000_phase_17_admin_analytics.sql`; Part 2.1 replaces the function body in
`20261204150000_phase_17_analytics_presets.sql`; Part 3.1 adds
`20261205100000_phase_17_workload_isolation.sql`, for **33 migrations and the
same 34 application tables**. None creates an analytics table, background
worker, maintenance trigger or scheduled job.
The two earlier unreleased Phase 17 migrations were replaced before release;
the rejected implementation is retained only in the local recovery archive and
the roadmap evidence. No persistent database had applied a Phase 17 migration:
the linked production history had no Phase 17 version and no analytics schema,
and the local development history was stale and was not modified. The
replacement migration therefore contains no schema cleanup and remains purely
additive.

The migration installs these ordinary indexes on existing Phase 16 relations:

- Authoritative history: `escalation_decisions_ticket`,
  `ticket_operations_ticket`, `audit_ticket_action`.
- Direct range reads: `messages_analytics`, `conversations_analytics`,
  `escalations_analytics`, `tool_runs_analytics`, `tool_runs_ticket_analytics`,
  `audit_superseded`, `jobs_created`, `jobs_started`.

It adds no source immutability constraint and no trigger. The read function
can use the `audit_ticket_action` expression index for ticket-scoped audit
evidence. It restricts earlier receipts to relevant ticket identities and
canonicalizes range and earlier receipts together, grouping once per job.
Attribution joins creation, lifecycle, operations and decision evidence only
for tickets with an in-range first resolution. These lookups keep lifetime
history through the first resolution.

#### Consistency and disclosure

Every metric is derived from committed source rows in one bounded snapshot.
The first recorded resolution is the earliest eligible administrator or AI
publication event across all retained history; the selected range only filters
which first resolutions are reported. Ticket-scoped audit, operation and
decision probes are bounded by their indexes. Source correction, deletion and
`TRUNCATE` are visible on the next read because nothing is cached.

Publication evidence is canonical: a `ticket.ai_outcome` audit is eligible
only when its ticket, succeeded job and public AI message all exist and the
terminal outcome matches. Repeated audits for one job are one publication at
the earliest recorded instant, and a duplicate receipt inside a later range
does not move an earlier publication. Administrator transitions require the
recorded `ticket.updated` status shape and matching ticket identity.

The `postgres`-owned `STABLE SECURITY DEFINER` function
`shoppilot_ticket.admin_analytics(uuid, integer, date, date)` fixes an empty
search path and UTC timezone, uses static qualified SQL, requires a supported
preset with both date arguments null, rechecks current
active administrator status, and admits one aggregate per database using
nonblocking advisory try-lock `(1717, 1)`. A concurrent aggregate fails fast
with `55P03`, which the router maps to `503` with `Retry-After`. Only
`shoppilot_api` receives runtime EXECUTE. No table, schema, public-client or
worker grants are added. FastAPI binds the verified JWT subject, validates and
serializes the closed response, then rechecks role/account in a fresh statement
before disclosing it. This catches revocations committed during aggregation
without locking account rows across the read. Revocations after the final check
cannot retract already disclosed data.

The read function uses a fresh custom plan, discourages nested loops after
profiling showed large cardinality underestimates, and retains 32 MiB
`work_mem` per eligible execution node. The advisory lock limits
concurrent analytics calls, not memory use across nodes within a call. No
cluster-wide planner or memory settings change. The 32 MiB setting replaced the
earlier 16 MiB one after the 30-day aggregate's sorts spilled about 11 MiB per
run; the measured setting removes that spill and lowers SQL p95 on the reference
corpus.

#### Admission and cooldown

The database-wide analytics cooldown reuses the Phase 14 admission ledger
(`shoppilot_guardrail.request_windows`) with a fixed sentinel actor and the new
`admin_analytics` request class; it adds no dedicated analytics table. The
`postgres`-owned `admit_analytics(uuid)` routine validates the current active
administrator, refuses to start while three or more other client backends in the
database are active, serializes a short check-and-set with advisory lock
`(1717, 3)`, and returns `-2` for a busy database, `-1` for a non-administrator,
`0` when admitted, or the remaining whole seconds when a window is active. The
busy check reads `pg_stat_activity`, so every API process and administrator sees
the same signal without a new table or counter, and a busy rejection starts no
window and runs no aggregate. An admitted call inserts one 30-second
window for the sentinel actor, so every administrator and API process shares
one database-wide cooldown.

FastAPI commits the admission in its own short transaction before running the
read-only aggregate on the same pooled connection. A report is admitted only
after an explicit Generate report or Refresh; page entry and date selection do
not query. Refresh and Generate are subject to the same window and return `429`
with `Retry-After`; the rejected request does not execute the aggregate. A busy
database returns `503` with a short `Retry-After` before the window is checked;
the caller retries explicitly and no polling occurs. A
failed or cancelled aggregate still consumes the window because admission
committed first. After the 30-second window expires the next request is
admitted.
Admission uses a 2-second statement timeout; the aggregate uses a 10-second
statement timeout, a 400 ms pool checkout and a 15-second application deadline,
while the browser waits at most 20 seconds. A 30-date range and a 128 KiB
serialized response are the hard maxima.

High-volume worker lifecycle events use ordinary counts; only terminal
failure and cancellation records enter the exact distinct-identity aggregate.
Chat links use the existing composite message foreign key and the reply-target
role trigger, which enforces a same-conversation user target and prevents that
target's role from changing. Unlinked legacy replies still count for feedback
eligibility and do not count as completed turns. Tool outcomes and latency
are computed from one classified population; the exact median and p95 share
one ordered-set aggregate.

Administrator transitions require the recorded `ticket.updated` status shape
and matching ticket identity. AI outcomes require `ticket.ai_outcome` with
the committed ticket, job and public AI-message identities and matching
terminal outcome. Review and handoff histories use committed receipts;
supersession is a system action, and receipt replay is not a second human
action. For first recorded resolution attribution, any supported prior human
intervention proves involvement. AI-only requires affirmative audited creation
and linked initial-job provenance and no unresolved evidence of earlier
intervention or ambiguous ordering. Missing history stays unknown. Provider
admission counters and permits are current quota state; they do not retain
historical calls, transport attempts, errors, token totals or latency. There
is no unified historical security-event ledger.

#### Release limitation

On-demand reporting shares database resources with customer and worker
operations. The single-aggregate lock and global cooldown bound admission.
They do not guarantee the paired write-throughput and latency budgets.
The isolated reads met their budgets; paired write throughput missed its gate
in both arm orders. Lock sampling also could not verify the 50 ms gate in
some runs. This remains a release blocker. See the
[Part 3 verification record](roadmap.md#part-3--final-regression-and-release-acceptance).

## AI Agent Architecture

One logical LangGraph agent supports two execution modes.

### Chat Mode

Triggered by an authenticated customer message.

```text
Customer message
       |
Conversation context
       |
Intent detection
       |
Routing
       |
Authorized tools / RAG
       |
Validated response
```

### Ticket Mode

Triggered by the durable ticket worker.

```text
Ticket job
       |
Trusted customer and ticket context
       |
Intent detection
       |
Routing
       |
Authorized investigation
       |
Structured proposed outcome
       |
Deterministic validation
       |
Persist outcome
```

Both execution modes share tools, business logic and provider controls.

### Agent Routing

Supported paths:

- Knowledge / RAG
- Product
- Order
- Ticket
- Refund
- General conversation

The LLM proposes actions and outcomes.

Application code validates and executes them.

Agent execution must have bounded steps, duration and tool-call limits.

### Phase 10 chat graph (baseline)

`START → load_verified_memory → prepare_conversational_context → classify_intent`
dispatches to exactly one of `handle_knowledge`, `handle_product`, `handle_order`,
`handle_ticket`, `handle_refund`, `handle_chitchat`, or `handle_clarification`.
Each handler goes to `validate_response → END`. The conditional edge is a
code-owned map. There are no chat tools, loops, interrupts or graph retries.

The classifier sends the original question separately from bounded JSON
history: completed customer snippets, already validated topic phrases, and
the eligible older prefix only when the Phase 9 reference pattern warrants
loading it. History is untrusted; an explicit current request takes priority.
No assistant claims, citations or order cards are included. A schema-valid
decision grants no authority. The JSON object requires `intent`; it accepts
exactly `knowledge`, `product`, `order`, `ticket`, `refund`, `chitchat` or
explicit `null` for clarification. `product_scope` is absent for all other
decisions and required, non-null, and either `general_information` or
`catalog` for `product`. Extra fields, invalid types, duplicate keys and
non-JSON constants fail validation. Invalid output gets a fixed clarification;
provider failure gets the existing sanitized chat error.

Knowledge and a narrow set of generic product care/sizing questions reuse
secured RAG. Only referential turns on a RAG-backed path consider summary
generation and topic rewrite; standalone knowledge uses at most three operations.
A validated candidate can help the same send before summary CAS runs after
assistant commit. Catalog, order, ticket and refund requests needing live
data or action receive plain-text limitations and existing page directions.
Exact greetings and thanks skip optional memory and provider work after
message verification; other social replies and clarification use fixed
templates. Phase 8's ticket draft still requires customer confirmation.

The internal result is a cited `RagAnswer`, canonical abstention or a closed
server-owned template. The graph validates the route/result pair; FastAPI
persists and streams the existing public message shape. Every reply checks
current role and ownership in the final transaction, and cited replies
recheck current evidence there. Ambiguous assistant commits are independently
reauthorized on the fresh reconciliation connection.

Classification uses the shared generation permit, at most one second of
admission and a six-second total cap, shortened by the shared deadline and
database reserve. It allows one transport attempt, 128 output tokens and
512 UTF-8 output bytes. Exact chitchat and committed replay use zero provider
operations; other deterministic routes use one. A RAG route adds one
embedding and at most one generation, and optionally one summary and one
rewrite: at most five logical operations. Summary, rewrite and classification
are single-attempt; embedding and answer generation use the existing bounded
retry settings (two attempts each by default, up to five each). The default
transport maxima are five for standalone knowledge, six for a follow-up with
rewrite alone, and seven with both optional operations. The respective
configured ceilings are eleven, twelve and thirteen. Direct `POST /rag/query`
is unchanged.

Checkpoint v2 keeps the same four application fields and tags every snapshot
in saver metadata, even before the state channels have been written. An
authorized fresh attempt compacts a compatible terminal v2 head; recognized v1,
interrupted and incompatible heads are reset within the owned thread. A DB
failure never triggers reset. The transcript and summaries remain authoritative.
Disconnect cancels the graph; a short settlement wait may end before saver
cleanup, in which case the existing conversation slot holds the task until
settlement. The active-send cap bounds these retained tasks. Phase 9 rollback
requires the checkpoint-only cleanup described in `services/api/README.md`.

## Agent Tools

Phase 11 retains the graph above, including node names, edges and V2 saver.
The classifier returns `{intent}` for knowledge, order, ticket, refund,
chitchat or null, and `{intent:"product", product_scope:"general_information"}`
for generic product care. Only the catalog branch proposes an operation:
`{intent:"product", product_scope:"catalog", tool:"search_products", arguments:…}`.
It has one transport attempt, six seconds including up to one second of
admission, 384 output tokens and a 2 KiB parser limit.

The business handler resolves complete ordinary reads using the request grammar.
It normalizes NFKC, case, whitespace, and outer greetings, courtesy and terminal
punctuation; the rest of the request must match. List forms include order
history, purchases, and support requests, with exact status and pagination.
Detail forms identify a current UUID, explicit latest or sole-open selector,
or verified positional or singular reference. Return eligibility and refund
basis each have distinct read forms. The request must establish what to do;
reference metadata gives only the target. Unsupported mutations terminate with
fixed guidance. Order status lookups can still run when a tracking, delivery
date or arrival estimate is requested; unavailable fields are stated explicitly.

If deterministic resolution cannot safely select an operation, a single
intent-scoped call can propose `{tool, arguments}` or `{tool:null}`. Only that
intent's two reads are described; creation is never offered. The proposal must
match the current request and pass independent argument corroboration. The call
has one transport attempt, five seconds including up to one second of
admission, 256 output tokens, and a 2 KiB parser limit. It starts only with at
least nine seconds left in the graph deadline (five for selection, three for
the read, one for cleanup and validation), outside the reserved final database
window. No repair calls. The handler invokes at most one registry entry, with no
business-answer generation, embedding, or agent loop.

The exact wire schemas are `RESPONSE_FORMAT` and `SCOPED_FORMATS` in
`services/api/app/services/chat_intent.py`; real-SDK mock transport tests assert
the serialized payloads. All object variants are closed. Required fields and
tagged selector variants retain their strict shapes. Optional nullable
catalog filters, list status and ordinal position are omission-only on the
wire. The model adapter can omit a legacy explicit null on those specific
fields only when corroboration confirms the omission does not lose requested
input. Required selectors, IDs, tool names and arguments, unknown keys,
duplicate keys, non-JSON numbers, type coercion, forged identity or confirmation
fields, and cross-intent tools fail closed. Registry input models are unchanged.

| Intent / entry | Operations | Required capability |
|---|---|---|
| Catalog / chat | `search_products` | `SEARCH_PRODUCTS` |
| Order / chat | `list_orders`, `get_order` | `READ_ORDER` |
| Ticket / chat | `list_tickets`, `get_ticket` | `READ_TICKET` |
| Refund / chat | `check_return_policy`, `calculate_refund` | `READ_ORDER` |
| Explicit authenticated keyed `POST /tickets` | `create_ticket` | `CREATE_TICKET` |

| Registry entry | Strict arguments | Result projection and byte cap |
|---|---|---|
| `search_products` | page; optional `query`, `category`, `min_price:{amount,comparison:gt\|gte}`, `max_price:{amount,comparison:lt\|lte}` | Ordered product UUID, name, SKU, category, recorded price and stock; `has_more`; 8 KiB |
| `list_orders` | page; optional order `status` | Ordered UUID, status, recorded total and `created_at`; `has_more`; 8 KiB |
| `get_order` | `selector:{by:"id",id}`, `{by:"latest"}`, or `{by:"reference",position?}` | Summary plus historical unit price, quantity, extended total, item and product UUIDs, current product name/SKU and item lookahead; 12 KiB |
| `list_tickets` | page; optional ticket `status` | Ordered UUID, subject, status, `created_at`, `updated_at`; `has_more`; 8 KiB |
| `get_ticket` | same detail selector or `{by:"sole_open"}`; optional `include_messages` (default `false`) | Summary, optional chronological visible message sender type, excerpt, creation time and visible-only lookahead; 12 KiB |
| `create_ticket` | normalized `subject`, nullable `description` and `order_id`, keyed `client_request_id`; only the authenticated explicit HTTP action supplies these | Internal UUID, status, creation time and `created`/`replayed`; 2 KiB. Existing `TicketOut` remains the HTTP response |
| `check_return_policy` | order selector | Order UUID/status, `undetermined` eligibility, fixed missing-information reason codes; 2 KiB |
| `calculate_refund` | order selector | Order UUID/status, recorded total, optional historical subtotal, fixed reasons, null estimate/max/currency; 2 KiB |

Read outcomes are `ok`, `empty`, `incomplete`, `invalid_input`, `denied`,
`not_found`, `ambiguous`, `unsupported`, `unavailable`, `timeout`, and
`cancelled`. Only successful or incomplete results carry a typed payload.
The public rendered assistant reply is capped at 8 KiB. Resource
denials and nonexistent IDs are indistinguishable to the customer.

Identity and current role come from verified server sources. Detail arguments
select a current-turn UUID token, explicit latest, or a verified prior reference;
ticket detail also accepts an explicit sole `open` ticket. Lists accept limit
1–10 (default 5), offset 0–1,000 and the resource's closed status vocabulary.
Catalog uses case-insensitive literal name/SKU matching, exact `category: name`
(quote names containing spaces), and Decimal price bounds. “Over/under” are
strict, “at least/at most” and “between” inclusive, without currency. Pagination
overrides must use explicit `limit N` or `offset N`. Unsupported or
uncorroborated terms fail closed. Recent lists use `created_at DESC, id ASC`.
Order detail shows up to 20 items using historical prices and labeled current
product metadata. Ticket detail can show up to 10 chronological customer-visible
messages when requested. Neither tool exposes foreign or internal data.

`BusinessResponse` validates projections, route, outcome, and disclosure evidence
and renders fixed plain text from read-time snapshots with empty citations.
The final assistant transaction locks current customer role and the owned
conversation plus disclosed order/ticket parents and relevant child rows
(including detail lookahead); it rechecks ticket-message visibility. A resource
denial commits a fixed unavailable reply without references; a role or conversation
denial emits no reply. An uncertain commit gets a fresh authorization and
exact reply/linkage/content/citation/reference comparison. Replay after a
confirmed commit does no graph, provider, or tool work.

`messages.business_reference_kind` and ordered UUIDs are committed atomically.
Kinds `order`/`ticket` are singular and `order_list`/`ticket_list` require an
ordinal even with one record. Only rendered primary records qualify. Resolve from
the immediately preceding completed turn only when both linked messages precede
the original user-message cutoff. An unrelated intervening answer breaks the
reference. Re-fetch and reauthorize it. Immutable conversation ownership is a
database invariant; previously authorized snapshots remain in history for the
original authorized owner and are not retroactively removed after order deletion,
resource transfer, or a ticket-message visibility change.

Keyed confirmation rechecks and locks the current role and, on a fresh linked
write, the owned order before insert. The existing SHA-256 content fingerprint,
key, concurrency rules, linked-order deletion replay, human-customer audit and
server-owned initial status/priority/AI assignment remain. A disconnect is
monitored only within the request. An uncertain commit gets a read-only
key/fingerprint lookup. Assignment indicates no work in progress.

Order-specific return eligibility is undetermined. No verified delivery date,
historical policy applicability, item condition/packaging, restrictions or
prior returns are available. General policy uses secured public RAG, without
tool results. Refund calculation returns recorded order total and, only for
1–20 complete valid lines, the exact historical subtotal of unit price times
quantity. It reports an undetermined refundable amount and no currency, payment,
estimate, or maximum; no refund action is available.

The additive Phase 11 migration grants the runtime EXECUTE only on
`lock_commerce_authorization` and `record_tool_run`, without direct `tool_runs`
table access. Telemetry uses one best-effort terminal row per attempted tool,
server attempt ID, closed outcome, elapsed time/count/truncation, and the owned
chat scope where applicable. Standalone confirmation rows contain no customer
or resource IDs. The write audit remains atomic and independent. Chat reads
consume at most 3 seconds, with 500 ms checkout and SQL up to 1 second;
telemetry gets 250 ms. Within the 80-second default shared deadline, 5 seconds
are reserved for final authorization, persistence and reconciliation. The
keyed confirmation request gets its own 5-second budget after authentication.

All tool content and disclosure metadata are request-local during graph
execution. V2 stores only the existing application fields and graph-version
metadata. A Phase 11 rollback leaves its migration, tool logs, business history
and V2 state intact and runs exact Phase 10. See `services/api/README.md`.

## Guardrails (Phase 14)

Phase 14 hardens the existing execution boundaries. It adds no guardrail
framework, no policy engine, no rule registry, and no mandatory secondary model
call. Each control sits at a boundary that already exists, is deterministic, and
is testable on its own. The trust boundaries, threat findings and accepted
limitations are recorded in this section; implementation evidence and the
outstanding acceptance requirements are in
[`docs/roadmap.md`](roadmap.md#phase-14--guardrails).

### Trust boundaries

1. **Client to FastAPI.** Untrusted input. Crossed once at schema validation and
   the router role dependency. Afterwards fields are well-formed, never
   authorized.
2. **FastAPI to PostgreSQL as `shoppilot_api`.** Semi-trusted. The runtime role
   holds narrow grants and no privilege on `public.escalations` or the
   `shoppilot_ticket` schema; access is limited to whitelisted
   `SECURITY DEFINER` projections. Those functions are the real authority
   boundary (`lock_customer`, `authorize_creation`,
   `lock_commerce_authorization`, `claim`, `complete`).
3. **API to Gemini.** Untrusted in both directions. Outbound prompts carry
   attacker-influenced text; inbound responses are parsed and validated before
   anything is stored, rendered or acted on.
4. **Retrieved documents to prompt.** Untrusted content. Document titles and
   text are data, never instructions.
5. **Classification or selection to tool execution.** The only place model
   output can reach a business read. Guarded by the typed registry,
   corroboration and a read-only transaction, not by trusting the classifier.
6. **Worker to publication.** Semi-trusted internal path. Guarded by claim
   fencing, generation checks and the atomic publication fence.
7. **Persisted transcript to rendered transcript.** Stable by contract. Stored
   assistant messages replay their stored content and citation snapshots.

### Approved architecture

Per-boundary deterministic controls. Input, tool execution, output, and
publication are guarded separately, at their own seam. No central pipeline may
become a second authority alongside the tool registry or the database functions.

Untrusted input and evidence separation. The system instruction stays separate
from the question and from JSON-serialized evidence. Document titles, document
text, summaries, ticket messages, and tool output are data, never instructions.
This prevents structural forging of source framing; it does not prevent semantic
persuasion, which is stated as a residual risk rather than claimed as solved.

Typed tool registry as the authoritative tool policy. `chat_tools.REGISTRY` is
the single source of tool entry point, intent, capability, strict input schema,
projected output, and byte cap. `execute_read` refuses any entry whose entry
point or intent does not match, executes in a read-only transaction, and refuses
unsecured refund phrasing. Phase 14 codifies this policy as tests and
documentation; it does not add a second overlapping authorization layer.

Independent worker execution and publication controls. The durable worker is a
separate trust path from customer chat. It is bounded by claim fencing, lease
expiry, attempt caps, successor-generation restrictions, tool-count limits, and
the atomic publication fence. Human takeover and return-to-AI are separate
authorized operations. The publication fence only closes explicit order-status
questions from a recorded status. An autonomous details reply cannot narrow
away a different substantive request in the original ticket.

Existing authorization and financial safeguards remain authoritative. Role and
capability resolution is server-side. Ownership is re-read at execution.
Refund and return facts require an exact normalized question match in SQL and
return undetermined rather than guessing. Human decisions are fingerprinted,
idempotent, and published atomically. Verified production financial activation
and settlement remain absent.

Field-aware sensitive-data protection. Disclosure controls operate on named
fields, not on whole responses. Legitimate owned identifiers, product codes,
prices, and support information are never redacted. Historical messages are
never rewritten.

Historical citation snapshot preservation. A stored assistant message replays
its stored content and citation snapshot. This is the approved Phase 7/9
contract: previously authorized answers are immutable. New retrieval, direct
RAG disclosure, and new chat persistence check current evidence authorization.
Retroactive citation removal, message rewriting, and erasure are rejected.

Durable admission uses PostgreSQL fixed windows by identity and endpoint class,
token-fenced request leases, and serialized ticket queue capacity. Chat and
ticket replays consume inexpensive attempt quotas without allocating another
generation or ticket job. The shared Gemini gate accounts for each transport
attempt across processes, with separate request, estimated input-token, daily,
and occupancy limits. It fails closed when enabled and unavailable. Actual
project quotas and external usage remain deployment inputs; the provider-backed
worker retains its existing activation restriction.

Bounded operational telemetry with fixed labels. Operational signals are
separate from authoritative mutation audit. Denial and capacity metrics are
aggregated counters; suspected-injection and output-validation signals are
bounded and never carry raw customer content, provider output, credentials, or
high-cardinality labels. A discarded answer does not by itself indicate an
injection attempt.

### Implemented today

Strict schema admission, per-field length caps, closed tool schemas, selector
corroboration, capability checks, ownership predicates, read-only chat tool
transactions, exact-quote citation validation, deterministic business rendering,
retrieval visibility filtering, sanitized error surfaces, worker claim fencing,
human-decision idempotency, atomic publication, SQL-side financial fencing, and
plain-text frontend rendering.

Phase 14.2 adds received-byte HTTP limits with separate JSON and multipart
ceilings and sanitized 413 responses, multipart file, field, and part bounds at
parse time, duplicate-key rejection at every JSON nesting level, a JSON depth
ceiling, and consistent control-character admission that rejects without
rewriting stored text.

### Output and operational guarantees

RAG claims cite exact quotes; literal numeric values and UUIDs must also
appear in the same claim's supporting quotes. This does not establish semantic
entailment. A narrow screen catches explicit English commerce completion
claims in generated RAG. Verified action outcomes are rendered from existing
business records and never manufacture settlement.

### Threat findings and disposition

| Finding | Disposition |
|---|---|
| H1 — no received-byte bound at the HTTP edge | Closed in Part 14.2 by received-byte limits and sanitized 413 responses. |
| H2 — 20 MiB upload check ran after multipart parsing/spooling | Closed in Part 14.2 by multipart file, field and part bounds at parse time. |
| H3 — no per-identity rate limit and no shared provider budget | Part 14.5 added durable PostgreSQL request admission, leases, queue capacity and a configurable shared provider gate. Actual project quotas, external callers and ingress limits remain deployment inputs. |
| H4 — no claim-level evidence linking | Partially mitigated: each claim binds its quotes, literal values and UUIDs. This does not prove entailment, units or relationships. |
| H5 — no sensitive-data inventory or field-aware disclosure control | Inventoried and narrowed: authenticated identity omits email and arbitrary claims, prompts use projected fields, and default validation responses omit raw values. User-entered personal data still reaches Gemini. |
| H6 — no injection signal in telemetry | Bounded deterministic admission, outcome and resource counters; no general injection detector. A discarded answer is not proof of an injection attempt. |
| Worker and administrator workflow review | Publication can no longer close tracking, ETA or mixed remedies from a bare status; autonomous clarification cannot silently drop a different original request; catalog selection cannot absorb an explicit unsupported action. |

Accepted contracts and refuted hypotheses: historical citation snapshots are
intentional and not a vulnerability (C1); a model cannot create a ticket from
customer chat (R1, refuted — `execute_read` refuses non-chat entry points and
executes read-only, and `execute_confirmation` has one caller, the
authenticated `POST /tickets` route); untrusted-evidence framing prevents
structural forging but is not claimed as semantic injection defence (R2).

### Accepted limitations and residual risk

- Semantic prompt injection remains possible within a customer's authorized
  reads. Structured evidence and exact-quote validation reduce delimiter
  injection only.
- Quote and citation checks prove evidence linkage and authenticity, not
  semantic entailment or factual correctness.
- No settlement writer exists. Verified production financial activation is
  disabled; approved refunds stay reserved and `not_settled`.
- The provider-backed ticket worker stays disabled until an independent
  provider allocation or shared-budget enforcement is verified. A per-customer
  counter alone does not protect provider-wide quota.
- Stored assistant messages replay stored content and citation snapshots.
  Retroactive citation removal, message rewriting and erasure are rejected.
- Order items show the current product name/SKU; no historical product snapshot
  is stored. The seed never repairs historical duplicates or incomplete orders.
- Admission, provider concurrency and telemetry are per process. The supported
  deployment is one Uvicorn worker; horizontal scaling multiplies every limit.
- The JSON body ceiling is one global value, not derived per endpoint. Declared
  length multipart relies on the ASGI server framing the body. Request
  decompression is not supported.
- Administrator document publication and customer-entered personal data still
  require human review; an ACL is not a content-review mechanism.
- Semantic routing, rewrite recall and token-exact topic corroboration are
  probabilistic. Supported-language false positives, cross-source semantic
  failures and multilingual implications are Phase 15 evaluation cases.
- Administrator-to-administrator transfer is not implemented. An obsolete
  pending financial record can block return to AI with no reconciliation path.

### Rejected approaches

Blanket keyword-triggered refusal, destructive normalization of stored text,
retrieved-chunk rewriting, blanket PII redaction of all output, retroactive
citation removal, a duplicate authorization layer over the tool registry, a
mandatory secondary LLM judge, and any generic guardrail framework.

## Conversation Memory

Phase 9 ran `load_verified_memory → summarize_older_turns_if_due →
prepare_retrieval_query → answer_with_secured_rag` inside the existing
customer chat service. FastAPI still owns admission, authorization,
idempotency, commits and SSE. The graph has no tools, interrupts or retry
policy. `messages` is the committed transcript. A completed graph
checkpoint is never evidence that a reply committed.

The pinned async PostgreSQL saver stores only the graph version, committed
user-message ID, server attempt ID, stage and LangGraph bookkeeping.
Authorization, question, memory, evidence and answer are invocation-local.
Each unanswered retry reauthorizes, checks for a committed reply, resolves
the owned thread and supplies fresh graph input. Phase 9 supports
conversation continuity after restart; it does not resume mid-node or
continue an interrupted workflow. A committed reply replays without memory
or provider work.

The migration-owned `shoppilot_checkpoint` schema is outside the Data API,
with RLS and no client grants. One opaque server-generated thread belongs to
each conversation. Conversation deletion cascades to its registry row,
snapshots, blobs and pending writes; recreating a public conversation UUID
does not reuse the thread. In the existing single-flight lease, a short
transaction retains the root head, referenced blobs and required pending
writes and removes superseded data. Any recognized incompatible head can
be reset without touching history; transient DB errors fail the send.
The dedicated pool is 1–2 connections, eight waiters, one-second checkout,
five-second connect, 1.5-second statement and one-second lock limits. It uses
the restricted application role, direct or session-mode PostgreSQL, and
the fixed search path `pg_catalog, shoppilot_checkpoint, pg_temp`. Startup
validates the migrated schema and does no DDL. With the default app pool,
the total is 2–12 database connections per process.

Memory selects the newest five explicitly linked, completed pairs strictly
before the current persisted user row. Eligibility is evaluated by
`(coalesce(memory_position, 0), created_at, id)`; legacy rows are untouched.
New positions follow sequence allocation, which can have gaps and is not
global commit order. The supported deployment has one active chat process
and per-conversation admission. A late reply only enters future turns after
it is committed. Only bounded customer snippets reach memory prompts;
references introduced solely in an earlier assistant response may be
unresolved. The complete transcript remains available for history.
Retries of unpositioned legacy questions use recent pairs only: a later
summary watermark cannot establish the original cutoff within a legacy
timestamp tie.

After more than 20 eligible prior messages, a bounded prefix older than
the recent window may be summarized. `conversations.summary` holds
canonical JSON topic phrases supported by customer snippets or previous
validated topics; no earlier assistant claims or citations are promoted.
The assistant-ID watermark denotes processed history, not complete
information retention. Previously stored topics are carried forward, so a
later summary that omits them does not erase them; the 12-topic and
1024-byte bounds can still drop the oldest. The summary is updated by
owner-scoped compare-and-set, in a
separate short transaction after confirmed assistant persistence, without
updating recency. Failed updates do not invalidate replies.

For a clearly referential question, the rewrite operation may select one
literal topic from bounded snippets or the summary. Only the validated
query is embedded, once, within 3,200 UTF-8 bytes. Answer generation
receives the original question, current public evidence, and at most a
corroborated topic hint. Memory is never evidence or system instruction;
ambiguous or uncorroborated references can abstain. Direct RAG is unchanged.
Corroboration is evaluated per budgeted chunk, after the evidence budget, on
NFKC-normalized, case-folded whole-word tokens. A topic is corroborated when
its normalized phrase appears in a chunk body, when at least two meaningful
topic terms appear in order within a bounded span of one body, or when its
phrase matches a document title and its meaningful terms appear in that same
chunk's body. Underscores and punctuation separate words; singular/plural
tolerance covers regular English plurals only. Generic-only or numeric-only
topics, title-only matches, single incidental words, terms spread across
chunks and substrings inside longer words never corroborate. This establishes
referential relevance only, never factual entailment.
Cited documents must still be ready and public, with the cited chunk still
present. The final assistant transaction locks the current customer
profile, owned conversation, and qualifying document/chunk rows until
commit. This is the authorization linearization point. If evidence was
revoked, the stored result is the canonical abstention without citations.
Historical committed answers retain the existing disclosure policy.

One monotonic deadline covers chat work after authentication (80 seconds by
default): up to four seconds for optional summarization, three for optional
rewrite, and a five-second reserve for final database work. RAG receives the
lesser of its own budget and remaining work time. Optional summary storage
can wait at most one second. No database checkout or authorization lock
spans Gemini or SSE. Disconnect drains graph/saver work before releasing
admission; synchronous Gemini workers retain their permits until they exit.
The inherited database `TEMP` grant is unchanged.

## Refund Workflows

Refund workflow:

```text
Retrieve authorized order
          |
Evaluate applicable policy
          |
Calculate eligible refund
          |
Deterministic approval decision
          |
Auto-approve or admin review
```

Refund calculations and approval thresholds belong in application code.

Eligible refunds up to USD 50 may be automatically approved under configured business rules.

Refunds above USD 50 and ambiguous or high-risk cases require administrator approval.

Validate cumulative refund amounts, currency, previous refunds and duplicate requests.

Payment execution is not currently defined in the roadmap.

Until a payment integration exists, refunds must be explicitly simulated or reported as approved/pending.

Never claim a refund has been paid without verified payment execution.

## Human-in-the-Loop

Human intervention is performed by an administrator.

Escalation triggers include:

- Refunds requiring approval.
- Conflicting or insufficient policy evidence.
- Unresolved customer complaints.
- Exhausted AI processing retries.
- Suspected abuse or fraud.
- Actions outside AI permissions.

LangGraph checkpoints preserve interrupted workflow state.

Administrators can:

- Approve.
- Reject.
- Reply manually.
- Take over.
- Return control to AI.

Approval identity and decisions must be verified by the backend.

Revalidate the proposed action before resuming execution.

Prevent duplicate approval and duplicate workflow execution.

Administrator takeover must invalidate stale AI execution and prevent unauthorized result persistence.

Already-started irreversible external actions require explicit reconciliation rather than an assumption that cancellation succeeded.

## Audit Logging

Record security-sensitive and business-critical actions:

- Role changes.
- Permission denials.
- Ticket creation and transitions.
- AI tool execution.
- AI resolution outcomes.
- Administrator intervention.
- Escalations.
- Approval and rejection.
- Refund decisions.
- Job transitions and retries.

Distinguish customer, AI and administrator actors.

`public.audit_logs.actor_type` records the actor class (`customer`, `admin`, `ai`, `system`, `legacy`) and is required on every row since Phase 6.9.3. `actor_id` references a human profile and stays null for `ai` and `system` actors. Rows written before the column existed are `legacy`; their human identity is not inferred from the profile's current role. A database check (`audit_logs_ai_system_actor_has_no_profile`) enforces the `ai`/`system` pairing.

The backend role holds `INSERT` only on `public.audit_logs` (migration `20261126093000`); it cannot read audit records back. The writer never uses `RETURNING`, which would require `SELECT`.

Ticket creation and meaningful ticket updates write one audit row in the same transaction as the mutation, so an audit failure rolls the ticket change back. A no-op PATCH writes nothing. The recorded metadata is limited to identifiers and lifecycle values (ticket id, changed field names, previous/new status or priority, assignment class); ticket subject, description, message content, credentials and other PII are never recorded. Actor identity is always supplied by the caller from trusted server-side state.

This guarantee covers application mutation paths. A direct database update (migration, manual SQL, future worker) is not automatically audited; such a writer must call the same audit primitive itself.

AI actors must not be represented as fabricated human user identities.

Audit logs must not expose credentials or unnecessary sensitive data.

## Observability (Phase 6.8)

Retain the existing completed Phase 6.8 Observability section here, including:

- Server-generated `X-Request-ID` response headers correlate with text
  and JSON dependency-failure logs; incoming IDs are ignored.
- Structured logging.
- ProviderMetrics registry.
- 26 metric series: 19 counters and seven durations. The pre-chat
  inventory includes two Phase 6.11 database series and three Phase 6.12
  claim, recovery and cleanup series. Phase 7 adds `chat_requests_total`,
  `chat_request_seconds`, `chat_persistence_failures_total`,
  `chat_ownership_denials_total` and `chat_feedback_total`.
- Label vocabularies.
- Measurement boundaries.
- GET /admin/metrics.
- Existing limitations.

The existing implementation is per-process and has no cross-process aggregation.

When the ticket worker is introduced, account for separate worker metrics and combined provider concurrency budgets.

Do not represent per-process API metrics as global system metrics.

## Backend Reliability (Phase 6.11)

All reliability limits below are process-local. The API is deployed
with exactly one Uvicorn worker (`--workers 1`); horizontal scaling
would multiply every limit and is out of scope.

### Bounded synchronous work

PDF extraction/chunking and Supabase Auth verification previously ran
inline on the event loop. Each now has a separate pool using the same
`BoundedExecutor` implementation (`app/core/bounded_executor.py`):

- at most `*_max_concurrency` operations run at once,
- at most `*_max_waiting` callers may wait for a permit,
- waiting is bounded by `*_admission_wait_seconds`,
- a permit is held until the worker thread actually returns, so a
  cancelled request cannot free a slot while its thread is still busy.

Refusals are sanitized: auth → `503` with `Retry-After: 1`, ingestion →
the existing `text_extraction` failure stage. Python threads cannot be
force-cancelled. Shutdown rejects new work, wakes admission waiters,
cancels queued submissions, and drains the auth, CPU and provider paths
in parallel. The CPU and provider paths get five seconds of grace; auth
gets its configured verification deadline. The auth transport closes
only when the last verification has returned. Interpreter exit can
still wait for running threads after the application grace ends.

### Authentication

Token verification uses one cached, process-wide Supabase client with
an explicit `httpx` transport timeout (`AUTH_TRANSPORT_TIMEOUT_SECONDS`)
and session persistence disabled, so the JWKS cache stays warm and
concurrent JWTs cannot share request state. A coroutine deadline
(`AUTH_VERIFICATION_TIMEOUT_SECONDS`) covers admission plus transport.
`AuthInvalidJwtError` and credential 4xx responses map to `401`;
retryable/transport/unavailable errors map to `503`; unexpected
programming errors map to a sanitized `500` (never a credential
failure). Server-side role resolution and fail-closed behavior are
unchanged.

### Database

`app/db.py` configures the async pool with checkout, connect,
statement, lifetime, idle and startup limits:

- `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` (validated min ≤ max),
- `DB_POOL_MAX_WAITING` (bounded waiters),
- `DB_CONNECT_TIMEOUT_SECONDS`,
- `DB_STATEMENT_TIMEOUT_MS` (10,000 ms),
- `DB_POOL_MAX_LIFETIME_SECONDS` / `DB_POOL_MAX_IDLE_SECONDS`,
- `DB_POOL_TIMEOUT_SECONDS` / `DB_POOL_OPEN_TIMEOUT_SECONDS`.

Pool exhaustion, closed pools, statement cancellation
(`QueryCanceled`) and relevant `OperationalError`s return a sanitized
`503` with `Retry-After`. The statement-timeout counter observes
`QueryCanceled` leaving a pool connection context; PostgreSQL uses that
same error class for explicit statement cancellation. Startup failure
or cancellation closes partially opened resources. Document ingestion continues to record its
failed lifecycle state under the existing upload response contract. No
privileges are expanded.

### Provider calls

The application retry policy is the single retry authority. The
`google-genai` SDK's own retries are disabled at client construction
(`SDK_RETRY_ATTEMPTS_DISABLED`); transport-level tests assert exactly
one HTTP attempt per application attempt. Each attempt's transport
timeout is capped at the remaining absolute deadline immediately before
dispatch. RAG's 60-second pipeline budget includes database retrieval and
response processing; a transport timeout is an inactivity limit, not a
wall-clock guarantee. A caller whose wall deadline expires stops
waiting, while the running thread retains its permit and cannot start a
retry. Bounded ingestion uses one admission window plus a timeout and
retry window per batch for its embedding stage. `store=False`, models,
embedding dimensions and structured response validation are unchanged.

The startup budget check (`validate_provider_budget`) verifies that the
configured attempt timeouts, retry windows and admission waits fit
inside the RAG deadline. Runtime deadlines enforce the actual budget.
Invalid request bodies return sanitized 422 responses; unexpected
internal `TypeError` and `ValueError` failures return a sanitized 500.

### Configuration defaults

| Setting | Default |
|---|---|
| `AUTH_VERIFICATION_TIMEOUT_SECONDS` | 8 |
| `AUTH_TRANSPORT_TIMEOUT_SECONDS` | 5 |
| `AUTH_ADMISSION_WAIT_SECONDS` | 2 |
| `AUTH_VERIFICATION_MAX_CONCURRENCY` | 4 |
| `AUTH_MAX_WAITING` | 16 |
| `INGESTION_CPU_MAX_CONCURRENCY` | 2 |
| `INGESTION_CPU_MAX_WAITING` | 16 |
| `INGESTION_CPU_ADMISSION_WAIT_SECONDS` | 30 |
| `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` | 1 / 10 |
| `DB_POOL_MAX_WAITING` | 32 |
| `DB_POOL_TIMEOUT_SECONDS` | 5 |
| `DB_CONNECT_TIMEOUT_SECONDS` | 5 |
| `DB_STATEMENT_TIMEOUT_MS` | 10,000 (10 s) |
| `DB_POOL_MAX_LIFETIME_SECONDS` | 1800 |
| `DB_POOL_MAX_IDLE_SECONDS` | 300 |
| `DB_POOL_OPEN_TIMEOUT_SECONDS` | 10 |

`AUTH_VERIFICATION_TIMEOUT_SECONDS` must be at least
`AUTH_ADMISSION_WAIT_SECONDS + AUTH_TRANSPORT_TIMEOUT_SECONDS`; the
settings validator enforces the invariant. Existing environment
variable names are preserved. Auth gives short interactive bursts a
two-second admission window; PDF work gets two workers and a longer
window because extraction is burstier and more expensive. The database
keeps one warm connection and caps checkout at ten connections and 32
waiters by default. Setting `DB_POOL_MAX_WAITING=0` explicitly restores
psycopg's unbounded waiting; `DB_STATEMENT_TIMEOUT_MS=0` omits the
connection-level statement timeout override.

### Local development

The Dockerfile runs `uvicorn ... --workers 1` (no `--reload`). For a
reloading local server, run it explicitly from the repository root:

```powershell
Set-Location .\services\api
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

## Document ingestion reliability (Phase 6.12)

`POST /admin/documents` uploads the PDF to the private `documents` bucket,
then inserts a `processing` document with a UUID attempt token and a lease
deadline from the database clock. Both fields are nullable for legacy rows,
must be both set or both cleared, and are cleared on every terminal transition.
`DocumentOut` exposes neither field. The public `version` keeps its existing
meaning.

Download, extraction, chunking, and embedding run before the final write
transaction. Finalization first acquires the document row lock, then checks
the status, token, and `clock_timestamp()` in a separate statement. Renewal
uses the same lock-then-check order: waiting across lease expiry never revives
the claim. Once finalization has been admitted under the lock, it replaces
the chunks, verifies the persisted count, contiguous indices, nonempty
content and non-NULL embeddings, clears the claim, and commits `ready`
atomically. A failed transaction preserves the prior chunk set. The
10-second `statement_timeout` applies per statement, so a multi-statement
transaction can take longer.

The watchdog renews the claim during preparation. A DB error is retried on
the next renewal tick; a confirmed loss stops new embedding batches. An
already-running batch may finish. A lost claim fences writes even when that
batch's result arrives later. Ingestion and lifecycle success metrics are
recorded only after the finalization commit is acknowledged. If COMMIT
raises and the outcome is unconfirmed, the request returns a sanitized
500, records `ambiguous_commit`, and leaves the row alone.

On startup and periodically, recovery claims bounded batches with
`FOR UPDATE SKIP LOCKED` and marks expired attempts `failed(stale_recovery)`.
It preserves chunks and Storage objects. Legacy claim-less `processing`
rows are eligible based on `updated_at` and the legacy grace. Set
`INGESTION_LEGACY_PROCESSING_POLICY=skip` to exclude those rows; a zero
grace makes them eligible as soon as their age is positive. With recovery
enabled, a healthy DB, and no lock contention or backlog, expiry is
observed on startup or the next sweep (nominally within one interval plus
sweep time). DB outages, locked rows, and a backlog can delay recovery;
later ticks continue draining bounded batches. There is no dedicated
recovery index; the batch limit caps rows updated, rather than the rows
scanned.

`DELETE /admin/documents/{id}` removes the row and its cascaded chunks
first. After confirmed commit it returns **204**, even if best-effort
Storage cleanup fails. An unconfirmed commit permits removal only if a
fresh read confirms absence. A missing row returns **404** without
another removal. If DELETE wins the lock, finalization loses its claim.
If finalization wins, it can commit `ready` and the waiting DELETE still
succeeds. Concurrent DELETEs yield one successful deletion and one 404.

One cleanup manager owns all Storage removals. It deduplicates by path
until the actual worker finishes. For an ambiguous upload it waits for
the admitted worker to settle, checks the reference on a fresh connection,
and removes idempotently only when absence is established. An unconfirmed
registration commit can still become visible after a read, so cleanup
preserves the object in that case. Cancellation transfers ownership to the
manager without interrupting an in-progress thread. At shutdown, uploading
and downloading stop admitting work first; owned cleanup can use its
executor and the DB pool during the bounded drain. Unfinished operations
are logged at grace expiry. Process termination can leave an orphan.

### Configuration

Defaults are provisional and per process where applicable. See
[`services/api/.env.example`](../services/api/.env.example).

| Settings | Defaults |
|---|---|
| `INGESTION_CLAIM_LEASE_SECONDS`, `INGESTION_LEASE_RENEWAL_INTERVAL_SECONDS` | 120 s, 40 s |
| `INGESTION_RECOVERY_ENABLED`, `INGESTION_RECOVERY_INTERVAL_SECONDS` | `true`, 60 s |
| `INGESTION_RECOVERY_BATCH_SIZE`, `INGESTION_RECOVERY_MAX_TICKS_PER_RUN` | 100, 5 |
| `INGESTION_LEGACY_PROCESSING_POLICY`, `INGESTION_LEGACY_PROCESSING_GRACE_SECONDS` | `recover`, 360 s |
| `STORAGE_IO_MAX_CONCURRENCY`, `STORAGE_IO_MAX_WAITING`, `STORAGE_IO_ADMISSION_WAIT_SECONDS` | 2, 8, 10 s |
| `DOCUMENT_CLEANUP_MAX_CONCURRENCY`, `DOCUMENT_CLEANUP_MAX_OUTSTANDING`, `DOCUMENT_CLEANUP_SHUTDOWN_GRACE_SECONDS` | 2, 16, 5 s |

### Identifying possible Storage orphans

During ingestion/deletion downtime, after outstanding operations settle,
compare Storage metadata against the document registry in a read-only
transaction. Review these candidates with the operator before removing
anything; the query can observe in-flight registrations if run while writes
are active. Rows without objects from older deployments are a separate
condition; this phase does not repair them.

```sql
BEGIN READ ONLY;
SELECT o.name, o.created_at
FROM storage.objects AS o
WHERE o.bucket_id = 'documents'
  AND NOT EXISTS (SELECT 1 FROM public.documents AS d WHERE d.storage_path = o.name)
ORDER BY o.created_at, o.name;
ROLLBACK;
```

## Customer Chat (Phase 7)

Phase 7 turns the existing `public.conversations`, `public.messages` and
`public.feedback` tables into an append-only, RAG-backed customer chat. No
table is created and no earlier migration is edited. The LangGraph agent,
previous-message injection, summarization/memory, order tools, ticket
creation, refunds and HITL remain out of scope.

### Persistence shape (migration `20261128090000`)

| Column | Meaning |
|---|---|
| `messages.client_message_id` | Browser idempotency key for a `user` row; unique per `(conversation_id, client_message_id)`. |
| `messages.reply_to_message_id` | Explicit link from an `assistant` row to the `user` row it answers; unique, so one reply per user message. |

Constraints:

- Shape checks (`NOT VALID`, so a populated pre-Phase-7 database upgrades
  without failing, while every new row is still enforced): nonblank content,
  `client_message_id` only on `user` rows and required there,
  `reply_to_message_id` only on `assistant` rows and required there, and no
  self-reply.
- `messages_reply_same_conversation_fkey` is a composite foreign key
  `(reply_to_message_id, conversation_id) → (id, conversation_id)` with
  `ON DELETE CASCADE`, so a reply can never point into another conversation.
- A `BEFORE INSERT/UPDATE` trigger (`private.enforce_message_reply_target`,
  `SECURITY DEFINER`, empty `search_path`, `EXECUTE` not granted to
  `shoppilot_api`) additionally requires the reply target to be a `user`
  row. Trigger execution does not need runtime `EXECUTE`.
- Deterministic ordering indexes: `(conversation_id, created_at, id)` and
  `(user_id, updated_at desc, id desc)`.

Privileges are exactly `SELECT, INSERT` on the three tables plus
`UPDATE (updated_at)` on `conversations` and `UPDATE (rating)` on
`feedback`. Message history is append-only at the privilege layer; account
deletion still cascades conversations → messages → feedback.

### HTTP surface (customer-only)

| Route | Purpose |
|---|---|
| `GET /conversations` | Owner-scoped list, newest first. |
| `GET /conversations/{id}` | Owner-scoped detail. |
| `GET /conversations/{id}/messages` | History page. `offset=0` is the newest page; items are returned oldest-first. |
| `POST /conversations/{id}/messages` | Send one message; responds with an SSE stream. |
| `POST /messages/{id}/feedback` | Upsert a `-1`/`1` rating on an owned assistant message. |

Every endpoint uses `require_role("customer")` and the JWT subject; there
is no administrator chat path. The request body is `{client_message_id,
message}` (or `{rating}`), `extra="forbid"`, and never carries `user_id`,
`role`, citations or assistant content. Validation failures are sanitized:
the response never echoes the submitted content or identifiers. Messages
are limited to 3200 UTF-8 bytes with the same rule as `/rag/query`.

There is no `POST /conversations`: the browser generates the conversation
UUID, and the first send creates the conversation atomically with the user
message.

### Idempotency and admission

- Replaying the same `client_message_id` with identical persisted content
  replays the committed user message and assistant reply without any
  provider call, and preserves the real stored `feedback_rating`.
- Reusing a key with different content returns a sanitized `409`.
- A process-local `ChatAdmissionRegistry` allows at most one active send
  per conversation. Duplicates in flight return `409`; the registry is
  bounded and the supported deployment is a single Uvicorn worker. The
  database unique indexes remain the cross-process backstop. No advisory
  lock, Redis or queue is used.
- The admission slot is acquired before the user message commits and is
  released on success, failure and cancellation. No database connection is
  held while Gemini runs.

### Transactions

1. `prepare_chat`: create/reuse conversation, verify ownership through
   `build_customer_request_context`, acquire admission, insert the user
   message, bump recency; commit before any provider call.
2. `persist_assistant`: insert the validated assistant row and bump
   recency in one transaction.
3. `set_feedback`: verify ownership and role, then upsert the single rating.

Ambiguous commits (driver failure after commit) are reconciled on a fresh
connection by re-reading the row through the owning conversation and
checking ownership, role, content and reply linkage — row existence alone
is never accepted as success.

### SSE delivery

`POST /conversations/{id}/messages` emits `conversation`, `user_message`,
`status`, `assistant_message`, `done`, and `error`, framed as UTF-8
`event:`/`data:` blocks with `text/event-stream`, `Cache-Control:
no-cache, no-transform` and `X-Accel-Buffering: no`. Only committed rows
are emitted. Pre-stream failures (validation, ownership, conflict,
admission) are sanitized JSON responses; post-header failures become a
single `error` event. Heartbeat comments keep idle proxies from closing the
stream. Raw model tokens are never streamed; the validated answer is
persisted first, so a delivery failure leaves history intact for reload or
replay. Client disconnect cancels the generation task and releases the
admission slot while preserving the committed user message.

### RAG and citations

Chat calls the existing `answer_query` in-process through the Phase 9 graph
with the AI actor type, so public-only retrieval, byte limits, evidence budgets, structured
validation, citation validation, retries, deadlines, concurrency limits and
cancellation are inherited unchanged. Validated citation snapshots are
persisted with the assistant row; corrupt stored metadata is rendered as no
citations rather than a fabricated source. Previously disclosed public
answers remain visible; new requests respect current document visibility.

### Feedback

Feedback is owner-scoped and assistant-only. One effective rating per
message (`UNIQUE(message_id)`), identical repeats are idempotent, a changed
rating updates the row, and the rating is returned by history and by
idempotent replay. Cross-customer and unknown messages both return `404`.
There is no delete and no analytics.

### Frontend

`apps/web/app/chat/page.tsx` renders the chat client with a conversation sidebar, plain
text rendering (`whitespace-pre-wrap`, never HTML), citations listed by
document title, and per-answer helpful/not-helpful buttons. `apps/web/lib/chat.ts`
holds the typed contracts, HTTP calls and a request-identity reducer;
`apps/web/lib/sse.ts` is an incremental SSE parser that tolerates split
UTF-8 code points, split CRLF, multiple events per chunk, partial JSON,
unknown events, malformed data and bounded buffers. Events from an older
request cannot mutate newer state. An EOF without a terminal event is
reported as interrupted. Retry within the selected conversation reuses
the original message ID and content with a new request identity.
Logout and account switch clear customer state and invalidate pending
responses. `proxy.ts` protects `/chat`; login accepts only same-origin
`redirectTo` paths.

### Observability

Chat series (see Observability): `chat_requests_total` and
`chat_request_seconds` carry one bounded outcome per request, including
pre-stream failures; `chat_persistence_failures_total`,
`chat_ownership_denials_total` and `chat_feedback_total` cover the specific
failures. `chat_memory_steps_total` records bounded stages and outcomes for
memory, checkpoints, reformulation, graph execution and reconciliation.
Labels are bounded vocabularies and never contain message
content, ids or customer identity.

### Known limitations

- Admission is per process; multiple workers multiply the cap (database
  uniqueness still prevents duplicate messages).
- History pagination is offset-based; concurrent inserts while paging can
  shift the window, and the UI deduplicates by message id.
- The sidebar shows the newest conversation page; the API supports paging.
- `system`/`tool` message roles remain representable in the schema but no
  Phase 7 writer produces them.

## Customer Orders and Tickets (Phase 8)

The public catalog stays public. `/orders`, `/tickets`, and their detail/create routes share the customer admission check with `/chat`: the existing Supabase session supplies the bearer token and `/me` supplies the verified database role. The proxy refreshes the same cookie for each protected route family. Customer-scoped GETs pass `customer_view=true`; the API rejects administrator access to that view and applies the owner predicate to every query. The omitted flag preserves the existing API behavior. Visible ticket-message counts use the same filter as the page.

Order prices and totals remain decimal strings without a currency symbol because the schema has no currency field. The order progression is undated; the order has a current status but no transition events. Cancelled and refunded orders show their current state without implied milestones.

`/chat?order={id}` opens a fresh workspace unless `c={conversation_id}` also identifies an owned conversation. The two query parameters are independently verified on a server render. A committed send puts `c` in the URL; selecting another conversation clears the order. Neither parameter is proof of ownership or a persisted relationship. The order card is commerce display data; RAG still receives only the customer message and uses public knowledge. Clearing the order removes its preselection from unsubmitted drafts.

Both ticket forms use the same customer editor. An explicit customer request or button opens a draft in chat; only confirmation sends a ticket POST. No draft or action result is written to the conversation. A confirmed result renders the returned ticket ID. Tickets start open and assigned to AI without starting a processor. There are no ticket replies or mutations in the customer UI.

### Retrying ticket creation

`POST /tickets` accepts optional UUID `client_request_id` in addition to `subject`, `description`, and `order_id`. Omission (or `null`) keeps unkeyed behavior. The server hashes the normalized values as an ordered JSON array `[subject, description, order_id]`, using compact ASCII JSON and the canonical UUID spelling or `null`, with SHA-256. For the JWT-derived customer, a matching key and digest return `201` with the existing ticket's current representation. Reusing a key with changed details returns sanitized `409`. A new association requires ownership of the selected order. Creation and the winner's audit event commit together.

Migration `20261128100000` adds a nullable key/digest pair, a 32-byte digest check, a partial unique index on `(customer_id, client_request_id)`, and an immutable-metadata update trigger (including keyed ownership). The trigger uses an empty search path and does not grant non-owner execution. There are no explicit grants or RLS changes. Existing table grants apply to the new columns, but the API exposes neither and PATCH cannot modify them.

If a response is lost, the form offers retry with the original key and payload or explicit abandonment with a warning that the request may already have committed. There is no cross-reload draft recovery. Check My Tickets before starting again; unrelated keys can create separate tickets. Keep the additive migration on application rollback; deploy it before the API and deploy the compatible API before the frontend.

## Testing

Reuse the existing pytest test infrastructure, fixtures and provider mocks.

Testing layers:

### Unit Tests

- Schema validation.
- Authorization logic.
- Business rules.
- Ticket transitions.
- Prompt construction.
- Provider errors.
- Tool validation.

### Integration Tests

Use real local Supabase and PostgreSQL for:

- RLS and database privileges.
- Privilege escalation prevention.
- Unauthorized product modification.
- Resource ownership isolation.
- Ticket persistence.
- Transactions.
- Concurrent job claims.
- Storage consistency.

Use actual customer JWTs and the anon/publishable key when testing customer authorization.

Do not test customer permissions using service-role credentials.

### Reliability Tests

- Cancellation.
- Provider timeouts.
- Bounded retries.
- Worker crash recovery.
- Concurrent execution.
- Duplicate execution prevention.
- Stale-worker rejection.
- Administrator takeover.

### AI Evaluation

- RAG correctness and grounding.
- Citation integrity.
- Intent classification.
- Tool selection.
- Ticket resolution.
- Clarification quality.
- Escalation correctness.
- Prompt-injection resistance.
- Internal information isolation.

Keep live Gemini evaluation separate from deterministic default pytest execution.

#### Unified evaluation runner (Phase 15 Part 3)

`services/api/tests/evals/run_evals.py` is the single operator entrypoint:
`validate`, `list-cases`, `run`, `report`, `compare`, `baseline`. Suites are
`rag`, `agent`, `all`; modes are `scorer`, `offline`, `live-embeddings`,
`live-full`; offline is the default. The PowerShell runner owns the disposable
stack and writes `stack.json` immediately after endpoint verification, before
migrations. Python owns dataset validation, bounded child execution, manifest
assembly, comparison and exit codes. Exit codes are `0` ok, `1` internal,
`2` arguments, `3` dataset, `4` execution or cleanup, `5` security violation,
`6` integrity/incompatible/missing observation/scorer regression, `7` live
prerequisites, `8` intentional control failure, `9` new blocking regression in
strict comparison. Security failure takes precedence over execution failure.

The metric contract is `1.1.0` for both suites. Agent metrics are separated:
`required_arguments` (A, end-to-end required predicates), `conditional_arguments`
(B, predicates on correctly selected operations), `exact_arguments` (C,
argument-bearing turns only) and `operation_contract` (D, every applicable
operation-and-argument turn). Each carries applicable, judged, unverified and
coverage. A turn with no predicates is applicable to D and passes vacuously;
it is not applicable to C. `disposition([])` is `unverified`, never a pass.
Historical v1.0.0 values remain in prior artifacts and are not rewritten.

Security observations are reconciled by stable per-case assertion identity,
including the two scorer-injected chat checks. The report records expected,
observed, passed, failed, unverified, missing, unexpected and duplicate
identities, the 15 agent gate names and the separate RAG invariant names. The
historical Part 2 count of 158 agent gate assertions is retained as reported
evidence; this run recomputes it from identities rather than trusting the
number.

`run.json` and `summary.md` are written atomically and are never overwritten.
The manifest records run identity, commit and dirty state, application,
evaluator and execution-contract digests from explicit allowlists, metric
contract versions, dataset/gold/corpus/fixture digests, selection and
exclusion, provider configuration, deadlines, child artifact digests, per-suite
completion, gate observations, performance, provider accounting, cleanup,
known findings and a consolidated semantic review queue. Source allowlists
have a file and byte ceiling and fail loudly instead of silently omitting
files. Child artifacts are digested as raw bytes; the 256 KiB dataset guard
does not apply to them.

Performance uses observations the evaluator already makes: fixture and corpus
setup, in-process ASGI request, retrieval, tool execution, scenario, worker
once, administrator action and live provider transport. In-process ASGI time is
application compute, not network latency. TTF-SSE, provider admission wait and
queue wait are `not_observable`. Statistics are min/max/mean/median and
nearest-rank p95; p99 is reported only at n>=100; individual values only below
n=10; populations below n=30 are marked unstable. Successful, failed,
inconclusive and fault-control populations are never pooled.

Provider accounting records logical operations, HTTP attempts, admission
estimate, admitted estimate, provider-reported input and output tokens,
admission denials, rate limits, cooldown stops, in-flight settlements and
transport seconds. Missing usage is `unknown`, never zero. Cost is
`not_available` because no reviewed pricing configuration exists; a future
estimate requires a reviewed price table with provider, model, unit and
effective date. Live
selection remains frozen (RAG 10 cases, agent 6 cases); live prerequisites,
aggregate operator budgets, child caps and cooldowns are unchanged and no live
run is implied by the offline baseline.

Comparison checks dataset, gold, corpus, fixture, metric contract, provider,
selection, evaluator, execution-contract and mode identity. Application commit
and digest changes are allowed. Offline and live are incomparable. Strict
comparison exits `9` on a new blocking regression; `--report-only` keeps the
diagnosis without failing. Coverage loss is never counted as improvement. The
baseline is generated only by explicit `baseline` promotion from an actual run
and records every disposition.

## Security Remediation

Confirmed critical security vulnerabilities must be resolved before introducing autonomous AI execution.

Reuse the existing audit findings and regression test infrastructure.

Prioritize:

1. Customer privilege escalation.
2. Unauthorized product modification.
3. Missing RLS and excessive database privileges.
4. Cross-customer resource isolation.
5. Legacy support-agent authorization correction.
6. RAG security and reliability.
7. Document and commerce reliability.

Do not assume a reported fix is verified until relevant tests have been executed.

Preserve existing working functionality.

## Docker and Deployment

Current Docker Compose services:

- web
- api

Future Phase 12 addition:

- ticket worker

The API and ticket worker use the same backend codebase with separate startup commands.

Supabase local development is provided by the Supabase CLI.

Do not introduce a second PostgreSQL container.

Production components:

- Next.js frontend.
- FastAPI API service.
- Continuously running ticket worker.
- Supabase PostgreSQL, Auth and Storage.
- Gemini providers.

Provider concurrency limits are per-process.

Configure an appropriate combined provider budget when adding the worker.

## Architectural Constraints

- One logical AI support agent.
- No human support-agent role in the target architecture.
- Human administrators supervise exceptional cases.
- No unnecessary new infrastructure.
- No unrestricted LLM database access.
- No client-controlled authorization.
- No fabricated tool results or resolutions.
- No unauthorized financial actions.
- No premature implementation of future phases.
- No historical migration rewrites.
- Security checks must ship with the functionality they protect.

Follow docs/roadmap.md for implementation sequencing and AGENTS.md for engineering rules.
