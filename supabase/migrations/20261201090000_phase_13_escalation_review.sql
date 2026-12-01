-- Phase 13 Part 1: read-only administrator escalation review foundation.
--
-- Scope: closed review vocabulary, bounded queue ordering, and two narrow
-- read projections. No decision writer, no takeover, no continuation and no
-- financial change. The provider worker receives nothing new.
--
-- Forward-only. This file opens its own transaction because the migration
-- runner does not (same convention as Phase 12). ALTER TYPE ... ADD VALUE is
-- permitted inside a transaction on PostgreSQL 12+; the new label is not
-- referenced by any statement in this transaction.
--
-- Lock order documented for later parts (verified against Phase 12):
--   auth identities -> profiles -> orders -> tickets -> jobs -> escalations
--   -> refund decisions / evidence.
-- Read functions below take no row locks.

begin;

-- 1. Closed review vocabulary. "superseded" represents a proposal that is no
--    longer valid. Part 1 only detects staleness; later parts write the state
--    atomically. "resolved" stays as a legacy read-only value.
alter type public.escalation_status add value if not exists 'superseded';

-- 2. Administrator queue ordering: status filter, newest first, id tiebreak.
create index escalations_admin_queue
    on public.escalations(status, created_at desc, id)
    where ticket_id is not null;

-- 3. Whitelisted escalation review facts. One row per escalation; every field
--    is a validated scalar or a bounded nested object. Raw proposed_action,
--    claim tokens, payment/ledger/source references and model output are never
--    returned. Order facts come from the verified ticket relation, never from
--    proposed_action.
create function shoppilot_ticket.escalation_review_facts(target uuid)
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
    select jsonb_build_object(
        'escalation_id', e.id,
        'scope', case when e.ticket_id is null then 'conversation' else 'ticket' end,
        'type', e.type,
        'status', e.status,
        'created_at', e.created_at,
        'resolved_at', e.resolved_at,
        'resolved_by', e.resolved_by,
        'ticket_id', e.ticket_id,
        'ticket_job_id', e.ticket_job_id,
        'refund_decision_id', e.refund_decision_id,
        'proposal_is_object', coalesce(jsonb_typeof(e.proposed_action) = 'object', false),
        'proposal_bytes', octet_length(e.proposed_action::text),
        'proposed_required_decision', case when jsonb_typeof(e.proposed_action) = 'object'
            then e.proposed_action->>'required_decision' end,
        'proposed_reason', case when jsonb_typeof(e.proposed_action) = 'object'
            and e.proposed_action->>'reason' ~ '^[a-z][a-z0-9_]{0,63}$'
            then e.proposed_action->>'reason' end,
        'proposed_order_id', case when jsonb_typeof(e.proposed_action) = 'object'
            then e.proposed_action->>'order_id' end,
        'ticket_order_id', t.order_id,
        'ticket_status', t.status,
        'ticket_priority', t.priority,
        'ticket_subject', left(t.subject, 200),
        'ticket_assigned_to_type', t.assigned_to_type,
        'ticket_assigned_admin_id', t.assigned_admin_id,
        'ticket_created_at', t.created_at,
        'ticket_updated_at', t.updated_at,
        'job_generation', j.generation,
        'job_status', j.status,
        'job_outcome', j.outcome,
        'job_created_at', j.created_at,
        'job_completed_at', j.completed_at,
        'latest_generation', (
            select max(g.generation) from shoppilot_ticket.jobs g
            where g.ticket_id = e.ticket_id
        ),
        'decision_id', d.id,
        'decision_ticket_id', d.ticket_id,
        'decision_job_id', d.job_id,
        'decision_order_id', d.order_id,
        'decision_disposition', d.disposition,
        'decision_reason', d.reason,
        'decision_currency', d.currency,
        'calculated_amount', d.calculated_amount::text,
        'reserved_amount', d.reserved_amount::text,
        'settlement', d.settlement,
        'decided_at', d.decided_at,
        'facts_revision', d.facts_revision,
        'policy_id', d.policy_id,
        'policy_version', p.version,
        'order_status', o.status,
        'order_total', o.total::text,
        'order_created_at', o.created_at,
        'financial_mode_enabled', shoppilot_ticket.synthetic_enabled(),
        'message', case when m.id is null then null else jsonb_build_object(
            'id', m.id,
            'content', m.content,
            'citations', m.citations,
            'created_at', m.created_at
        ) end
    )
    from public.escalations e
    left join public.tickets t on t.id = e.ticket_id
    left join shoppilot_ticket.jobs j
        on j.id = e.ticket_job_id and j.ticket_id = e.ticket_id
    left join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id
    left join shoppilot_ticket.return_policies p
        on p.id = d.policy_id and p.origin = d.origin
    left join public.orders o on o.id = t.order_id
    left join public.ticket_messages m
        on m.ai_job_id = e.ticket_job_id
       and m.ticket_id = e.ticket_id
       and m.sender_type = 'ai'
       and not m.is_internal
    where e.id = target;
$$;

-- 4. Bounded, deterministic administrator queue. Parameters are validated in
--    the database as well as in the API schema. Count and page share one
--    statement, so the envelope cannot tear.
create function shoppilot_ticket.admin_escalation_queue(
    p_status text, p_type text, p_limit integer, p_offset integer
) returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare total bigint; items jsonb;
begin
    if p_status is null
       or p_status not in ('pending', 'approved', 'rejected', 'superseded', 'resolved')
       or (p_type is not null and p_type not in
           ('verify_facts', 'support_remedy', 'refund_decision', 'fulfillment_review'))
       or p_limit is null or p_limit not between 1 and 50
       or p_offset is null or p_offset not between 0 and 100000 then
        return jsonb_build_object('error', 'invalid');
    end if;

    select count(*) into total
    from public.escalations e
    where e.ticket_id is not null
      and e.status = p_status::public.escalation_status
      and (p_type is null or e.type = p_type);

    select coalesce(jsonb_agg(
               shoppilot_ticket.escalation_review_facts(page.id)
               - 'message' - 'ticket_subject'
               order by page.created_at desc, page.id
           ), '[]'::jsonb)
    into items
    from (
        select e.id, e.created_at
        from public.escalations e
        where e.ticket_id is not null
          and e.status = p_status::public.escalation_status
          and (p_type is null or e.type = p_type)
        order by e.created_at desc, e.id
        limit p_limit offset p_offset
    ) page;

    return jsonb_build_object('total', total, 'items', items);
end;
$$;

-- 5. Exact privileges: the API may read only these two projections. No table
--    grant on public.escalations or on any shoppilot_ticket table is added.
--    The worker keeps no human-review surface.
revoke execute on function shoppilot_ticket.escalation_review_facts(uuid),
    shoppilot_ticket.admin_escalation_queue(text, text, integer, integer)
    from public, anon, authenticated, service_role,
         shoppilot_api, shoppilot_ticket_worker;

grant execute on function shoppilot_ticket.escalation_review_facts(uuid),
    shoppilot_ticket.admin_escalation_queue(text, text, integer, integer)
    to shoppilot_api;

commit;
