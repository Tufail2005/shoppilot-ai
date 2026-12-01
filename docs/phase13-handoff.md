# Phase 13 Handoff

## Baseline

- Verified HEAD `c42ec0a25f548700dbd6f4e2b3d8dcf0ada22a60`, parent
  `177acb86d42ebd690aa13d6f7e320008fa95b1c0`, branch `main`, before Phase 13.
- Phase 12 evidence is unchanged: 1880 deterministic tests, 37 skips, 413
  security, 73 frontend unit, 19 host browser, 4 Docker browser, 23
  migrations, 14/14 public + 6/6 private RLS. The initial knowledge
  misclassification remains recorded in `remediation.md`. Manual Phase 12
  acceptance remains unconfirmed; provider processing and production
  financial activation stay disabled and no settlement writer exists.
- Part 1 adds the 24th migration, `20261201090000_phase_13_escalation_review.sql`.
- Part 2 adds the 25th, `20261201120000_phase_13_human_decisions.sql`.
- Part 3 adds no migration, endpoint, graph, runtime code or grant. It is a
  continuation-boundary checkpoint: focused regression tests plus the Part 3
  sections of the four Phase 13 documents.
- Part 4 adds the 26th, `20261201150000_phase_13_human_handoff.sql`, plus the
  administrator handoff endpoints, restricted worker scope and resolution gate.

## What Part 1 implements

Part 1 added read-only administrator review and a bounded queue.

- `superseded` added to `public.escalation_status`; `resolved` retained as a
  legacy read-only value.
- `escalations_admin_queue` index: `(status, created_at desc, id)` for
  ticket-linked rows.
- Two `SECURITY DEFINER` SQL functions in `shoppilot_ticket`, owned by
  `postgres`, `search_path=""`, execute granted only to `shoppilot_api`:
  - `escalation_review_facts(uuid) returns jsonb` — one whitelisted
    projection per escalation (ticket, order, job, refund decision, linked
    AI reply, validated proposal fields, activation flag).
  - `admin_escalation_queue(text, text, integer, integer) returns jsonb` —
    validated, bounded page plus `total` in one statement.
- `shoppilot_api` still holds **no** privilege on `public.escalations` and no
  privilege on any `shoppilot_ticket` table. Raw `proposed_action`, claim
  tokens, payment/ledger/source references and model output never leave SQL.

## Endpoints

| Endpoint | Contract |
|---|---|
| `GET /admin/escalations` | `status` (default `pending`) and `type` are closed `Literal` sets (422 otherwise); `limit` 1–50 (default 20); `offset` 0–100,000. Ticket-linked rows only, `ORDER BY created_at DESC, id ASC`, envelope `{items,total,limit,offset}`. |
| `GET /admin/escalations/{id}` | Any scope (ticket or legacy conversation). Validated projection only; linked AI reply only, never the thread or internal messages. |

Both require `require_role("admin")`: JWT `sub` identity, profile role read
per request, and the role is re-read again inside the read transaction so a
committed demotion fails closed. Anonymous → 401, customer/non-admin/missing
profile → 403, unknown or foreign id → sanitized 404, malformed UUID → 422.
`Cache-Control: no-store`. Neither endpoint takes a row lock; each endpoint
issues one projection statement, so its page and `total` share a snapshot.

## Actionability (closed, read-only)

`review.state ∈ {actionable, stale, invalid, terminal, legacy}`.
`actions` is `[]` except for actionable rows:

| Type | Actions |
|---|---|
| `refund_decision` | `approve`, `reject` |
| `fulfillment_review` | `acknowledge` |
| `verify_facts`, `support_remedy` | `reject` |
| conversation-linked legacy | none |

`actions` is a potential-review vocabulary, never a financial authorization.
`financial_execution_available` is true only for actionable `refund_decision`
rows with the synthetic activation gate enabled; it never implies settlement.

Rules verified against Phase 12 storage:

- `legacy`: `ticket_id` is null. Readable, never in the queue, never
  decidable.
- `terminal`: `approved | rejected | acknowledged | superseded | resolved`.
- `invalid`: proposal is not a JSON object, exceeds 8 KiB, its
  `required_decision` disagrees with `type`, its `order_id` is malformed or
  differs from the verified ticket order, or a financial escalation's linked
  decision does not belong to the same ticket/job/order, is not `USD`,
  `not_settled`, `calculated_amount > 0`, and consistent with its
  disposition (pending review reserves `0.00`; internally approved reserves
  the calculated amount).
- `stale`: ticket assignment is not `ai`, ticket status is not `escalated`,
  linked job is not `succeeded`/`escalated`, or the job is not the ticket's
  latest generation. Gate-off removes `approve`; rejection and acknowledgement
  can still be authorized.
- `actionable`: all of the above holds.

Because `resolved_by` is `ON DELETE SET NULL` and legacy `resolved` rows
predate Phase 13, no permanent not-null decision constraint is added.

## Part 2 decision and receipt contract

`POST /admin/escalations/{id}/approve`, `/reject` and `/acknowledge` are
administrator-only, `Cache-Control: no-store`. Each requires a UUID
`client_request_id` and a lowercase 64-hex `expected_fingerprint`; reject
also requires `reason`. Internal reasons are 3–500 Unicode code points
after trimming and collapsing ASCII whitespace, identically in API and SQL.
The body cannot supply actors, amounts or authorization overrides. The API
binds the actor to the verified JWT subject. SQL rechecks that the supplied
UUID is an active administrator under locks; arbitrary SQL as `shoppilot_api`
does not prove JWT identity.

Pending proposals become `approved`, `rejected` or `acknowledged`. Only
`refund_decision` can be approved. Rejection closes the reviewed proposal
only; `verify_facts` and `support_remedy` write no financial or fact record.
`fulfillment_review` acknowledges the existing internal approval without
modifying it. Resolution timestamps are required on new decisions; actor
attribution is verified at mutation time. `resolved_by ON DELETE SET NULL`
and legacy `resolved` both remain compatible. Historical validation of the
new `NOT VALID` shape constraint belongs to Part 6.

One commit publishes the receipt, escalation, applicable refund transition,
one fixed customer-visible administrator message, and the audit set:
`escalation.approved` plus `refund.reserved`, `escalation.rejected`, or
`escalation.acknowledged`. The ticket stays escalated and no job is created.
The private receipt holds the historical actor UUID and role, scope, action,
timestamps, fingerprints, private reason, input/output digests, message ID
and prior/result financial state. Its scope is linked by foreign keys, and
an insert trigger verifies the resulting financial snapshot. Historical
responses come from the receipt. Identical normalized requests replay after
current admin reauthorization; conflicting reuse is 409. Lost commit
acknowledgement closes the suspect connection and reconciles the exact
receipt on a fresh checkout; an unprovable commit is 503. No financial write
is retried by the service.

## Fingerprint and financial checks

SQL owns `phase13.v2`. Both detail and mutation consume the same SHA-256
function, with fixed JSON positions, explicit nulls and exact two-place USD
strings. It binds the full proposal, ticket owner/scope/assignment, current
job and latest generation, linked decision and confirmation, policy and facts
revision, order state and gate. The owner and private evidence are hashed,
not exposed by the API. Older `phase13.v1` fingerprints require a reload.
Equality is a concurrency check. Approval independently verifies the
committed whole-order customer confirmation and re-evaluates current
structured policy, eligibility, revision, reconciliation, and available
balance under the order lock. The exact reviewed synthetic amount is the
only amount that can be reserved; currency is not client-controlled.
The existing decision row is updated with `human_approved` or
`human_rejected`. `settlement` stays `not_settled`.

## Lock hierarchy

```text
transaction advisory lock (actor UUID + client_request_id; decision only)
→ auth users (UUID order) → profiles (UUID order)
→ synthetic activation (shared table lock and singleton row)
→ order → ticket → job → escalation → refund decision / evidence
```

The receipt replay function only needs administrator identity locks.
`lock_scope` takes the activation lock before the order for worker
completion; owner fact import and policy publication also take it first.
The owner's singleton insert/update/delete conflicts with the shared table
lock, including when the row is absent. Use singleton deletion to disable
finance; a database-comment change is provisioning and must follow
deactivation. Trusted writers use the order lock for reservation accounting.
The HTTP transaction uses READ COMMITTED, a 3s statement timeout and a 1s
lock timeout. Locking does not span provider calls.

## Exact privileges

| Role | Delta |
|---|---|
| `shoppilot_api` | Part 1 `EXECUTE` on `escalation_review_facts(uuid)` and `admin_escalation_queue(text,text,integer,integer)` retained. Part 2 adds `decide_escalation(uuid,uuid,text,text,uuid,text)` and `admin_escalation_decision(uuid,uuid,text,text,uuid,text)` only. **No** table privilege on `escalations` or `shoppilot_ticket`. |
| `shoppilot_ticket_worker` | none (explicitly revoked) |
| `anon`, `authenticated`, `service_role`, `PUBLIC` | none (explicitly revoked) |

No client-role grant and no new RLS policy: `escalations` and
`shoppilot_ticket.escalation_decisions` have RLS with zero policies. The role matrix in
`tests/test_api_role_privileges.py` still expects zero privileges there.

## Part 3 continuation boundary

Part 3 adds no runtime. The supported automated continuation set is empty, so
no job, generation, endpoint, graph, migration or database grant is added.

| Decision | Remaining permitted work | Blocked reason |
|---|---|---|
| `refund_decision` approved | none | `financial_settlement_unavailable`: the reservation is authoritative and `settlement` is constrained to `not_settled`; no settlement writer exists. |
| `refund_decision` rejected | none | human rejection is terminal for the synthetic path; unchanged facts would re-derive the same proposal and escalate again. |
| `fulfillment_review` acknowledged | none | acknowledgement is not fulfilment; no fulfilment or settlement capability exists. |
| `verify_facts` rejected | none | no facts were verified; rerunning reproduces the same missing evidence. |
| `support_remedy` rejected | none | no replacement, exchange, cancellation or remedy operation exists. |
| proposal superseded | none in Part 3 | supersession is not authorization to investigate again. |
| legacy conversation escalation | none | read-only and non-continuable. |

The Part 2 customer-visible administrator message stays the authoritative
published outcome; tickets stay `escalated` because no business operation
completed. Ticket status alone does not say whether human review is pending:
the escalation outcome does.

Verified behaviourally on disposable PostgreSQL: decisions create no job,
generation, escalation, customer message or job audit; every
`schedule_existing` operation refuses a decided ticket, including after an
operator forces `escalated -> open`; replay confirms the receipt without
another write; the worker cannot read receipts or call
`decide_escalation`/`admin_escalation_decision`/`supersede_stale_escalation`
and the API role cannot read either escalation table or call the supersession
helper; a second reservation, a settlement change and receipt mutation remain
impossible. Receipt immutability rests on privilege and RLS (zero policies),
not on a mutation trigger.

Native LangGraph `interrupt`/`Command(resume=...)` is not implemented. It can
resume deterministic nodes, but no supported operation remains, PostgreSQL
already holds the durable decision and recovery record, extra checkpoint state
would duplicate that authority, and worker authorization and the financial
boundary would need new integration. The roadmap records this deviation.

`supersede_stale_escalation(uuid)` stays owner-only with no caller. Part 4 must
provide an independently authorized scheduling transaction; see the
prerequisites below.

## Part 4 human handoff contract

Part 4 adds one migration and four administrator routes:

| Route | Purpose |
|---|---|
| `GET /admin/tickets/{id}/handoff-state` | Typed `no-store` projection plus canonical expected-state marker. |
| `POST /admin/tickets/{id}/takeover` | Locked takeover of an AI ticket by the current administrator. |
| `POST /admin/tickets/{id}/messages` | Customer-visible reply or internal note; may bind one clarification. |
| `POST /admin/tickets/{id}/return-to-ai` | Nonfinancial successor with exact bound customer input. |

Every route uses `require_role("admin")` (JWT subject, role re-read per
request), rejects client-supplied actor/assignee fields, and returns
`Cache-Control: no-store`.

`handoff-state` exposes only validated fields: status and assignment, the
assigned administrator, actual processing state, latest generation and outcome,
pending review state derived from the escalation row (not from `status` alone),
latest decision outcome, reply/clarification eligibility, takeover eligibility,
return eligibility with a closed blocked reason, available actions and the
expected-state marker. The marker is one canonical SHA-256 over ticket identity,
status, priority, assignment, latest generation/opening/completion, active job
presence, pending proposals, the newest customer input and open financial
dispositions. It binds every input the mutations check, so any material change
invalidates it. Comparing it is a concurrency check, never authorization.

Takeover, in one `READ COMMITTED` transaction under the lock protocol below:
authorize, validate the
marker, refuse `already_owned`/`owned_by_other`/`ineligible_state`, decide every
pending proposal against the original locked state, refuse the whole takeover
while one is still valid, supersede only structurally stale proposals through
the private helper, move `escalated`/`waiting_customer` through `open` to
`in_progress`, acquire advisory lock `695` explicitly, set `admin` ownership,
let the Phase 12 guard cancel queued/running AI work with
`failure_code='ticket_changed'`, insert the immutable receipt and the
`ticket.taken_over` audit. No database lock spans provider work, and a valid
pre-takeover AI outcome is preserved.

`/messages` requires the assigned administrator and an eligible state
(`open`, `in_progress`, `waiting_customer`). The body is trimmed, bounded to
3200 bytes of plain text and hashed together with visibility and
`request_reply` for idempotency. Sender id and role are server-derived.
Internal notes cannot request a reply and never enter customer pages, counts,
summaries, chat context, worker input or RAG; they remain internal after a
return to AI. `request_reply` on a customer-visible message stores the exact
message in `tickets.human_clarification_id`, moves the ticket to
`waiting_customer`, and refuses while a clarification is already pending. Any
non-`waiting_customer` status clears the binding. Same-transaction audit:
`ticket.admin_replied` or `ticket.internal_note_added`.

A customer reply is accepted only on a human-owned `waiting_customer` ticket
whose bound clarification is the exact message supplied. It must be the
customer's own ticket, is content-addressed by `client_message_id`, writes one
customer message, no AI job, moves `waiting_customer -> open` and clears the
binding in the same transaction, and audits `ticket.customer_replied`.
`confirm_refund` and order selection are refused in human mode; the AI
clarification round limit and financial confirmation path are unchanged for
AI-owned tickets.

PATCH now reads assignment under the ticket row lock: a human-owned ticket may
be changed only by its assigned administrator, cannot target
`escalated`/`waiting_customer`, and cannot change away from `escalated`.
`resolved` is gated by `ticket_resolution_block`, which returns, in order,
`not_found`, `review_pending`, `financial_review_pending`, `refund_unsettled`,
`remedy_outstanding`, `fulfillment_outstanding`; only verified linked records
count, and an unprovable remedy fails closed. There is no settlement,
fulfilment, replacement or cancellation writer, so such tickets cannot be
resolved. Priority-only and no-op semantics are unchanged.

`/return-to-ai` requires current human ownership, `open`/`in_progress`, a
terminal latest predecessor, no active job, no still-valid pending proposal, no
pending financial review, and an exact committed customer-visible message from
the current customer that is newer than the predecessor's completion and is
still the newest eligible input. A newer message returns `stale_input`; it is
never substituted. A malformed or older message returns `invalid_input` or
`no_new_input`. Tickets never AI-processed return `no_predecessor`; resolved or
closed tickets are not directly returnable; decision receipts never authorize
execution. One transaction inserts the receipt, sets `ai` assignment with a null
administrator, applies the lifecycle, inserts one `return_to_ai` successor with
`work_scope='nonfinancial'`, `return_input_id`, and a `return_to_ai` source, then
audits `ticket.returned_to_ai` and `ticket_job.queued`. Replay and concurrency
produce one job; failure rolls everything back.

The worker and publication boundary enforce the restricted scope in trusted
SQL: a `nonfinancial` job gets `null` from `read_return_facts`, and `complete`
never evaluates a financial route or publishes a financial outcome, escalating
instead with `reason='nonfinancial_scope'`. `load_context` reads the exact
bound `return_input_id`, never the latest message. Work scope inherits
monotonically on every successor path (`reply`, `recovery`, `reopen`,
`return_to_ai`): the successor keeps the more restrictive of requested and
predecessor scope, persisted scope is immutable, and an unknown or cross-ticket
predecessor is rejected. A `pending_review` refund decision that blocks a
return is preserved unchanged. If the escalation is obsolete, it may no
longer be decidable; the ticket remains blocked and there is no reconciliation
or release operation.

Receipts live in `shoppilot_ticket.ticket_operations` with RLS, zero policies,
and no runtime table grant. Rows record the historical actor and role snapshot,
operation, request key, canonical request digest, the marker that was checked,
the committed result and same-ticket-linked message/job references, and are
append-only (no UPDATE/DELETE privilege). Identical normalized requests replay
the stored result; the same key with a different body is `409`; the same key
serializes across tickets through the Part 2 advisory-lock pattern. Historical
replay after a state change still requires a current administrator. A lost
commit acknowledgement closes the connection and reconciles the exact digest
and receipt in a fresh authorized transaction; success requires proof, and an
unprovable outcome is a sanitized `503` without a retry.

Effective lock protocol (from the function bodies):

| Operation | Lock order |
|---|---|
| Decision | `phase13.decision:` actor + request UUID advisory key → ordered Auth users → ordered profiles → activation → linked order → ticket → job → escalation → refund/evidence. |
| Takeover / return | `phase13.handoff:` actor + request UUID advisory key → same identities → activation and order when linked → ticket → applicable job/escalation and refund locks → two-argument assignment lock `695` immediately before assignment update. |
| Administrator message | Handoff request key → identities → ticket. It writes no finance or assignment. |
| Worker publication | Ticket owner identity fence → activation and order for order/financial routes → ticket → current job claim → applicable evidence and publication writes. |
| Demotion | Profile update lock → `695`; the assignment check takes no ticket row lock. |

The prefixes are different logical domains in PostgreSQL's one-argument
64-bit advisory key space. `695` uses the separate two-argument space and is
reentrant with the assignment trigger. The supersession helper reacquires
its callers' identities/order/ticket before job and escalation locks; it is
not called by ticket-first `schedule_existing`. Preliminary unlocked reads
are revalidated. No database lock spans provider calls.

| Role | Part 4 delta |
|---|---|
| `shoppilot_api` | `EXECUTE` on `admin_ticket_handoff_state(uuid,uuid)`, `admin_takeover(uuid,uuid,uuid,text,text)`, `admin_ticket_message(uuid,uuid,uuid,text,text,text,boolean)`, `admin_return_to_ai(uuid,uuid,uuid,text,text,text,uuid)`, `admin_ticket_operation(uuid,uuid,text,uuid,text,text,text,boolean,text,text,text,uuid)` and `ticket_resolution_block(uuid)`; the replaced `submit_reply` keeps its grant. No table privilege on `shoppilot_ticket` and none on `escalations`. |
| `shoppilot_ticket_worker` | Keeps `load_context`, `read_return_facts` and `complete` only; no receipt, decision, supersession or handoff authority. |
| `anon`, `authenticated`, `service_role`, `PUBLIC` | none on the new functions or the receipt table. |

Known limitations: administrator-to-administrator transfer is deferred, so a
ticket owned by an administrator who becomes unavailable cannot be reassigned
by another administrator; the existing demotion guard refuses to demote an
administrator with assigned tickets. Return to AI is nonfinancial only. A
pending financial review blocks return even when its proposal is stale and
can no longer be decided. There is no reconciliation, reservation release,
settlement, fulfilment, cancellation or replacement writer, no native LangGraph
resume, and no production financial activation.

## Changed files

New: migration above, `app/schemas/escalations.py`,
`app/repositories/escalations.py`, `app/services/escalations.py`,
`app/routers/admin_escalations.py`,
`tests/test_phase_13_escalation_review.py`, this document.

Modified: `app/main.py` (router include),
`tests/test_phase_12_queue.py` (exact `api_functions` allowlist),
`tests/prepare_phase610_stack.py` (`before/after-phase13` populated upgrade,
`check_phase13_schema`, fresh-replay check),
`tests/Invoke-Phase610Tests.ps1` (Phase 12/13 migration split, security list),
`docs/architecture.md`, `docs/roadmap.md`, `docs/remediation.md`.

Part 2 changes the same escalation app modules, the focused test runner and
schema/privilege checks; adds migration 25 and
`services/api/tests/test_phase_13_human_decisions.py`; updates the four Phase 13
documents. `app/main.py` and migration 24 remain as implemented by Part 1.

Part 3 adds only `services/api/tests/test_phase_13_continuation.py`, one entry
in the runner's security/focused list (`tests/Invoke-Phase610Tests.ps1`), and
the Part 3 sections of `docs/architecture.md`, `docs/roadmap.md`,
`docs/remediation.md` and this document. No app module, migration, schema check
or privilege allowlist changes.

Part 4 adds migration 26, `app/schemas/ticket_handoff.py`,
`app/repositories/ticket_handoff.py`, `app/services/ticket_handoff.py`,
`app/routers/admin_tickets.py` and `services/api/tests/test_phase_13_handoff.py`.
It modifies `app/main.py` (router include), `app/services/tickets.py` (PATCH
ownership, lifecycle and resolution gates), `app/services/ticket_graph.py`
(worker skips financial facts for a restricted job),
`tests/prepare_phase610_stack.py` (private inventory, handoff schema/ACL check,
populated 25-to-26 upgrade), `tests/test_phase_12_queue.py` (exact API function
allowlist), `tests/test_phase_6_9_6_ticket_lifecycle.py` (refused PATCH pairs)
and `tests/Invoke-Phase610Tests.ps1`. It also updates the four Phase 13
documents.

## Actual verification

Part 4, disposable PostgreSQL:

- `tests/test_phase_13_handoff.py`: 51 passed, 0 failed. The clean check after
  the run returned audit rows 2, 14/14 public and 8/8 private tables under RLS,
  and no job residue.
- `tests/test_phase_6_9_6_ticket_lifecycle.py`: 41 passed when run with the
  Part 4 PATCH detail contract; the full run below covers it with every other
  suite.
- Full `-Mode Verify`: 2004 passed, 37 opt-in skips, 0 failed, then 537
  security-focused tests passed. The populated 25-to-26 upgrade preserved the
  legacy job and backfilled `standard` scope; the clean check again returned
  audit rows 2, 14/14 public and 8/8 private tables under RLS, with no job
  residue.
- Admin authorization: 401 without a token, 403 for a non-admin, 404 for an
  unknown ticket, 403 for a second administrator on a human-owned ticket.
  `handoff-state` is `no-store`, hides raw proposals/evidence/claim tokens, and
  exposes no private escalation record to the customer APIs.
- Takeover: refused for `already_owned`, `owned_by_other`, ineligible states,
  a still-valid pending proposal and a stale marker; superseded only a
  structurally stale proposal; cancelled active AI work through the Phase 12
  guard; preserved a valid pre-takeover outcome; wrote one receipt and audit;
  replayed the receipt without a second write; returned 409 for a different
  body under the same key. `standard+nonfinancial` inherited `nonfinancial`.
- Messages: customer-visible and internal visibility were distinct; internal
  notes never entered customer pages/counts/summaries/chat context/worker
  input/RAG and stayed internal after return to AI; `request_reply` bound the
  exact clarification, a second request returned `clarification_pending`, an
  internal note could not request a reply, and the body was normalized and
  bounded. Same key with different content was 409; the audit was written in
  the same transaction.
- Human customer reply: answered only the currently bound clarification, wrote
  one customer message and no AI job, moved `waiting_customer -> open`, and
  refused `confirm_refund` and order selection. A reply by a non-owner was 404;
  a concurrent ownership transfer could not accept the stale target.
- Return to AI: queued one `return_to_ai` job with
  `work_scope='nonfinancial'` and the exact bound input; refused
  `no_new_input`, `stale_input` (newer message not substituted), `invalid_input`,
  a cross-ticket message, `no_predecessor`, an active job, a pending financial
  review (the `pending_review` refund decision stayed unchanged), and exposed
  the closed blocked reason through `handoff-state`. A concurrent human reply
  and return produced one outcome; every failure rolled back fully.
- Resolution: `resolved` was refused with `review_pending`,
  `financial_review_pending`, `refund_unsettled` and an outstanding remedy or
  fulfilment review; a resolvable nonfinancial ticket still resolved; a
  terminal `closed` ticket stayed closed. PATCH refused `escalated` and
  `waiting_customer` targets, refused any change from `escalated`, refused a
  non-owner, and preserved priority-only and no-op semantics. Real PostgreSQL
  lock waits were observed for the PATCH ownership race and the 695/demotion
  race.
- Work scope: all four combinations were exercised on real PostgreSQL
  (`standard+standard -> standard`, `standard+nonfinancial -> nonfinancial`,
  `nonfinancial+standard -> nonfinancial`,
  `nonfinancial+nonfinancial -> nonfinancial`) through `reply`, `recovery`,
  `reopen` and `return_to_ai`; persisted scope could not be changed and a
  cross-ticket predecessor was rejected. A nonfinancial job got `null` from
  `read_return_facts` and `complete` published a nonfinancial escalation.
- Receipts: default-deny with zero RLS policies and no runtime table grant;
  UPDATE/DELETE failed; a same-key request serialized across tickets; replay
  after a state change still required a current administrator and returned the
  stored result; a lost commit acknowledgement reconciled the exact digest and
  receipt without a second write, and an unprovable outcome returned a
  sanitized 503.
- Fresh replay: all 26 migration versions applied, both claim constraints
  checked, 14/14 public and 8/8 private tables under RLS, zero audit residue and
  no client schema access. Effective `shoppilot_api`/worker ACLs match the
  table above; the worker still cannot read a receipt, decide or supersede.

Part 3, disposable PostgreSQL:

- 121 passed, 0 failed across `test_phase_13_continuation.py` (9 tests),
  `test_phase_13_human_decisions.py`, `test_phase_13_escalation_review.py`,
  `test_api_role_privileges.py`, `test_api_authorization_jwt.py`,
  `test_phase_12_queue.py` and `test_phase_12_financial_facts.py`.
- Approved, rejected and acknowledged refunds, rejected `verify_facts` and
  `support_remedy`, a concurrent approval race and a legacy escalation all
  produced no job, generation, escalation row, customer message or
  `ticket_job.queued` audit. The ticket stayed `escalated` with `ai`
  assignment. Receipt replay returned the committed row and added nothing.
- Every existing scheduling operation (`historical`, `recovery`, `reopen`) was
  probed for real, not dry-run, on each decided ticket and also after forcing
  `escalated -> open`: none returned `scheduled` and job state was unchanged.
  `recovery` requires a prior `failed` outcome and `reopen` requires a `resolved`
  outcome plus administrator audit, neither of which a decision produces.
  No forced-open reprocessing loophole was found. Every probe was the existing
  owner-only function; Part 3 added no scheduling writer.
- Settlement change, a second reservation and receipt mutation were rejected
  by constraint or privilege. Receipt rows remained byte-identical after
  replay and after acknowledgement.
- The worker received `InsufficientPrivilege` for both escalation tables, all
  four review/decision routines and supersession; `shoppilot_api` received it
  for both tables and supersession, while retaining its two Part 1
  projections and two Part 2 decision routines. Supersession `EXECUTE` resolves
  to `postgres` only.
- `POST /admin/escalations/{id}/continue` returned 404; no continuation route
  exists. Populated migration 24-to-25 preserved the escalation, ticket, job
  and reservation; the fresh replay below confirms the unchanged inventory.
- Fresh replay applied all 25 migration versions and checked both claim
  constraints, with 14/14 public and 7/7 private tables under RLS, zero audit
  residue and no client schema access. The migration inventory is unchanged
  from Part 2 because Part 3 adds no migration.

Part 2, disposable PostgreSQL:

- 112 passed, 0 failed across human decisions, Part 1 review, API privileges,
  JWT authorization, Phase 12 queue, and Phase 12 finance.
- Receipts bind the real GoTrue `sub`: a valid local admin token recorded its
  own UUID, a garbage token was 401, and an administrator-lookup database
  failure returned a sanitized `no-store` 503 without touching a decision.
- Observed PostgreSQL lock waits during admin demotion, fact import, and
  gate disablement in both reservation orderings for both human and worker.
  Concurrent identical requests replayed one receipt; a conflicting body
  or escalation ID sharing the key returned a conflict. Competing approvals
  left one reservation. Injected audit and pre-commit failures rolled back;
  lost commit acknowledgement reconciled, and failed reconciliation
  returned 503 without another write.
- Fresh replay applied all 25 migrations with 14/14 public and 7/7 private
  tables under RLS. Populated migration 24-to-25 preserved the existing
  escalation, ticket, job and reservation; cleanup returned to two audit
  rows with no receipt or job residue. The runner observed PostgreSQL reject
  uncommitted enum use; migration 25 first uses the new status after commit.

Part 1, disposable PostgreSQL:

- 73 passed / 0 failed: `test_phase_13_escalation_review.py`,
  `test_api_role_privileges.py`, `test_api_authorization_jwt.py`,
  `test_phase_12_queue.py`, `test_phase_12_financial_facts.py`.
- Clean check after tests: audit rows 2, RLS 14/14 public, 6/6 private, no
  job residue.
- Populated Phase 12 upgrade: an existing ticket/job/`verify_facts`
  escalation row was preserved across the 23→24 migration and read back
  through the new projection; the Phase 13 fixture was then removed.
- Fresh replay applies all 24 migrations and verifies the enum value, the
  queue index, the two function ACLs and the absent `escalations` table
  privilege.
- No live Gemini, no browser suite, no full-suite rerun (Part 6 owns the full
  matrix). The development database was not migrated, reset or mutated; no
  Git staging/commit/push occurred.

## Remaining limitations and rollback

Part 4 prerequisites are recorded in the contract above: takeover requires an
explicit administrator action, a still-valid pending proposal must be decided
first, supersession stays private and only serves structurally stale proposals,
and the worker keeps zero receipt, decision and supersession authority. Still
open: administrator-to-administrator transfer, the
unavailable-administrator workaround, a `pending_review` refund that blocks
return until it is decided, and the absence of a settlement, fulfilment or
cancellation writer.

Data migrations remain installed when rolling back application code.
Authoritative decisions cannot be undone as a rollback mechanism.

## Parts 5–6

The administrator workspace is `/dashboard/escalations` and
`/dashboard/tickets`. The customer processing endpoint adds only the verified
human clarification ID and text. The 27th migration replaces
`shoppilot_ticket.processing_status(uuid,uuid)` in place: owner `postgres`,
`SECURITY DEFINER`, `search_path=""`, EXECUTE only to `postgres` and
`shoppilot_api`. No additional grant, schema, table, or RLS policy. Locked
administrator PATCH now refuses AI-owned resolution. The red regression
recorded a former `200` and resolved row; the targeted rerun returned the
expected `409` and preserved `in_progress`.

A Docker browser run caught an inherited login form submitting before React
hydration, which sent fixture fields via a native GET. The current form
uses POST and disables submission until hydration. The browser regression
checks the form with JavaScript disabled and switches accounts while a
decision retry is pending. The exact old bundle retains its historical form;
the disposable rollback exercises hydrated sign-in.

`escalations_decision_shape` remains `NOT VALID`. The populated replay retained
a conversation-linked legacy `resolved` record and a historical ticket-linked
`approved` fixture lacking resolution metadata. The latter was the one
deliberate historical violation. Fresh replay and the final disposable
inventory contained zero violations. That does not authorize validation on
another target. Preflight as owner, using the catalog predicate and a read-only
grouped inventory of rows where it is false. Nonexempt violations include a
pending row with a timestamp or actor, a nonpending row without a resolution
timestamp, and a superseded row with an actor. Do not fabricate or remove
history to validate it.

Receipt immutability is enforced by current runtime ACLs, zero-policy RLS, and
controlled inserts with relational lineage. There is no runtime receipt
UPDATE/DELETE or alternate receipt writer. The PostgreSQL owner remains trusted;
an immutability trigger would not constrain the owner and is not justified.
Account erasure and retention remain deferred. Provider-backed workers remain
disabled without independently approved quota.

Operational commands and the three manual acceptance workflows are in
[`services/api/README.md`](../services/api/README.md). Browser and release
checks only use marked disposable infrastructure. No Phase 14 work has started.

### Final automated verification

- Full `-Mode Verify`: 2024 passed, 40 opt-in skips, 0 failed; then 557
  security-focused tests passed. Fresh replay applied all 27 migrations with
  14/14 public and 8/8 private tables under RLS, the exact
  `processing_status(uuid,uuid)` owner, signature, search path and EXECUTE ACL
  (`postgres` and `shoppilot_api`), and no remaining
  `escalations_decision_shape` violations; the constraint stays `NOT VALID`.
  Populated upgrades preserved the legacy and deliberately malformed historical
  fixtures.
- Host browser: 21 passed (18 inherited, the Phase 12 clarification retry, the
  acknowledgement case, and the decision/handoff workflow including the plain
  customer-visible administrator reply, internal-note exclusion and the
  lost-response decision, takeover, clarification and return replays). Docker
  browser: 6 passed (3 authentication, Phase 12 clarification, acknowledgement
  and receipt replay). The intentional invalid-cookie test logs
  `AuthApiError: Refresh token is not valid` and passes.
- Frontend: 78 unit tests passed, ESLint 0 errors / 4 pre-existing warnings,
  `tsc --noEmit` and the production build passed.
- Final-tree Docker API (`-Mode DockerApi -PortOffset 2921 -Offline`): the
  frozen image ran with the restricted role and direct checkpoint connections,
  the archived image replayed an owned committed reply, and the exact Phase 10
  binary served Phase 11 history, feedback, fresh V2 retries and ticket replay.
  14/14 public and 8/8 private tables stayed under RLS; no schema access, job
  residue or disposable records remained.
- Exact rollback/reactivation: the disposable stack ran the populated
  27-migration schema; the exact baseline web and API were exported from
  `c42ec0a25f548700dbd6f4e2b3d8dcf0ada22a60`, installed with
  `npm ci --offline` and `uv sync --frozen --offline`, the Phase 12 worker
  stayed off, synthetic activation was disabled, and the old API ran only
  behind one guarded loopback ASGI ingress. Old web then old API authenticated,
  read owned data, replayed a committed chat exchange, sent a new chat turn,
  and created/replayed a ticket with one queued standard job. Ticket PATCH,
  both customer clarification POSTs and takeover returned the fixed `403`.
  Reactivation restored API then web; the old and new browser checks passed,
  decision/takeover/return receipts replayed without writes, bindings and the
  USD 50.00/50.01 reservations survived, and one `nonfinancial` generation
  recovered without a duplicate job. The Phase 12 chat writer compacts to the
  retained v2 head before each send, so the check requires the captured v2 head,
  not every earlier checkpoint, to survive.

### Controlled acceptance evidence

The first `Phase13Live` attempts stopped before provider calls because the
runner passed an invalid pytest argument and used the wrong pinned SDK retry
type. The first successful-call run classified the refund and order prompts
correctly, but two fixtures used wording outside the existing deterministic
publication contracts. Both safely escalated `verify_facts` with
`unsupported_or_incomplete`, one HTTP 200 and zero financial writes each
(1.321s and 1.129s respectively). The focused rerun used the already supported
whole-order and order-status requests. Neither the classifier nor its prompt
changed.

| Case | Observed route, persistence and boundary | Logical Gemini / HTTP | Seconds |
|---|---|---:|---:|
| Pending review, focused rerun | `refund_request` → `get_order`, `calculate_refund`; generation 1 saved a whole-order confirmation request. After the committed customer confirmation, standard generation 2 saved the USD 50.01 review message and pending `refund_decision`; AI-owned/escalated, reservation 0, `not_settled`, no human receipt. | 2 / 2 (200) | 1.740 + 0.964 |
| Takeover fence | `missing`; no tool calls. At the publication barrier, administrator takeover committed one receipt; generation 1 was cancelled `ticket_changed`. The stale completion published no message, escalation or financial row. Administrator-owned/in progress. | 1 / 1 (200) | 0.966 |
| Human return, focused rerun | `order` → `get_order`; exact committed clarification reply bound to generation 2, `nonfinancial`, one operation receipt. Persisted delivered status; AI-owned/resolved, no escalation or financial row. | 1 / 1 (200) | 0.965 |
| Restricted finance, deterministic | Fixture classifier chose `refund_request`; `get_order` was the only tool. Generation 2 (`nonfinancial`) persisted a `verify_facts` review with `nonfinancial_scope` and “No refund was issued.” One operation receipt, no financial facts or write, AI-owned/escalated. | 0 / 0 | 0.160 |

The follow-up run did not repeat passing provider scenarios or rely on Gemini
for a reservation arithmetic test. No rate limit was observed. Manual
release acceptance remains pending; Phase 12 manual acceptance is unconfirmed.

### Acceptance coverage map

Cross-operation concurrency uses real PostgreSQL waiters with a 12s statement
timeout, and each `_observe_wait` assertion requires an ungranted lock in
`pg_locks` that names the leader as a blocker, so a timeout alone cannot pass.

| Required race | Test (2 x ordering where parametrized) | Result |
|---|---|---|
| Decision vs takeover | `test_decision_and_takeover_share_rows_but_not_request_keys` | 2 passed |
| Decision vs return to AI | `test_decision_and_return_serialize_on_shared_order` | 2 passed |
| Shared-order contention | same test; decision takes the order row, return takes the job/order rows | 2 passed |
| Same key across tickets | `test_same_family_key_waits_on_advisory_lock_before_ticket_rows[decision/handoff]` | 2 passed |
| Same request UUID across families | `test_decision_and_takeover_share_rows_but_not_request_keys` injects one UUID into both families; state, not the key, decides the second result | 2 passed |
| Demotion vs takeover/return | `test_assignment_mutations_serialize_with_demotion[operation/demotion_first]` | 4 passed |
| Worker completion vs takeover | `test_worker_publication_fences_against_takeover` | 2 passed |
| Financial gate disablement | `test_gate_disablement_is_ordered_with_reservation` | 2 passed |
| Multiple-proposal supersession and rollback | `test_takeover_supersedes_only_structurally_stale_proposals`, `test_takeover_rolls_back_early_supersession_if_later_review_blocks` | 2 passed |

The 13 barrier cases are in `services/api/tests/test_phase_13_cross_operation.py`;
gate disablement is in `test_phase_13_human_decisions.py`. All ran in the 2024
deterministic pass.

Frontend coverage in `apps/web/e2e/phase13.spec.ts`:

- Administrator list, detail, pagination, filters and terminal states, plus
  approval and rejection with real receipts and lost-response replay.
- Acknowledgement of a fulfillment review, including the explicit
  “does not approve a new refund” copy.
- Takeover, same-origin second-administrator denial, plain customer-visible
  reply, internal note, explicit clarification, the customer's bound reply,
  the absence of an AI successor during human ownership, and the nonfinancial
  return with its own replayed receipt.
- Account switch while a decision retry is pending, and the pre-hydration login
  form check with JavaScript disabled.
- `apps/web/e2e/phase13-rollback.spec.ts` covers the exact old/new visibility
  boundary.

The first focused browser rerun failed because `?messages=20` is an offset, not
a page size, so that page intentionally lists no messages; the second asserted
the reply while still on the admin-only notice. Both were test-harness mistakes,
not product defects. The corrected run passed 21, including the new
customer-visible reply and the runner's exact message/operation assertions.

## Reviewed cumulative Git checkpoint

These literal paths include the original 27-path uncommitted baseline and
the Parts 5–6 changes. The tracked `apps/web/app/scratch-onerror/page.tsx`
already exists in Phase 12 and is outside this checkpoint. Do not stage
environment files, caches, build products, disposable logs, or test output.
Run from the repository root only after reviewing the release evidence.

```powershell
$expectedHead = 'c42ec0a25f548700dbd6f4e2b3d8dcf0ada22a60'
$allowlist = @'
apps/web/README.md
apps/web/app/components/home/navbar.tsx
apps/web/app/dashboard/escalations/[id]/decision.tsx
apps/web/app/dashboard/escalations/[id]/page.tsx
apps/web/app/dashboard/escalations/page.tsx
apps/web/app/dashboard/layout.tsx
apps/web/app/dashboard/loading.tsx
apps/web/app/dashboard/notice.tsx
apps/web/app/dashboard/page.tsx
apps/web/app/dashboard/tickets/[id]/page.tsx
apps/web/app/dashboard/tickets/[id]/ticket-actions.tsx
apps/web/app/dashboard/tickets/loading.tsx
apps/web/app/dashboard/tickets/page.tsx
apps/web/app/dashboard/tickets/ticket-view.tsx
apps/web/app/login/login-form.tsx
apps/web/app/tickets/[id]/page.tsx
apps/web/app/tickets/[id]/ticket-processing.tsx
apps/web/app/tickets/[id]/ticket-reply.ts
apps/web/e2e/phase13-rollback.spec.ts
apps/web/e2e/phase13.spec.ts
apps/web/lib/admin-escalations.ts
apps/web/lib/admin-mutation.ts
apps/web/lib/admin-session.ts
apps/web/lib/admin-support.test.ts
apps/web/lib/admin-support.ts
apps/web/lib/admin-tickets.ts
apps/web/lib/api.ts
apps/web/lib/commerce.ts
apps/web/lib/customer-session.ts
apps/web/lib/login-redirect.test.ts
apps/web/lib/login-redirect.ts
docs/architecture.md
docs/phase13-handoff.md
docs/remediation.md
docs/roadmap.md
services/api/README.md
services/api/app/main.py
services/api/app/repositories/escalations.py
services/api/app/repositories/ticket_handoff.py
services/api/app/routers/admin_escalations.py
services/api/app/routers/admin_tickets.py
services/api/app/schemas/escalations.py
services/api/app/schemas/ticket_handoff.py
services/api/app/schemas/tickets.py
services/api/app/services/escalations.py
services/api/app/services/ticket_context.py
services/api/app/services/ticket_graph.py
services/api/app/services/ticket_handoff.py
services/api/app/services/tickets.py
services/api/tests/Invoke-Phase610Tests.ps1
services/api/tests/phase13_rollback.py
services/api/tests/prepare_phase610_stack.py
services/api/tests/run_phase8_browser.py
services/api/tests/security_support.py
services/api/tests/test_phase_12_financial_facts.py
services/api/tests/test_phase_12_queue.py
services/api/tests/test_phase_13_continuation.py
services/api/tests/test_phase_13_cross_operation.py
services/api/tests/test_phase_13_escalation_review.py
services/api/tests/test_phase_13_handoff.py
services/api/tests/test_phase_13_human_decisions.py
services/api/tests/test_phase_13_live.py
services/api/tests/test_phase_6_9_6_ticket_lifecycle.py
supabase/migrations/20261201090000_phase_13_escalation_review.sql
supabase/migrations/20261201120000_phase_13_human_decisions.sql
supabase/migrations/20261201150000_phase_13_human_handoff.sql
supabase/migrations/20261201180000_phase_13_customer_clarification.sql
'@ -split '\r?\n'

$head = git rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $head -ne $expectedHead) { throw 'Unexpected Phase 13 baseline.' }
$stagedBefore = @(git diff --cached --name-only)
if ($LASTEXITCODE -ne 0 -or $stagedBefore.Count) { throw 'Expected an empty index before staging.' }
$tracked = @(git diff --name-only HEAD)
if ($LASTEXITCODE -ne 0) { throw 'Could not read tracked changes.' }
$untracked = @(git ls-files --others --exclude-standard)
if ($LASTEXITCODE -ne 0) { throw 'Could not read untracked paths.' }
$actual = $tracked + $untracked
if (Compare-Object $allowlist $actual -CaseSensitive) { throw 'Review unexpected or missing paths.' }
$literal = $allowlist | ForEach-Object { ":(literal)$_" }
git add --dry-run -- $literal
if ($LASTEXITCODE -ne 0) { throw 'Dry-run staging failed.' }
```

After reviewing the dry run, continue in the same PowerShell session:

```powershell
git add -- $literal
if ($LASTEXITCODE -ne 0) { throw 'Staging failed.' }
$staged = @(git diff --cached --name-only)
if ($LASTEXITCODE -ne 0) { throw 'Could not read staged paths.' }
if (Compare-Object $allowlist $staged -CaseSensitive) { throw 'Staged paths differ from the allowlist.' }
git --no-pager diff --cached --stat
if ($LASTEXITCODE -ne 0) { throw 'Could not list the staged diff.' }
git --no-pager diff --cached
if ($LASTEXITCODE -ne 0) { throw 'Could not review the staged diff.' }
git diff --cached --check
if ($LASTEXITCODE -ne 0) { throw 'Staged whitespace check failed.' }
```

After reviewing the staged diff, still in the same session:

```powershell
git commit -m "complete Phase 13 human-in-the-loop support workflows"
if ($LASTEXITCODE -ne 0) { throw 'Commit failed.' }
git push origin HEAD:refs/heads/main
if ($LASTEXITCODE -ne 0) { throw 'Push failed.' }
$head = git rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Could not read HEAD.' }
$tracking = git rev-parse refs/remotes/origin/main
if ($LASTEXITCODE -ne 0 -or $tracking -ne $head) { throw 'origin/main tracking ref differs from HEAD.' }
$remote = git ls-remote --exit-code origin refs/heads/main
if ($LASTEXITCODE -ne 0 -or ($remote -split '\s+')[0] -ne $head) { throw 'Remote main differs from HEAD.' }
$status = @(git status --porcelain=v1 --untracked-files=all)
if ($LASTEXITCODE -ne 0 -or $status.Count) { throw 'Expected a clean working tree.' }
git status --short --branch
if ($LASTEXITCODE -ne 0) { throw 'Could not display final status.' }
```
