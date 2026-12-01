-- Phase 13 Part 4: human takeover, administrator messages, human clarification,
-- controlled return to AI, and durable ticket operation receipts.
--
-- Forward-only. This file opens its own transaction (same convention as
-- Phases 12 and 13 Parts 1-2).
--
-- Canonical lock order (verified against the effective definitions):
--   transaction advisory lock (actor + request key; handoff operations)
--   -> auth.users (UUID order) -> profiles (UUID order)
--   -> assignment advisory lock 695 (explicit, before the ticket UPDATE that
--      also takes it inside private.enforce_ticket_admin_assignee)
--   -> synthetic activation (table + singleton, only when an order exists)
--   -> orders -> tickets -> jobs -> escalations -> refund decisions / evidence
--
-- The 695 lock is taken inside the existing ticket trigger. It is acquired
-- explicitly first so this transaction's order is deterministic; PostgreSQL
-- advisory locks are re-entrant in the same transaction. The demotion path
-- takes profiles -> 695 and never a ticket lock, so there is no cycle.
--
-- Ticket-first schedule_existing is deliberately not used here and does not
-- call the supersession helper.

begin;

-- ---------------------------------------------------------------------------
-- 1. Job work scope, return source, and the exact bound customer input.
-- ---------------------------------------------------------------------------

alter table shoppilot_ticket.jobs
    add column work_scope text not null default 'standard'
        check (work_scope in ('standard', 'nonfinancial')),
    add column return_input_id uuid;

-- Rebuild the two source-related checks by definition, not by guessed name.
do $$
declare
    source_check text;
    shape_check text;
begin
    select c.conname into strict source_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.jobs'::regclass and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) like '%source%created%historical%reply%reopen%recovery%'
      and pg_catalog.pg_get_constraintdef(c.oid) not like '%predecessor_id%';
    select c.conname into strict shape_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.jobs'::regclass and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) like '%predecessor_id IS NOT NULL%'
      and pg_catalog.pg_get_constraintdef(c.oid) like '%source%';
    execute pg_catalog.format('alter table shoppilot_ticket.jobs drop constraint %I', source_check);
    execute pg_catalog.format('alter table shoppilot_ticket.jobs drop constraint %I', shape_check);
end;
$$;

alter table shoppilot_ticket.jobs
    add constraint jobs_source_check check (
        source in ('created', 'historical', 'reply', 'reopen', 'recovery', 'return_to_ai')
    ),
    add constraint jobs_predecessor_shape check (
        (source in ('reply', 'reopen', 'recovery', 'return_to_ai')) = (predecessor_id is not null)
    ),
    add constraint jobs_return_input_fk foreign key (return_input_id, ticket_id)
        references public.ticket_messages(id, ticket_id) on delete restrict,
    add constraint jobs_return_input_shape check (
        (source = 'return_to_ai') = (return_input_id is not null)
    );

-- Monotonic scope inheritance: a successor can never weaken the predecessor.
create function shoppilot_ticket.inherit_work_scope() returns trigger
language plpgsql security definer set search_path = '' as $$
declare prior_scope text; prior_ticket uuid;
begin
    if new.predecessor_id is not null then
        select work_scope, ticket_id into prior_scope, prior_ticket
        from shoppilot_ticket.jobs where id = new.predecessor_id;
        if prior_scope is null then
            raise exception 'Unknown job predecessor' using errcode = '23503';
        end if;
        -- Lineage is same-ticket only; a cross-ticket predecessor cannot
        -- confer scope or processing authority.
        if prior_ticket is distinct from new.ticket_id then
            raise exception 'Job predecessor belongs to another ticket' using errcode = '23503';
        end if;
        if prior_scope = 'nonfinancial' then
            new.work_scope := 'nonfinancial';
        end if;
    end if;
    return new;
end;
$$;
create trigger jobs_inherit_work_scope before insert on shoppilot_ticket.jobs
    for each row execute function shoppilot_ticket.inherit_work_scope();

-- The persisted scope is owned by the scheduling transaction only.
create function shoppilot_ticket.reject_job_scope_change() returns trigger
language plpgsql set search_path = '' as $$
begin
    raise exception 'Job work scope is immutable' using errcode = '23514';
end;
$$;
create trigger jobs_work_scope_immutable before update of work_scope on shoppilot_ticket.jobs
    for each row execute function shoppilot_ticket.reject_job_scope_change();

-- ---------------------------------------------------------------------------
-- 2. Bound human clarification target. The ticket points at one committed,
--    customer-visible administrator message; a later status message or
--    internal note cannot silently replace it.
-- ---------------------------------------------------------------------------

alter table public.tickets
    add column human_clarification_id uuid,
    add constraint tickets_human_clarification_fk
        foreign key (human_clarification_id, id)
        references public.ticket_messages(id, ticket_id) on delete restrict;

-- The waiting_customer association exists only while the ticket is actually
-- waiting. Any other status clears it, so no transition can dead-end or
-- silently re-target a stale question. A new target must be a customer-visible
-- message from the assigned administrator.
create function private.enforce_human_clarification() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
    if new.status <> 'waiting_customer' then
        new.human_clarification_id := null;
        return new;
    end if;
    if new.human_clarification_id is not null
       and (tg_op = 'INSERT'
            or new.human_clarification_id is distinct from old.human_clarification_id) then
        if new.assigned_to_type <> 'admin' then
            raise exception 'Human clarification requires human ownership'
                using errcode = '23514';
        end if;
        perform 1 from public.ticket_messages m
        where m.id = new.human_clarification_id and m.ticket_id = new.id
          and m.sender_type = 'admin' and m.sender_id = new.assigned_admin_id
          and not m.is_internal;
        if not found then
            raise exception 'Human clarification target is not a visible administrator message'
                using errcode = '23514';
        end if;
    end if;
    return new;
end;
$$;
revoke execute on function private.enforce_human_clarification() from public;
create trigger tickets_enforce_human_clarification
    before insert or update of human_clarification_id, status on public.tickets
    for each row execute function private.enforce_human_clarification();

-- ---------------------------------------------------------------------------
-- 3. Durable operation receipts. Historical actor identity and role snapshot,
--    canonical request digest, the marker actually checked, and the exact
--    committed result. Default-deny: RLS with zero policies and no grants.
-- ---------------------------------------------------------------------------

create table shoppilot_ticket.ticket_operations (
    id uuid primary key default pg_catalog.gen_random_uuid(),
    ticket_id uuid not null references public.tickets(id) on delete restrict,
    operation text not null check (operation in ('takeover', 'admin_message', 'return_to_ai')),
    actor_id uuid not null,
    actor_role public.user_role not null check (actor_role = 'admin'),
    client_request_id uuid not null,
    request_digest bytea not null check (pg_catalog.octet_length(request_digest) = 32),
    expected_state text not null check (expected_state ~ '^[0-9a-f]{64}$'),
    message_id uuid,
    job_id uuid,
    result jsonb not null check (
        pg_catalog.jsonb_typeof(result) = 'object'
        and pg_catalog.octet_length(result::text) <= 8192
    ),
    created_at timestamptz not null default pg_catalog.clock_timestamp(),
    unique (actor_id, client_request_id),
    unique (message_id),
    unique (job_id),
    foreign key (message_id, ticket_id)
        references public.ticket_messages(id, ticket_id) on delete restrict,
    foreign key (job_id, ticket_id)
        references shoppilot_ticket.jobs(id, ticket_id) on delete restrict,
    check (
        (operation = 'admin_message' and message_id is not null and job_id is null)
        or (operation = 'return_to_ai' and job_id is not null and message_id is null)
        or (operation = 'takeover' and message_id is null and job_id is null)
    )
);
alter table shoppilot_ticket.ticket_operations enable row level security;

-- ---------------------------------------------------------------------------
-- 4. Canonical marker. One implementation for the read projection and every
--    mutation. It binds all material state for the proposed operation.
-- ---------------------------------------------------------------------------

create function shoppilot_ticket.ticket_state_marker(target uuid) returns text
language sql security definer set search_path = '' as $$
    select pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(pg_catalog.jsonb_build_array(
        'phase13.handoff.v1',
        t.id, t.customer_id, t.order_id, t.status, t.priority,
        t.assigned_to_type, t.assigned_admin_id, t.human_clarification_id,
        latest.generation, latest.status, latest.outcome, latest.source,
        (select count(*) from shoppilot_ticket.jobs q
         where q.ticket_id = t.id and q.status in ('queued', 'running')),
        coalesce((select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(e.id, e.status, e.type, e.ticket_job_id)
                     order by e.id)
                  from public.escalations e
                  where e.ticket_id = t.id and e.status = 'pending'), '[]'::jsonb),
        (select pg_catalog.jsonb_build_array(m.id, m.created_at)
         from public.ticket_messages m
         where m.ticket_id = t.id and m.sender_type = 'customer'
           and m.sender_id = t.customer_id and not m.is_internal
         order by m.created_at desc, m.id desc limit 1),
        coalesce((select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(d.id, d.disposition, d.reason)
                     order by d.id)
                  from shoppilot_ticket.refund_decisions d
                  where d.order_id = t.order_id
                    and d.disposition in ('pending_review', 'internally_approved')), '[]'::jsonb)
    )::text, 'UTF8')), 'hex')
    from public.tickets t
    left join lateral (
        select generation, status, outcome, source
        from shoppilot_ticket.jobs
        where ticket_id = t.id order by generation desc limit 1
    ) latest on true
    where t.id = target;
$$;

-- Stable normalized request identity. Built only from typed SQL arguments so
-- the API never re-implements canonicalization.
create function shoppilot_ticket.handoff_request_digest(payload jsonb) returns bytea
language sql immutable set search_path = '' as $$
    select pg_catalog.sha256(pg_catalog.convert_to(
        pg_catalog.jsonb_build_array('phase13.handoff.request.v1', payload)::text, 'UTF8'));
$$;

create function shoppilot_ticket.normalize_message_body(value text) returns text
language sql immutable set search_path = '' as $$
    -- Same ASCII whitespace trim as Phase 12 reply normalization; the
    -- application applies the identical rule before hashing.
    select pg_catalog.regexp_replace($1, '^[[:space:]]+|[[:space:]]+$', '', 'g');
$$;

-- ---------------------------------------------------------------------------
-- 5. Closed eligibility and safety helpers (SQL owns the business rules).
-- ---------------------------------------------------------------------------

-- A truthful resolution must be provable. No settlement, fulfilment or remedy
-- writer exists, so those states fail closed.
create function shoppilot_ticket.ticket_resolution_block(target uuid) returns text
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype;
begin
    select * into t from public.tickets where id = target;
    if not found then return 'not_found'; end if;
    if exists (select 1 from public.escalations e
               where e.ticket_id = target and e.status = 'pending') then
        return 'review_pending';
    end if;
    if t.order_id is not null then
        if exists (select 1 from shoppilot_ticket.refund_decisions d
                   where d.order_id = t.order_id and d.disposition = 'pending_review') then
            return 'financial_review_pending';
        end if;
        if exists (select 1 from shoppilot_ticket.refund_decisions d
                   where d.order_id = t.order_id and d.disposition = 'internally_approved'
                     and d.settlement = 'not_settled') then
            return 'refund_unsettled';
        end if;
    end if;
    if exists (select 1 from public.escalations e
               where e.ticket_id = target and e.type = 'support_remedy'
                 and e.status in ('pending', 'approved', 'acknowledged')) then
        return 'remedy_outstanding';
    end if;
    if exists (select 1 from public.escalations e
               where e.ticket_id = target and e.type = 'fulfillment_review'
                 and e.status in ('pending', 'approved', 'acknowledged')) then
        return 'fulfillment_outstanding';
    end if;
    return null;
end;
$$;

-- Newest committed customer-visible input for the ticket, or null.
create function shoppilot_ticket.latest_customer_input(target uuid, owner uuid) returns uuid
language sql security definer set search_path = '' as $$
    select m.id from public.ticket_messages m
    where m.ticket_id = target and m.sender_type = 'customer'
      and m.sender_id = owner and not m.is_internal
    order by m.created_at desc, m.id desc limit 1;
$$;

-- ---------------------------------------------------------------------------
-- 6. Administrator handoff-state projection. Read-only, typed, sanitized.
-- ---------------------------------------------------------------------------

create function shoppilot_ticket.admin_ticket_handoff_state(actor uuid, target uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
    t public.tickets%rowtype; latest shoppilot_ticket.jobs%rowtype;
    marker text; pending integer; decision text;
    decision_action text; decision_at timestamptz;
    takeover_reason text; return_reason text; input_id uuid; block text;
    previous public.tickets%rowtype;
begin
    if actor is null or target is null then return jsonb_build_object('error', 'invalid'); end if;
    if not shoppilot_ticket.review_identity_allowed(actor, 'admin') then
        return jsonb_build_object('error', 'forbidden');
    end if;
    select * into t from public.tickets where id = target;
    if not found then return jsonb_build_object('error', 'not_found'); end if;
    select * into latest from shoppilot_ticket.jobs
    where ticket_id = target order by generation desc limit 1;
    select count(*) into pending from public.escalations
    where ticket_id = target and status = 'pending';
    select d.outcome, d.action, d.decided_at
    into decision, decision_action, decision_at
    from shoppilot_ticket.escalation_decisions d
    where d.ticket_id = target order by d.decided_at desc, d.id desc limit 1;
    marker := shoppilot_ticket.ticket_state_marker(target);
    block := shoppilot_ticket.ticket_resolution_block(target);

    -- Takeover eligibility (actor-specific).
    if t.assigned_to_type = 'admin' then
        takeover_reason := case when t.assigned_admin_id = actor then 'already_owned' else 'owned_by_other' end;
    elsif t.status in ('resolved', 'closed') then
        takeover_reason := 'ineligible_state';
    elsif t.status = 'escalated' then
        -- A pending proposal is valid while the original state still supports
        -- it. Part 1 defines that state; supersession at mutation rechecks it.
        if exists (
            select 1 from public.escalations e
            join shoppilot_ticket.jobs j on j.id = e.ticket_job_id
            where e.ticket_id = t.id and e.status = 'pending'
              and t.assigned_to_type = 'ai' and t.status = 'escalated'
              and j.status = 'succeeded' and j.outcome = 'escalated'
              and j.generation = (select max(q.generation) from shoppilot_ticket.jobs q where q.ticket_id = t.id)
              and (coalesce(e.proposed_action->>'order_id', '') = ''
                   or (pg_input_is_valid(e.proposed_action->>'order_id', 'uuid')
                       and (e.proposed_action->>'order_id')::uuid is not distinct from t.order_id))
        ) then
            takeover_reason := 'pending_review';
        end if;
    end if;

    -- Return-to-AI eligibility (actor-specific, nonfinancial only).
    if t.assigned_to_type <> 'admin' or t.assigned_admin_id is distinct from actor then
        return_reason := 'not_owner';
    elsif t.status not in ('open', 'in_progress') then
        return_reason := 'ineligible_state';
    elsif latest.id is null then
        return_reason := 'no_predecessor';
    elsif latest.status in ('queued', 'running') then
        return_reason := 'job_active';
    elsif t.order_id is not null and exists (
        select 1 from shoppilot_ticket.refund_decisions d
        where d.order_id = t.order_id and d.disposition = 'pending_review'
    ) then
        return_reason := 'financial_review_pending';
    else
        input_id := shoppilot_ticket.latest_customer_input(t.id, t.customer_id);
        if input_id is null or (
            latest.completed_at is not null and not exists (
                select 1 from public.ticket_messages m
                where m.id = input_id and m.created_at > latest.completed_at
            )
        ) then
            return_reason := 'no_new_input';
        end if;
    end if;

    return jsonb_build_object(
        'ticket_id', t.id,
        'status', t.status,
        'priority', t.priority,
        'assignment', jsonb_build_object('type', t.assigned_to_type, 'admin_id', t.assigned_admin_id),
        'expected_state', marker,
        'processing', jsonb_build_object(
            'state', case
                when t.assigned_to_type <> 'ai' or t.status not in ('open', 'in_progress') then 'idle'
                when latest.status = 'running' and latest.lease_expires_at > pg_catalog.clock_timestamp() then 'processing'
                when latest.status in ('queued', 'running') then 'queued'
                when latest.status in ('failed', 'cancelled') then 'paused'
                else 'idle' end,
            'latest_generation', latest.generation,
            'latest_job_status', latest.status,
            'latest_job_outcome', latest.outcome,
            'active', coalesce(latest.status in ('queued', 'running'), false)
        ),
        'review', jsonb_build_object(
            'pending', pending > 0,
            'pending_count', pending,
            'latest_decision', case when decision is null then null else jsonb_build_object(
                'outcome', decision, 'action', decision_action, 'decided_at', decision_at) end
        ),
        'resolution', jsonb_build_object('allowed', block is null, 'blocked_reason', block),
        'reply', jsonb_build_object(
            'can_message', t.assigned_to_type = 'admin' and t.assigned_admin_id = actor
                and t.status in ('open', 'in_progress', 'waiting_customer'),
            'can_request_reply', t.assigned_to_type = 'admin' and t.assigned_admin_id = actor
                and t.status in ('open', 'in_progress'),
            'clarification_id', t.human_clarification_id,
            'awaiting_customer', t.status = 'waiting_customer' and t.assigned_to_type = 'admin'
        ),
        'takeover', jsonb_build_object(
            'eligible', takeover_reason is null, 'reason', takeover_reason),
        'return_to_ai', jsonb_build_object(
            'eligible', return_reason is null, 'reason', return_reason,
            'input_message_id', case when return_reason is null then input_id end,
            'work_scope', 'nonfinancial')
    );
end;
$$;

-- ---------------------------------------------------------------------------
-- 7. Takeover. One authoritative transaction under the canonical lock order.
-- ---------------------------------------------------------------------------

create function shoppilot_ticket.admin_takeover(
    actor uuid, target uuid, request_key uuid, expected_state text, reason text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    t public.tickets%rowtype; e record; r shoppilot_ticket.ticket_operations%rowtype;
    owner_id uuid; linked_order uuid; normalized_reason text; marker text;
    result jsonb; cancelled_job uuid; superseded uuid[] := '{}';
    previous_status public.ticket_status; previous_assignment public.ticket_assignee_type;
    outcome jsonb; digest bytea;
begin
    normalized_reason := shoppilot_ticket.normalize_review_reason(reason);
    if actor is null or target is null or request_key is null
       or expected_state is null or expected_state !~ '^[0-9a-f]{64}$'
       or (reason is not null and pg_catalog.char_length(normalized_reason) not between 3 and 500) then
        return jsonb_build_object('error', 'invalid');
    end if;
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'Ticket handoff requires READ COMMITTED' using errcode = '40001';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended('phase13.handoff:' || actor::text || ':' || request_key::text, 0));
    digest := shoppilot_ticket.handoff_request_digest(pg_catalog.jsonb_build_object(
        'actor', actor, 'ticket', target, 'operation', 'takeover',
        'expected_state', expected_state, 'reason', normalized_reason));
    select t0.customer_id, t0.order_id into owner_id, linked_order
    from public.tickets t0 where t0.id = target;
    if not found then return jsonb_build_object('error', 'not_found'); end if;
    perform shoppilot_ticket.lock_review_identities(actor, owner_id);
    if not shoppilot_ticket.review_identity_allowed(actor, 'admin') then
        return jsonb_build_object('error', 'forbidden');
    end if;
    select * into r from shoppilot_ticket.ticket_operations
    where actor_id = actor and client_request_id = request_key;
    if found then
        if r.operation <> 'takeover' or r.ticket_id is distinct from target
           or r.request_digest is distinct from digest then
            return jsonb_build_object('error', 'idempotency_conflict');
        end if;
        return r.result || pg_catalog.jsonb_build_object('replayed', true);
    end if;
    if linked_order is not null then
        perform shoppilot_ticket.lock_synthetic_activation();
        perform 1 from public.orders o
        where o.id = linked_order and o.customer_id = owner_id for update;
        if not found then return jsonb_build_object('error', 'not_found'); end if;
    end if;
    select * into t from public.tickets where id = target for update;
    if t.id is null or t.customer_id is distinct from owner_id
       or t.order_id is distinct from linked_order then
        return jsonb_build_object('error', 'not_found');
    end if;
    marker := shoppilot_ticket.ticket_state_marker(target);
    if marker is distinct from expected_state then
        return jsonb_build_object('error', 'stale_state');
    end if;
    if t.assigned_to_type = 'admin' then
        return jsonb_build_object('error',
            case when t.assigned_admin_id = actor then 'already_owned' else 'owned_by_other' end);
    end if;
    if t.status in ('resolved', 'closed') then
        return jsonb_build_object('error', 'ineligible_state');
    end if;

    -- Evaluate every pending proposal against the original locked state.
    -- Only already structurally stale proposals are superseded; a still valid
    -- one refuses the whole takeover atomically.
    for e in select id from public.escalations
             where ticket_id = target and status = 'pending' order by id loop
        outcome := shoppilot_ticket.supersede_stale_escalation(e.id);
        if outcome->>'status' is distinct from 'superseded' then
            return jsonb_build_object('error', 'pending_review');
        end if;
        superseded := superseded || e.id;
    end loop;

    previous_status := t.status;
    previous_assignment := t.assigned_to_type;
    select id into cancelled_job from shoppilot_ticket.jobs
    where ticket_id = target and status in ('queued', 'running')
    order by generation desc limit 1;

    -- The lifecycle has no direct escalated/waiting_customer -> in_progress.
    if t.status = 'escalated' then
        update public.tickets set status = 'open' where id = target;
        t.status := 'open';
    end if;
    if t.status = 'waiting_customer' then
        update public.tickets set status = 'open' where id = target;
        t.status := 'open';
    end if;
    if t.status = 'open' then
        update public.tickets set status = 'in_progress' where id = target;
        t.status := 'in_progress';
    end if;

    perform pg_catalog.pg_advisory_xact_lock(695, pg_catalog.hashtext(actor::text));
    update public.tickets set assigned_to_type = 'admin', assigned_admin_id = actor
    where id = target;

    result := pg_catalog.jsonb_build_object(
        'ticket_id', t.id,
        'status', 'in_progress',
        'assignment', pg_catalog.jsonb_build_object('type', 'admin', 'admin_id', actor),
        'invalidated_job', case when cancelled_job is null then null
            else pg_catalog.jsonb_build_object('id', cancelled_job, 'status', 'cancelled') end,
        'superseded_escalation_ids', pg_catalog.to_jsonb(superseded),
        'previous_status', previous_status::text,
        'previous_assignment', previous_assignment::text,
        'expected_state', shoppilot_ticket.ticket_state_marker(target),
        'client_request_id', request_key);
    insert into shoppilot_ticket.ticket_operations(
        ticket_id, operation, actor_id, actor_role, client_request_id,
        request_digest, expected_state, result)
    values (target, 'takeover', actor, 'admin', request_key, digest, expected_state, result)
    returning * into r;
    insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
    values (actor, 'admin', 'ticket.taken_over', 'public.tickets',
        pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
            'ticket_id', target, 'receipt_id', r.id,
            'previous_status', previous_status::text, 'new_status', 'in_progress',
            'from_assignment', previous_assignment::text, 'to_assignment', 'admin',
            'cancelled_job_id', cancelled_job,
            'superseded_escalation_ids', pg_catalog.to_jsonb(superseded),
            'has_reason', normalized_reason is not null,
            'client_request_id', request_key)));
    return r.result || pg_catalog.jsonb_build_object('replayed', false);
end;
$$;

-- ---------------------------------------------------------------------------
-- 8. Administrator message / internal note.
-- ---------------------------------------------------------------------------

create function shoppilot_ticket.admin_ticket_message(
    actor uuid, target uuid, request_key uuid, expected_state text,
    visibility text, body text, request_reply boolean
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    t public.tickets%rowtype; r shoppilot_ticket.ticket_operations%rowtype;
    owner_id uuid; normalized_body text; marker text; message_id uuid;
    result jsonb; digest bytea; previous_status public.ticket_status;
begin
    normalized_body := shoppilot_ticket.normalize_message_body(body);
    if actor is null or target is null or request_key is null
       or expected_state is null or expected_state !~ '^[0-9a-f]{64}$'
       or visibility is null or visibility not in ('customer', 'internal')
       or request_reply is null
       or normalized_body is null
       or pg_catalog.octet_length(normalized_body) not between 1 and 3200 then
        return jsonb_build_object('error', 'invalid');
    end if;
    if request_reply and visibility <> 'customer' then
        return jsonb_build_object('error', 'invalid');
    end if;
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'Ticket handoff requires READ COMMITTED' using errcode = '40001';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended('phase13.handoff:' || actor::text || ':' || request_key::text, 0));
    digest := shoppilot_ticket.handoff_request_digest(pg_catalog.jsonb_build_object(
        'actor', actor, 'ticket', target, 'operation', 'admin_message',
        'expected_state', expected_state, 'visibility', visibility,
        'body', normalized_body, 'request_reply', request_reply));
    select t0.customer_id into owner_id from public.tickets t0 where t0.id = target;
    if not found then return jsonb_build_object('error', 'not_found'); end if;
    perform shoppilot_ticket.lock_review_identities(actor, owner_id);
    if not shoppilot_ticket.review_identity_allowed(actor, 'admin') then
        return jsonb_build_object('error', 'forbidden');
    end if;
    select * into r from shoppilot_ticket.ticket_operations
    where actor_id = actor and client_request_id = request_key;
    if found then
        if r.operation <> 'admin_message' or r.ticket_id is distinct from target
           or r.request_digest is distinct from digest then
            return jsonb_build_object('error', 'idempotency_conflict');
        end if;
        return r.result || pg_catalog.jsonb_build_object('replayed', true);
    end if;
    select * into t from public.tickets where id = target for update;
    if t.id is null or t.customer_id is distinct from owner_id then
        return jsonb_build_object('error', 'not_found');
    end if;
    marker := shoppilot_ticket.ticket_state_marker(target);
    if marker is distinct from expected_state then
        return jsonb_build_object('error', 'stale_state');
    end if;
    if t.assigned_to_type <> 'admin' or t.assigned_admin_id is distinct from actor then
        return jsonb_build_object('error',
            case when t.assigned_to_type = 'admin' then 'owned_by_other' else 'not_owner' end);
    end if;
    if t.status not in ('open', 'in_progress', 'waiting_customer') then
        return jsonb_build_object('error', 'ineligible_state');
    end if;
    if request_reply and t.status = 'waiting_customer' then
        return jsonb_build_object('error', 'clarification_pending');
    end if;

    previous_status := t.status;
    insert into public.ticket_messages(ticket_id, sender_type, sender_id, is_internal, content)
    values (target, 'admin', actor, visibility = 'internal', normalized_body)
    returning id into message_id;

    if request_reply then
        if t.status = 'open' then
            update public.tickets set status = 'in_progress' where id = target;
        end if;
        update public.tickets set status = 'waiting_customer', human_clarification_id = message_id
        where id = target;
    end if;

    result := pg_catalog.jsonb_build_object(
        'ticket_id', target,
        'message', pg_catalog.jsonb_build_object(
            'id', message_id, 'sender_type', 'admin', 'sender_id', actor,
            'is_internal', visibility = 'internal', 'content', normalized_body),
        'status', case when request_reply then 'waiting_customer' else previous_status::text end,
        'clarification_id', case when request_reply then message_id end,
        'expected_state', shoppilot_ticket.ticket_state_marker(target),
        'client_request_id', request_key);
    insert into shoppilot_ticket.ticket_operations(
        ticket_id, operation, actor_id, actor_role, client_request_id,
        request_digest, expected_state, message_id, result)
    values (target, 'admin_message', actor, 'admin', request_key, digest, expected_state, message_id, result)
    returning * into r;
    insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
    values (actor, 'admin',
        case when visibility = 'internal' then 'ticket.internal_note_added' else 'ticket.admin_replied' end,
        'public.tickets', pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
            'ticket_id', target, 'receipt_id', r.id, 'message_id', message_id,
            'clarification_id', case when request_reply then message_id end,
            'client_request_id', request_key)));
    return r.result || pg_catalog.jsonb_build_object('replayed', false);
end;
$$;

-- ---------------------------------------------------------------------------
-- 9. Controlled return to AI: nonfinancial successor with exact input binding.
-- ---------------------------------------------------------------------------

create function shoppilot_ticket.admin_return_to_ai(
    actor uuid, target uuid, request_key uuid, expected_state text,
    reason_code text, note text, input_message_id uuid
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    t public.tickets%rowtype; prior shoppilot_ticket.jobs%rowtype;
    r shoppilot_ticket.ticket_operations%rowtype; e record;
    owner_id uuid; linked_order uuid; normalized_note text; marker text;
    result jsonb; job uuid; digest bytea; outcome jsonb; superseded uuid[] := '{}';
    newest uuid;
begin
    normalized_note := shoppilot_ticket.normalize_review_reason(note);
    if actor is null or target is null or request_key is null
       or expected_state is null or expected_state !~ '^[0-9a-f]{64}$'
       or reason_code is null
       or reason_code not in ('customer_followup', 'previous_processing_failed', 'handoff_complete')
       or (note is not null and pg_catalog.char_length(normalized_note) not between 3 and 500) then
        return jsonb_build_object('error', 'invalid');
    end if;
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'Ticket handoff requires READ COMMITTED' using errcode = '40001';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended('phase13.handoff:' || actor::text || ':' || request_key::text, 0));
    digest := shoppilot_ticket.handoff_request_digest(pg_catalog.jsonb_build_object(
        'actor', actor, 'ticket', target, 'operation', 'return_to_ai',
        'expected_state', expected_state, 'reason_code', reason_code,
        'note', normalized_note, 'input_message_id', input_message_id));
    select t0.customer_id, t0.order_id into owner_id, linked_order
    from public.tickets t0 where t0.id = target;
    if not found then return jsonb_build_object('error', 'not_found'); end if;
    perform shoppilot_ticket.lock_review_identities(actor, owner_id);
    if not shoppilot_ticket.review_identity_allowed(actor, 'admin') then
        return jsonb_build_object('error', 'forbidden');
    end if;
    select * into r from shoppilot_ticket.ticket_operations
    where actor_id = actor and client_request_id = request_key;
    if found then
        if r.operation <> 'return_to_ai' or r.ticket_id is distinct from target
           or r.request_digest is distinct from digest then
            return jsonb_build_object('error', 'idempotency_conflict');
        end if;
        return r.result || pg_catalog.jsonb_build_object('replayed', true);
    end if;
    if linked_order is not null then
        perform shoppilot_ticket.lock_synthetic_activation();
        perform 1 from public.orders o
        where o.id = linked_order and o.customer_id = owner_id for update;
        if not found then return jsonb_build_object('error', 'not_found'); end if;
    end if;
    select * into t from public.tickets where id = target for update;
    if t.id is null or t.customer_id is distinct from owner_id
       or t.order_id is distinct from linked_order then
        return jsonb_build_object('error', 'not_found');
    end if;
    marker := shoppilot_ticket.ticket_state_marker(target);
    if marker is distinct from expected_state then
        return jsonb_build_object('error', 'stale_state');
    end if;
    if t.assigned_to_type <> 'admin' or t.assigned_admin_id is distinct from actor then
        return jsonb_build_object('error',
            case when t.assigned_to_type = 'admin' then 'owned_by_other' else 'not_owner' end);
    end if;
    if t.status not in ('open', 'in_progress') then
        return jsonb_build_object('error', 'ineligible_state');
    end if;
    select * into prior from shoppilot_ticket.jobs
    where ticket_id = target order by generation desc limit 1 for update;
    if prior.id is null then return jsonb_build_object('error', 'no_predecessor'); end if;
    if prior.status in ('queued', 'running') then
        return jsonb_build_object('error', 'job_active');
    end if;
    if exists (select 1 from shoppilot_ticket.jobs q
               where q.ticket_id = target and q.status in ('queued', 'running')) then
        return jsonb_build_object('error', 'job_active');
    end if;

    -- Every pending proposal is already structurally stale once the ticket is
    -- human-owned and open/in_progress; supersede only what the helper agrees.
    for e in select id from public.escalations
             where ticket_id = target and status = 'pending' order by id loop
        outcome := shoppilot_ticket.supersede_stale_escalation(e.id);
        if outcome->>'status' is distinct from 'superseded' then
            return jsonb_build_object('error', 'pending_review');
        end if;
        superseded := superseded || e.id;
    end loop;

    -- Financial history is preserved. An obsolete pending proposal blocks the
    -- operation instead of being silently cancelled or reconciled.
    if linked_order is not null then
        perform 1 from shoppilot_ticket.refund_decisions d
        where d.order_id = linked_order order by d.id for share;
        if exists (select 1 from shoppilot_ticket.refund_decisions d
                   where d.order_id = linked_order and d.disposition = 'pending_review') then
            return jsonb_build_object('error', 'financial_review_pending');
        end if;
    end if;

    -- Exact committed customer input. No latest-message substitution at job
    -- start: the bound message is persisted and revalidated by the worker.
    if input_message_id is null or not exists (
        select 1 from public.ticket_messages m
        where m.id = input_message_id and m.ticket_id = target
          and m.sender_type = 'customer' and m.sender_id = t.customer_id and not m.is_internal
    ) then
        return jsonb_build_object('error', 'invalid_input');
    end if;
    if not exists (
        select 1 from public.ticket_messages m
        where m.id = input_message_id and m.created_at > prior.completed_at
    ) then
        return jsonb_build_object('error', 'no_new_input');
    end if;
    select m.id into newest from public.ticket_messages m
    where m.ticket_id = target and m.sender_type = 'customer'
      and m.sender_id = t.customer_id and not m.is_internal
    order by m.created_at desc, m.id desc limit 1;
    if newest is distinct from input_message_id then
        return jsonb_build_object('error', 'stale_input');
    end if;

    -- The assignment change must precede the job insert: the Phase 12 guard
    -- cancels active jobs on an assignment change, and the new successor is
    -- itself queued.
    perform pg_catalog.pg_advisory_xact_lock(695, pg_catalog.hashtext(actor::text));
    update public.tickets set assigned_to_type = 'ai', assigned_admin_id = null
    where id = target;
    if not found then raise exception 'Ticket assignment state changed'; end if;

    insert into shoppilot_ticket.jobs(
        ticket_id, generation, source, predecessor_id, clarification_round,
        work_scope, return_input_id)
    values (target, prior.generation + 1, 'return_to_ai', prior.id, 0,
        'nonfinancial', input_message_id)
    returning id into job;

    result := pg_catalog.jsonb_build_object(
        'ticket_id', target,
        'status', t.status,
        'assignment', pg_catalog.jsonb_build_object('type', 'ai', 'admin_id', null),
        'job', pg_catalog.jsonb_build_object(
            'id', job, 'generation', prior.generation + 1,
            'source', 'return_to_ai', 'work_scope', 'nonfinancial',
            'input_message_id', input_message_id),
        'superseded_escalation_ids', pg_catalog.to_jsonb(superseded),
        'expected_state', shoppilot_ticket.ticket_state_marker(target),
        'client_request_id', request_key);
    insert into shoppilot_ticket.ticket_operations(
        ticket_id, operation, actor_id, actor_role, client_request_id,
        request_digest, expected_state, job_id, result)
    values (target, 'return_to_ai', actor, 'admin', request_key, digest, expected_state, job, result)
    returning * into r;
    insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
    values (actor, 'admin', 'ticket.returned_to_ai', 'public.tickets',
        pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
            'ticket_id', target, 'receipt_id', r.id, 'job_id', job,
            'generation', prior.generation + 1, 'work_scope', 'nonfinancial',
            'reason_code', reason_code, 'previous_status', t.status::text,
            'from_assignment', 'admin', 'to_assignment', 'ai',
            'superseded_escalation_ids', pg_catalog.to_jsonb(superseded),
            'client_request_id', request_key)));
    perform shoppilot_ticket.job_audit('ticket_job.queued', job, target, 'return_to_ai');
    return r.result || pg_catalog.jsonb_build_object('replayed', false);
end;
$$;

-- ---------------------------------------------------------------------------
-- 10. Replay read. Recomputes the same canonical digest from typed arguments;
--     never reconstructs a result from current ticket state.
-- ---------------------------------------------------------------------------

create function shoppilot_ticket.admin_ticket_operation(
    actor uuid, target uuid, operation text, request_key uuid,
    expected_state text, visibility text, body text, request_reply boolean,
    reason text, reason_code text, note text, input_message_id uuid
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    r shoppilot_ticket.ticket_operations%rowtype; digest bytea;
begin
    if actor is null or target is null or request_key is null
       or operation is null or operation not in ('takeover', 'admin_message', 'return_to_ai') then
        return jsonb_build_object('error', 'invalid');
    end if;
    perform shoppilot_ticket.lock_review_identities(actor, null);
    if not shoppilot_ticket.review_identity_allowed(actor, 'admin') then
        return jsonb_build_object('error', 'forbidden');
    end if;
    if operation = 'takeover' then
        digest := shoppilot_ticket.handoff_request_digest(pg_catalog.jsonb_build_object(
            'actor', actor, 'ticket', target, 'operation', 'takeover',
            'expected_state', expected_state,
            'reason', shoppilot_ticket.normalize_review_reason(reason)));
    elsif operation = 'admin_message' then
        digest := shoppilot_ticket.handoff_request_digest(pg_catalog.jsonb_build_object(
            'actor', actor, 'ticket', target, 'operation', 'admin_message',
            'expected_state', expected_state, 'visibility', visibility,
            'body', shoppilot_ticket.normalize_message_body(body), 'request_reply', request_reply));
    else
        digest := shoppilot_ticket.handoff_request_digest(pg_catalog.jsonb_build_object(
            'actor', actor, 'ticket', target, 'operation', 'return_to_ai',
            'expected_state', expected_state, 'reason_code', reason_code,
            'note', shoppilot_ticket.normalize_review_reason(note),
            'input_message_id', input_message_id));
    end if;
    select * into r from shoppilot_ticket.ticket_operations
    where actor_id = actor and client_request_id = request_key;
    if not found then return null; end if;
    if r.operation is distinct from operation or r.ticket_id is distinct from target
       or r.request_digest is distinct from digest then
        return jsonb_build_object('error', 'idempotency_conflict');
    end if;
    return r.result || pg_catalog.jsonb_build_object('replayed', true);
end;
$$;

-- ---------------------------------------------------------------------------
-- 11. Replaced worker/customer routines. Bodies stay close to the effective
--     Phase 12 definitions; each behavioural change is marked.
-- ---------------------------------------------------------------------------

create or replace function shoppilot_ticket.load_context(job uuid, token uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; reply public.ticket_messages%rowtype;
    reply_kind text; question_key text; reviewed_knowledge boolean;
begin
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null or t.status <> 'in_progress' then return null; end if;
    select * into strict j from shoppilot_ticket.jobs where id=job;
    if j.source='return_to_ai' then
        -- Part 4: the exact bound committed customer input, never "latest".
        select * into reply from public.ticket_messages r
        where r.id=j.return_input_id and r.ticket_id=t.id
          and r.sender_type='customer' and r.sender_id=t.customer_id and not r.is_internal
        for share;
        if not found then return null; end if;
        reply_kind := 'details';
    elsif j.source='reply' then
        select r.* into reply from public.ticket_messages r
        join public.ticket_messages m on m.id=r.in_reply_to_message_id and m.ticket_id=r.ticket_id
        where m.ai_job_id=j.predecessor_id and r.ticket_id=t.id and r.sender_type='customer'
          and r.sender_id=t.customer_id and not r.is_internal for share of r,m;
        if not found then return null; end if;
        select clarification_kind into reply_kind from public.ticket_messages where id=reply.in_reply_to_message_id;
    end if;
    question_key := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
    reviewed_knowledge := (t.description is null or shoppilot_ticket.ticket_question(t.subject) in (
        'question','policy question','support question',question_key
    )) and exists(select 1 from shoppilot_ticket.knowledge_answers a where a.question=question_key);
    return jsonb_build_object('ticket_id',t.id,'customer_id',t.customer_id,'order_id',t.order_id,
        'generation',j.generation,'subject',t.subject,'description',t.description,
        'round',j.clarification_round,'reply',reply.content,'reply_kind',reply_kind,
        'reviewed_knowledge',reviewed_knowledge,'work_scope',j.work_scope);
end;
$$;

create or replace function shoppilot_ticket.read_return_facts(job uuid,token uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype;
begin
    t := shoppilot_ticket.lock_scope(job,token,true);
    if t.id is null or t.order_id is null then return null; end if;
    select * into strict j from shoppilot_ticket.jobs where id=job;
    -- Part 4: a restricted job cannot read private financial facts.
    if j.work_scope='nonfinancial' then return null; end if;
    return shoppilot_ticket.evaluate_return_refund(t.order_id,clock_timestamp());
end;
$$;

create or replace function shoppilot_ticket.submit_reply(
    subject uuid,target uuid,client_key uuid,clarification uuid,body text,selected_order uuid,confirm_refund boolean
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; m public.ticket_messages%rowtype;
    checksum bytea; reply_id uuid; successor uuid; selected_owned boolean;
begin
    if not shoppilot_ticket.lock_customer(subject) then return jsonb_build_object('error','forbidden'); end if;
    body := regexp_replace(body,'^[[:space:]]+|[[:space:]]+$','','g');
    if client_key is null or clarification is null or body is null or octet_length(body) not between 1 and 3200
       or confirm_refund is null then return jsonb_build_object('error','invalid'); end if;
    checksum := sha256(convert_to(jsonb_build_array(clarification,body,selected_order,confirm_refund)::text,'UTF8'));
    if selected_order is not null then
        perform 1 from public.orders o where o.id=selected_order and o.customer_id=submit_reply.subject for share;
        selected_owned := found;
    end if;
    select * into t from public.tickets tk where tk.id=target and tk.customer_id=submit_reply.subject for update;
    if not found then return jsonb_build_object('error','not_found'); end if;
    select * into m from public.ticket_messages where ticket_id=target and client_message_id=client_key;
    if found then
        if m.reply_digest is distinct from checksum or m.is_internal
           or m.sender_id is distinct from subject then return jsonb_build_object('error','conflict'); end if;
        return to_jsonb(m);
    end if;
    if t.status<>'waiting_customer' then return jsonb_build_object('error','conflict'); end if;

    -- Part 4: human-owned tickets answer one explicitly bound clarification and
    -- create no AI job; the financial/order confirmation surface is refused.
    if t.assigned_to_type='admin' then
        if confirm_refund or selected_order is not null then
            return jsonb_build_object('error','invalid');
        end if;
        select * into m from public.ticket_messages where id=clarification and ticket_id=target
            and sender_type='admin' and sender_id=t.assigned_admin_id and not is_internal
            and id=t.human_clarification_id for share;
        if not found then return jsonb_build_object('error','conflict'); end if;
        insert into public.ticket_messages(ticket_id,sender_type,sender_id,content,client_message_id,
            in_reply_to_message_id,reply_digest,confirms_whole_refund,confirmed_order_id)
            values(target,'customer',subject,body,client_key,clarification,checksum,false,null)
            returning * into m;
        reply_id := m.id;
        update public.tickets set status='open',human_clarification_id=null where id=target;
        insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
            values(subject,'customer','ticket.customer_replied','public.tickets',jsonb_build_object(
                'ticket_id',target,'reply_id',reply_id,'clarification_id',clarification,
                'previous_status','waiting_customer','new_status','open'));
        return to_jsonb(m);
    end if;

    if t.assigned_to_type<>'ai' then return jsonb_build_object('error','conflict'); end if;
    select * into j from shoppilot_ticket.jobs where ticket_id=target order by generation desc limit 1 for update;
    if j.outcome is distinct from 'waiting_customer' or j.clarification_round>=2 then
        return jsonb_build_object('error','conflict');
    end if;
    select * into m from public.ticket_messages where id=clarification and ticket_id=target
        and ai_job_id=j.id and clarification_kind is not null and not is_internal for share;
    if not found then return jsonb_build_object('error','conflict'); end if;
    if m.clarification_kind='order' and selected_order is null then return jsonb_build_object('error','invalid'); end if;
    if selected_order is not null and (m.clarification_kind<>'order' or t.order_id is not null
        or not selected_owned
    ) then return jsonb_build_object('error','not_found'); end if;
    if confirm_refund and (m.clarification_kind<>'refund_confirmation' or t.order_id is null
        or shoppilot_ticket.ticket_question(body)<>'i confirm the full-order refund request'
    ) then return jsonb_build_object('error','invalid'); end if;
    insert into public.ticket_messages(ticket_id,sender_type,sender_id,content,client_message_id,
        in_reply_to_message_id,reply_digest,confirms_whole_refund,confirmed_order_id)
        values(target,'customer',subject,body,client_key,clarification,checksum,confirm_refund,
            case when confirm_refund then t.order_id end)
        returning * into m;
    reply_id := m.id;
    update public.tickets set order_id=coalesce(t.order_id,selected_order),status='open' where id=target;
    insert into shoppilot_ticket.jobs(ticket_id,generation,source,predecessor_id,clarification_round)
        values(target,j.generation+1,'reply',j.id,j.clarification_round+1) returning id into successor;
    insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
        values(subject,'customer','ticket.customer_replied','public.tickets',jsonb_build_object(
            'ticket_id',target,'reply_id',reply_id,'clarification_id',clarification,'job_id',successor,
            'previous_status','waiting_customer','new_status','open'));
    return to_jsonb(m);
end;
$$;

create or replace function shoppilot_ticket.complete(job uuid,token uuid,candidate jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; a record; item record; order_status text;
    route text; evidence jsonb; normalized_question text; title text; term text; outcome jsonb; reply_id uuid;
    escalation_id uuid; disposition public.ticket_status; digest bytea; result jsonb; audit_metadata jsonb;
    clarified text; financial_denied boolean;
begin
    if candidate is null or jsonb_typeof(candidate)<>'object' or octet_length(candidate::text)>4096
       or candidate-'route'-'evidence'<>'{}'::jsonb then return jsonb_build_object('error','invalid'); end if;
    route := candidate->>'route';
    evidence := candidate->'evidence';
    if route is null or route not in ('knowledge','product','order','return_inquiry','refund_inquiry',
        'refund_request','damaged','missing','ambiguous','mixed','unsupported') then
        return jsonb_build_object('error','invalid');
    end if;
    t := shoppilot_ticket.lock_scope(job,token,route in ('order','return_inquiry','refund_inquiry','refund_request'));
    if t.id is null or t.status<>'in_progress' then return null; end if;
    select * into strict j from shoppilot_ticket.jobs where id=job;
    financial_denied := j.work_scope='nonfinancial'
        and route in ('return_inquiry','refund_inquiry','refund_request');

    -- Part 4: final publication revalidates the exact bound customer input.
    if j.source='return_to_ai' then
        select m.content into clarified from public.ticket_messages m
        where m.id=j.return_input_id and m.ticket_id=t.id and m.sender_type='customer'
          and m.sender_id=t.customer_id and not m.is_internal for share;
        if not found then return jsonb_build_object('error','evidence_changed'); end if;
    end if;

    normalized_question := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
    title := shoppilot_ticket.ticket_question(t.subject);
    if j.source='return_to_ai' and route in ('order','product','knowledge') then
        -- The bound human-handoff customer input is the question for this
        -- generation, exactly as a Phase 12 clarification answer is.
        normalized_question := shoppilot_ticket.ticket_question(clarified);
        title := normalized_question;
    end if;
    if j.source='reply' and route in ('order','product','knowledge') then
        select r.content into clarified from public.ticket_messages r
        join public.ticket_messages m on m.id=r.in_reply_to_message_id and m.ticket_id=r.ticket_id
        where m.ai_job_id=j.predecessor_id and m.clarification_kind='details'
          and r.sender_id=t.customer_id and r.sender_type='customer' and not r.is_internal
          and not m.is_internal for share of r,m;
        if found then
            normalized_question := shoppilot_ticket.ticket_question(clarified);
            title := normalized_question;
        end if;
    end if;
    if t.description is null or title in (normalized_question,'question','support question') or (case route
        when 'order' then title='order status'
        when 'product' then title='product question'
        when 'knowledge' then title='policy question'
        when 'return_inquiry' then title in ('return inquiry','return eligibility')
        when 'refund_inquiry' then title='refund inquiry'
        when 'refund_request' then title in ('refund request','full refund')
        else false end) then
        if route='order' and normalized_question ~ '^(order status|what is (the )?status of (my|the|this) (linked )?order|where is my order|has my order been (shipped|delivered))$' then
            if t.order_id is null then
                outcome := jsonb_build_object('state','waiting_customer','kind','order','text',
                    'Please select the order you want me to check.');
            else
                select status::text into order_status from public.orders where id=t.order_id;
                if evidence is distinct from jsonb_build_object('id',t.order_id,'status',order_status) then
                    return jsonb_build_object('error','evidence_changed');
                end if;
                outcome := jsonb_build_object('state','resolved','text','Your linked order status is: '||order_status||'.');
            end if;
        elsif route='product' and normalized_question ~ '^is (.+) in stock$' then
            term := substring(normalized_question from '^is (.+) in stock$');
            lock table public.products in share mode;
            select p.id,p.name,p.stock into item from public.products p
                where lower(p.sku)=term or lower(p.name)=term order by p.id limit 1 for share;
            if found and (select count(*) from public.products p where lower(p.sku)=term or lower(p.name)=term)=1 then
                if evidence->>'id' is distinct from item.id::text
                   or evidence->'stock' is distinct from to_jsonb(item.stock) then
                    return jsonb_build_object('error','evidence_changed');
                end if;
                outcome := jsonb_build_object('state','resolved','text',
                    left(item.name,200)||case when item.stock>0 then ' is currently in stock.' else ' is currently out of stock.' end);
            end if;
        elsif route='knowledge' then
            select k.answer,k.id,d.id as document_id,c.id as chunk_id,left(d.title,200) as document_title
                into a from shoppilot_ticket.knowledge_answers k
                join public.documents d on d.id=k.document_id and d.version=k.document_version
                join public.document_chunks c on c.id=k.chunk_id and c.document_id=d.id
                where k.question=normalized_question and d.status='ready' and d.visibility='public'
                  and k.id::text=evidence->>'id'
                  and sha256(convert_to(c.content,'UTF8'))=k.chunk_digest and strpos(c.content,k.quote)>0
                  and (select count(*) from shoppilot_ticket.knowledge_answers k2 where k2.question=normalized_question)=1
                for share of k,d,c;
            if found then
                outcome := jsonb_build_object('state','resolved','text',a.answer,'citations',
                    jsonb_build_array(jsonb_build_object('document_id',a.document_id,'chunk_id',a.chunk_id,
                        'document_title',a.document_title)));
            end if;
        elsif not financial_denied and route in ('return_inquiry','refund_inquiry','refund_request') then
            outcome := shoppilot_ticket.financial_outcome(t,j,route,evidence);
        end if;
    end if;
    if outcome ? 'error' then return outcome; end if;
    if outcome is null then
        outcome := case when route in ('ambiguous','mixed') and j.clarification_round<2 then
            jsonb_build_object('state','waiting_customer','kind','details','text',
                'Please clarify the single question or action you need help with.')
        else jsonb_build_object('state','escalated','review',
            case when route in ('damaged','missing','unsupported') then 'support_remedy' else 'verify_facts' end,
            'reason','unsupported_or_incomplete','text','This issue needs further review. It has not been resolved.') end;
    end if;
    -- Part 4: restricted jobs never evaluate or publish financial outcomes.
    if financial_denied then
        outcome := jsonb_build_object('state','escalated','review','verify_facts',
            'reason','nonfinancial_scope','text','This request needs human review. No refund was issued.');
    end if;
    if outcome->>'state'='waiting_customer' and j.clarification_round>=2 then
        outcome := jsonb_build_object('state','escalated','review','verify_facts','reason','clarification_limit',
            'text','This issue needs further review. It has not been resolved.');
    end if;
    if not exists(select 1 from shoppilot_ticket.jobs where id=job and claim_token=token and status='running'
                  and lease_expires_at>clock_timestamp()) then
        raise exception 'Ticket claim expired' using errcode='40001';
    end if;
    disposition := (outcome->>'state')::public.ticket_status;
    insert into public.ticket_messages(ticket_id,sender_type,content,ai_job_id,clarification_kind,citations)
        values(t.id,'ai',outcome->>'text',job,outcome->>'kind',outcome->'citations') returning id into reply_id;
    if disposition='escalated' then
        insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action)
            values(t.id,job,outcome->>'review',
                jsonb_strip_nulls(jsonb_build_object('reason',outcome->>'reason','order_id',t.order_id,
                    'required_decision',outcome->>'review'))) returning id into escalation_id;
        insert into public.audit_logs(actor_type,action,resource,metadata)
            values('ai','ticket.escalated','public.escalations',jsonb_build_object('ticket_id',t.id,'job_id',job,
                'escalation_id',escalation_id,'reason',outcome->>'reason'));
    end if;
    result := jsonb_build_object('job_id',job,'attempt',j.attempt_count,'status',disposition,
        'message_id',reply_id,'escalation_id',escalation_id,'refund_decision_id',outcome->>'decision_id');
    digest := sha256(convert_to((result||jsonb_build_object('text',outcome->>'text','citations',outcome->'citations'))::text,'UTF8'));
    update shoppilot_ticket.jobs set status='succeeded',outcome=disposition::text,outcome_digest=digest,
        completed_at=clock_timestamp(),updated_at=clock_timestamp(),failure_code=null,claim_token=null,
        claimed_by=null,lease_expires_at=null,attempt_started_at=null where id=job;
    update public.tickets set status=disposition where id=t.id;
    audit_metadata := jsonb_build_object('ticket_id',t.id,'job_id',job,'message_id',reply_id,
        'previous_status','in_progress','new_status',disposition);
    insert into public.audit_logs(actor_type,action,resource,metadata)
        values('ai','ticket.ai_outcome','public.tickets',audit_metadata);
    return result||jsonb_build_object('digest',encode(digest,'hex'));
end;
$$;

-- ---------------------------------------------------------------------------
-- 12. Exact privileges. Replaced routines keep their effective ACLs; the new
--     administrative surface is granted to shoppilot_api only.
-- ---------------------------------------------------------------------------

revoke all on shoppilot_ticket.ticket_operations
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;

revoke execute on function
    shoppilot_ticket.inherit_work_scope(),
    shoppilot_ticket.reject_job_scope_change(),
    shoppilot_ticket.ticket_state_marker(uuid),
    shoppilot_ticket.handoff_request_digest(jsonb),
    shoppilot_ticket.normalize_message_body(text),
    shoppilot_ticket.ticket_resolution_block(uuid),
    shoppilot_ticket.latest_customer_input(uuid,uuid),
    shoppilot_ticket.admin_ticket_handoff_state(uuid,uuid),
    shoppilot_ticket.admin_takeover(uuid,uuid,uuid,text,text),
    shoppilot_ticket.admin_ticket_message(uuid,uuid,uuid,text,text,text,boolean),
    shoppilot_ticket.admin_return_to_ai(uuid,uuid,uuid,text,text,text,uuid),
    shoppilot_ticket.admin_ticket_operation(uuid,uuid,text,uuid,text,text,text,boolean,text,text,text,uuid),
    shoppilot_ticket.load_context(uuid,uuid),
    shoppilot_ticket.read_return_facts(uuid,uuid),
    shoppilot_ticket.submit_reply(uuid,uuid,uuid,uuid,text,uuid,boolean),
    shoppilot_ticket.complete(uuid,uuid,jsonb)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;

grant execute on function
    shoppilot_ticket.admin_ticket_handoff_state(uuid,uuid),
    shoppilot_ticket.admin_takeover(uuid,uuid,uuid,text,text),
    shoppilot_ticket.admin_ticket_message(uuid,uuid,uuid,text,text,text,boolean),
    shoppilot_ticket.admin_return_to_ai(uuid,uuid,uuid,text,text,text,uuid),
    shoppilot_ticket.admin_ticket_operation(uuid,uuid,text,uuid,text,text,text,boolean,text,text,text,uuid),
    shoppilot_ticket.ticket_resolution_block(uuid)
    to shoppilot_api;

grant execute on function shoppilot_ticket.submit_reply(uuid,uuid,uuid,uuid,text,uuid,boolean)
    to shoppilot_api;
grant execute on function shoppilot_ticket.load_context(uuid,uuid),
    shoppilot_ticket.read_return_facts(uuid,uuid),
    shoppilot_ticket.complete(uuid,uuid,jsonb)
    to shoppilot_ticket_worker;

commit;
