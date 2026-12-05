begin;

-- Keep the restricted signature, owner and ACL installed by Part 1.
create or replace function shoppilot_ticket.admin_analytics(
    p_actor uuid, p_days integer, p_start date, p_end date
) returns jsonb
language plpgsql stable security definer
set search_path = ''
set timezone = 'UTC'
-- Preserve the bounded per-node memory budget from Part 1.
set work_mem = '16MB'
set plan_cache_mode = force_custom_plan
-- Sparse audit metadata makes range cardinality estimates too small for nested loops.
set enable_nestloop = off
as $$
declare
    snapshot_at timestamptz := pg_catalog.statement_timestamp();
    today date := snapshot_at::date;
    first_day date;
    last_bound date;
    start_at timestamptz;
    end_at timestamptz;
    worker_start timestamptz;
begin
    if not shoppilot_ticket.account_is_active(p_actor) or not exists (
        select 1 from public.profiles p where p.id = p_actor and p.role = 'admin'
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_days is null or p_days not in (1, 7, 30) or p_start is not null or p_end is not null then
        raise exception 'Invalid analytics range' using errcode = '22023';
    end if;
    first_day := today - p_days;
    last_bound := today;

    if not pg_catalog.pg_try_advisory_xact_lock(1717, 1) then
        raise exception 'Analytics busy' using errcode = '55P03';
    end if;

    start_at := first_day::timestamptz;
    end_at := last_bound::timestamptz;
    worker_start := greatest(start_at, snapshot_at - interval '720 hours');

    return (
        with
        days as (
            select first_day + n as day
            from pg_catalog.generate_series(0, last_bound - first_day - 1) as dates(n)
        ),
        admin_status as materialized (
            select
                case a.metadata ->> 'new_status'
                    when 'resolved' then 'ticket.resolved'
                    when 'open' then 'ticket.reopened'
                    else 'ticket.closed' end as kind,
                t.id as ticket_id,
                a.created_at as occurred_at
            from public.audit_logs a
            join public.tickets t
              on t.id = case when pg_catalog.pg_input_is_valid(a.metadata ->> 'ticket_id', 'uuid')
                             then (a.metadata ->> 'ticket_id')::uuid end
             and t.id::text = a.metadata ->> 'ticket_id'
            where a.resource = 'public.tickets' and a.action = 'ticket.updated'
              and a.actor_type = 'admin'
              and (a.metadata -> 'changed_fields') @> '["status"]'::jsonb
              and (a.metadata ->> 'previous_status', a.metadata ->> 'new_status')
                  in (('in_progress', 'resolved'), ('resolved', 'open'), ('resolved', 'closed'))
              and pg_catalog.isfinite(a.created_at)
              and a.created_at >= start_at and a.created_at < end_at
        ),
        ai_receipts_in_range as materialized (
            select
                a.metadata ->> 'ticket_id' as ticket_key,
                a.metadata ->> 'job_id' as job_key,
                a.metadata ->> 'message_id' as message_key,
                a.metadata ->> 'new_status' as outcome,
                a.created_at as occurred_at
            from public.audit_logs a
            where a.resource = 'public.tickets' and a.action = 'ticket.ai_outcome'
              and a.actor_type = 'ai' and a.actor_id is null
              and a.metadata ->> 'previous_status' = 'in_progress'
              and a.metadata ->> 'new_status' in ('resolved', 'waiting_customer', 'escalated')
              and a.metadata ->> 'ticket_id' is not null
              and a.metadata ->> 'job_id' is not null
              and a.metadata ->> 'message_id' is not null
              and pg_catalog.isfinite(a.created_at)
              and a.created_at >= start_at and a.created_at < end_at
        ),
        history_tickets as materialized (
            select ticket_id::text as ticket_key from admin_status where kind = 'ticket.resolved'
            union
            select ticket_key from ai_receipts_in_range
        ),
        earlier_ai_receipts as (
            select c.ticket_key, a.metadata ->> 'job_id' as job_key,
                a.metadata ->> 'message_id' as message_key,
                a.metadata ->> 'new_status' as outcome, a.created_at as occurred_at
            from history_tickets c
            join public.audit_logs a
              on a.metadata ->> 'ticket_id' = c.ticket_key and a.resource = 'public.tickets'
            where a.action = 'ticket.ai_outcome' and a.actor_type = 'ai' and a.actor_id is null
              and a.metadata ->> 'previous_status' = 'in_progress'
              and a.metadata ->> 'new_status' in ('resolved', 'waiting_customer', 'escalated')
              and pg_catalog.isfinite(a.created_at) and a.created_at < start_at
        ),
        -- Canonicalize each job once across range and candidate lifetime receipts.
        -- A later duplicate cannot move either a publication or a first resolution.
        ai_publications as materialized (
            select j.id as job_id, j.ticket_id, j.outcome, min(a.occurred_at) as created_at
            from (
                select * from ai_receipts_in_range
                union all
                select * from earlier_ai_receipts
            ) a
            join shoppilot_ticket.jobs j
              on j.id = case when pg_catalog.pg_input_is_valid(a.job_key, 'uuid') then a.job_key::uuid end
             and j.id::text = a.job_key and j.ticket_id::text = a.ticket_key
             and j.status = 'succeeded' and j.outcome = a.outcome
            join public.ticket_messages m on m.ai_job_id = j.id and m.ticket_id = j.ticket_id
             and m.id::text = a.message_key and m.sender_type = 'ai' and not m.is_internal
            group by j.id, j.ticket_id, j.outcome
        ),
        worker_audit as (
            select
                case a.action
                    when 'ticket_job.claimed' then 'job.claimed'
                    when 'ticket_job.retried' then 'job.retried'
                    when 'ticket_job.expired' then 'job.expired'
                    when 'ticket_job.failed' then 'job.failed'
                    else 'job.cancelled' end as kind,
                a.metadata ->> 'ticket_id' as ticket_key,
                a.metadata ->> 'job_id' as job_key
            from public.audit_logs a
            where a.actor_type = 'system' and a.actor_id is null
              and a.resource = 'shoppilot_ticket.jobs'
              and a.action in ('ticket_job.claimed', 'ticket_job.retried', 'ticket_job.expired',
                               'ticket_job.failed', 'ticket_job.cancelled')
              and pg_catalog.isfinite(a.created_at)
              and (case a.action
                     when 'ticket_job.claimed' then not (a.metadata ? 'code')
                     when 'ticket_job.expired' then a.metadata ->> 'code' = 'lease_expired'
                     when 'ticket_job.cancelled'
                         then a.metadata ->> 'code' in ('ticket_changed', 'authorization_revoked')
                     else a.metadata ->> 'code' in ('provider_rate_limit', 'provider_transport',
                          'provider_capacity', 'database_unavailable', 'deadline_exceeded',
                          'evidence_changed', 'shutdown', 'internal_error', 'lease_expired') end)
               and a.created_at >= start_at and a.created_at < end_at
        ),
        worker_keys as (
            select kind, ticket_key, job_key, count(*) as events
            from worker_audit group by kind, ticket_key, job_key
        ),
        job_events as materialized (
            select w.kind, w.job_key, w.events
            from worker_keys w
            join public.tickets t
              on t.id = case when pg_catalog.pg_input_is_valid(w.ticket_key, 'uuid') then w.ticket_key::uuid end
             and t.id::text = w.ticket_key
            cross join lateral (
                select case when pg_catalog.pg_input_is_valid(w.job_key, 'uuid') then w.job_key::uuid end as id
            ) parsed
            left join shoppilot_ticket.jobs j on j.id = parsed.id
            where parsed.id::text = w.job_key and (j.id is null or j.ticket_id = t.id)
        ),
        resolution_events as materialized (
            select ticket_id, occurred_at as created_at, 'admin'::text as actor
            from admin_status where kind = 'ticket.resolved'
            union all
            select ticket_id, created_at, 'ai' from ai_publications
            where outcome = 'resolved' and created_at >= start_at
        ),
        candidate_tickets as materialized (
            select distinct ticket_id from resolution_events
        ),
        earlier_admin_resolution as (
            select c.ticket_id, a.created_at as occurred_at
            from candidate_tickets c
            join public.audit_logs a
              on a.metadata ->> 'ticket_id' = c.ticket_id::text and a.resource = 'public.tickets'
            where a.action = 'ticket.updated' and a.actor_type = 'admin'
              and (a.metadata -> 'changed_fields') @> '["status"]'::jsonb
              and a.metadata ->> 'previous_status' = 'in_progress'
              and a.metadata ->> 'new_status' = 'resolved'
               and pg_catalog.isfinite(a.created_at) and a.created_at < start_at
        ),
        earlier_resolved as (
            select ticket_id from earlier_admin_resolution
            union
            select ticket_id from ai_publications where outcome = 'resolved' and created_at < start_at
        ),
        resolved_in_range as materialized (
            select r.ticket_id, r.created_at as resolved_at,
                bool_or(r.actor = 'admin') as admin_at_min,
                bool_or(r.actor = 'ai') as ai_at_min, count(*) as resolutions_at_min
            from (
                select e.*, min(e.created_at) over (partition by e.ticket_id) as first_at
                from resolution_events e
                where not exists (select 1 from earlier_resolved h where h.ticket_id = e.ticket_id)
            ) r
            where r.created_at = r.first_at
            group by r.ticket_id, r.created_at
        ),
        ticket_base as materialized (
            select t.customer_id, t.created_at, r.*
            from public.tickets t join resolved_in_range r on r.ticket_id = t.id
        ),
        created_with_ai as (
            select distinct b.ticket_id
            from ticket_base b
            join public.audit_logs a on a.metadata ->> 'ticket_id' = b.ticket_id::text
              and a.resource = 'public.tickets' and a.action = 'ticket.created'
              and a.created_at = b.created_at
            join shoppilot_ticket.jobs j
              on j.id = case when pg_catalog.pg_input_is_valid(a.metadata ->> 'job_id', 'uuid')
                             then (a.metadata ->> 'job_id')::uuid end
             and j.id::text = a.metadata ->> 'job_id' and j.ticket_id = b.ticket_id
             and j.generation = 1 and j.source = 'created'
            where a.actor_type = 'customer' and a.actor_id = b.customer_id
              and a.metadata ->> 'status' = 'open'
              and a.metadata ->> 'assigned_to_type' = 'ai'
              and a.metadata ->> 'job_status' = 'queued'
              and pg_catalog.isfinite(a.created_at)
        ),
        lifecycle as (
            select r.ticket_id, bool_or(a.created_at < r.resolved_at) as prior,
                bool_or(a.created_at = r.resolved_at) as tie
            from resolved_in_range r
            join public.audit_logs a
              on a.metadata ->> 'ticket_id' = r.ticket_id::text and a.resource = 'public.tickets'
             and a.created_at <= r.resolved_at
            where a.action = 'ticket.updated' and a.actor_type = 'admin'
              and (a.metadata -> 'changed_fields') @> '["status"]'::jsonb
              and a.metadata ->> 'previous_status' = 'resolved'
              and a.metadata ->> 'new_status' in ('open', 'closed')
              and pg_catalog.isfinite(a.created_at)
            group by r.ticket_id
        ),
        human_actions as (
            select x.ticket_id, min(x.action_at) as first_action_at
            from (
                select d.ticket_id, d.decided_at as action_at
                from resolved_in_range r
                join shoppilot_ticket.escalation_decisions d on d.ticket_id = r.ticket_id
                  and d.decided_at <= r.resolved_at
                union all
                select o.ticket_id, o.created_at
                from resolved_in_range r
                join shoppilot_ticket.ticket_operations o on o.ticket_id = r.ticket_id
                  and o.created_at <= r.resolved_at
                left join public.ticket_messages m on m.id = o.message_id
                  and m.ticket_id = o.ticket_id and m.sender_type = 'admin' and not m.is_internal
                where (o.operation in ('takeover', 'return_to_ai')
                       or (o.operation = 'admin_message' and m.id is not null))
                  and pg_catalog.isfinite(o.created_at)
            ) x
            group by x.ticket_id
        ),
        ticket_facts as (
            select b.ticket_id, b.created_at, c.ticket_id is not null as created_with_ai, b.resolved_at,
                b.admin_at_min, b.ai_at_min, b.resolutions_at_min,
                coalesce(lc.prior, false) as prior_lifecycle,
                coalesce(lc.tie, false) as tie_lifecycle,
                h.first_action_at as first_human_action_at
            from ticket_base b
            left join created_with_ai c on c.ticket_id = b.ticket_id
            left join lifecycle lc on lc.ticket_id = b.ticket_id
            left join human_actions h on h.ticket_id = b.ticket_id
        ),
        ticket_activity as materialized (
            select day, count(*) filter (where event = 'created') as created,
                count(*) filter (where event = 'resolved') as resolved,
                count(*) filter (where event = 'open') as reopened,
                count(*) filter (where event = 'closed') as closed
            from (
                select created_at::date as day, 'created'::text as event
                from public.tickets
                where created_at >= start_at and created_at < end_at
                union all
                select created_at::date, 'resolved' from resolution_events
                union all
                select occurred_at::date,
                    case kind when 'ticket.reopened' then 'open' else 'closed' end
                from admin_status where kind in ('ticket.reopened', 'ticket.closed')
            ) events group by grouping sets ((), (day))
        ),
        first_resolution as (
            select f.ticket_id, f.created_at, f.resolved_at,
                case
                    when f.first_human_action_at < f.resolved_at
                      or (f.admin_at_min and not (f.admin_at_min and f.ai_at_min))
                        then 'human_involved'
                    when f.created_with_ai and not f.prior_lifecycle
                      and f.resolutions_at_min = 1 and not f.tie_lifecycle
                      and not f.admin_at_min
                      and f.first_human_action_at is distinct from f.resolved_at
                      and f.created_at < f.resolved_at then 'ai_only'
                    else 'unknown'
                end as attribution,
                case
                    when f.created_at is null then 'missing_creation'
                    when not pg_catalog.isfinite(f.created_at)
                      or f.resolved_at < f.created_at then 'invalid_duration'
                    when f.prior_lifecycle then 'earlier_resolution_unobserved'
                end as excluded,
                case when pg_catalog.isfinite(f.created_at)
                       and f.resolved_at >= f.created_at and not f.prior_lifecycle
                    then extract(epoch from f.resolved_at - f.created_at) end as elapsed
            from ticket_facts f
        ),
        resolution_stats as (
            select resolved_at::date as day, count(*) as first_resolved,
                count(*) filter (where attribution = 'ai_only') as ai_only,
                count(*) filter (where attribution = 'human_involved') as human_involved,
                count(*) filter (where attribution = 'unknown') as unknown,
                pg_catalog.jsonb_build_object(
                    'n', count(elapsed),
                    'missing_creation', count(*) filter (where excluded = 'missing_creation'),
                    'invalid_duration', count(*) filter (where excluded = 'invalid_duration'),
                    'earlier_resolution_unobserved',
                        count(*) filter (where excluded = 'earlier_resolution_unobserved'),
                    'median_seconds', round((percentile_cont(0.5) within group (order by elapsed))::numeric, 3),
                    'p90_seconds', round((percentile_cont(0.9) within group (order by elapsed))::numeric, 3)
                ) as resolution_time
            from first_resolution group by grouping sets ((), (resolved_at::date))
        ),
        review_events as (
            select e.created_at::date as day, e.ticket_id, 'proposal'::text as event,
                null::numeric as elapsed
            from public.escalations e
            where e.ticket_id is not null and e.created_at >= start_at and e.created_at < end_at
            union all
            select d.decided_at::date, d.ticket_id, d.outcome,
                case when pg_catalog.isfinite(e.created_at) and d.decided_at >= e.created_at
                    then extract(epoch from d.decided_at - e.created_at) end
            from shoppilot_ticket.escalation_decisions d
            join public.escalations e on e.id = d.escalation_id and e.ticket_id = d.ticket_id
            where d.decided_at >= start_at and d.decided_at < end_at
              and (d.action, d.outcome) in (('approve', 'approved'), ('reject', 'rejected'),
                                           ('acknowledge', 'acknowledged'))
            union all
            select min(a.created_at)::date, e.ticket_id, 'superseded', null::numeric
            from public.audit_logs a join public.escalations e on e.id = case
                when pg_catalog.pg_input_is_valid(a.metadata ->> 'escalation_id', 'uuid')
                then (a.metadata ->> 'escalation_id')::uuid end
            where a.created_at >= start_at and a.created_at < end_at
              and a.action = 'escalation.superseded' and a.resource = 'public.escalations'
              and a.actor_type = 'system' and a.actor_id is null
              and e.id::text = a.metadata ->> 'escalation_id'
              and e.ticket_id::text = a.metadata ->> 'ticket_id'
              and e.ticket_job_id::text = a.metadata ->> 'job_id'
              and a.metadata ->> 'from_status' = 'pending'
              and a.metadata ->> 'to_status' = 'superseded'
            group by e.id, e.ticket_id
        ),
        review_stats as (
            select day, count(*) filter (where event = 'proposal') as proposals,
                count(distinct ticket_id) filter (where event = 'proposal') as unique_tickets,
                count(*) filter (where event = 'approved') as approved,
                count(*) filter (where event = 'rejected') as rejected,
                count(*) filter (where event = 'acknowledged') as acknowledged,
                count(*) filter (where event = 'superseded') as superseded,
                pg_catalog.jsonb_build_object(
                    'n', count(elapsed),
                    'excluded', count(*) filter (where event in ('approved', 'rejected', 'acknowledged')
                        and elapsed is null),
                    'median_seconds', round((percentile_cont(0.5) within group (order by elapsed))::numeric, 3),
                    'p90_seconds', round((percentile_cont(0.9) within group (order by elapsed))::numeric, 3)
                ) as decision_time
            from review_events group by grouping sets ((), (day))
        ),
        human_events as (
            select o.created_at::date as day, o.ticket_id, o.operation as event
            from shoppilot_ticket.ticket_operations o
            left join public.ticket_messages m on m.id = o.message_id and m.ticket_id = o.ticket_id
                and m.sender_type = 'admin' and not m.is_internal
            where o.created_at >= start_at and o.created_at < end_at
              and (o.operation in ('takeover', 'return_to_ai') or m.id is not null)
            union all
            select day, ticket_id, event from review_events
            where event in ('approved', 'rejected', 'acknowledged')
            union all
            select occurred_at::date, ticket_id, 'resolved' from admin_status where kind = 'ticket.resolved'
        ),
        human_stats as (
            select day, count(distinct ticket_id) as tickets_with_action,
                count(*) filter (where event = 'takeover') as takeovers,
                count(*) filter (where event = 'admin_message') as public_replies,
                count(*) filter (where event = 'return_to_ai') as returns_to_ai
            from human_events group by grouping sets ((), (day))
        ),
        worker as (
            select j.created as retained_jobs_created, j.claimed as retained_jobs_first_claimed,
                p.succeeded, p.resolved, p.waiting_customer, p.escalated,
                terminal.failed, terminal.cancelled, e.claim_events, e.retry_scheduled_events,
                e.lease_expiry_recovery_events
            from (
                select count(*) filter (where created_at >= start_at and created_at < end_at) as created,
                    count(*) filter (where started_at >= start_at and started_at < end_at) as claimed
                from shoppilot_ticket.jobs
                where (created_at >= start_at and created_at < end_at)
                   or (started_at >= start_at and started_at < end_at)
            ) j
            cross join (
                select count(*) as succeeded,
                    count(*) filter (where outcome = 'resolved') as resolved,
                    count(*) filter (where outcome = 'waiting_customer') as waiting_customer,
                    count(*) filter (where outcome = 'escalated') as escalated
                from ai_publications
                where created_at >= start_at
            ) p
            cross join (
                select count(distinct job_key) filter (where kind = 'job.failed') as failed,
                    count(distinct job_key) filter (where kind = 'job.cancelled') as cancelled
                from job_events
                where kind in ('job.failed', 'job.cancelled')
            ) terminal
            cross join (
                select coalesce(sum(events) filter (where kind = 'job.claimed'), 0) as claim_events,
                    coalesce(sum(events) filter (where kind = 'job.retried'), 0) as retry_scheduled_events,
                    coalesce(sum(events) filter (where kind = 'job.expired'), 0) as lease_expiry_recovery_events
                from job_events
                where kind in ('job.claimed', 'job.retried', 'job.expired')
            ) e
        ),
        chat_activity as (
            select m.created_at::date as day, false as created,
                case when m.reply_to_message_id is not null then m.conversation_id end as turn_conversation,
                case when m.reply_to_message_id is not null and pg_catalog.jsonb_typeof(m.citations) = 'array'
                    then pg_catalog.jsonb_array_length(m.citations) > 0 else false end as cited,
                f.rating
            from public.messages m
            left join public.feedback f on f.message_id = m.id
            where m.role = 'assistant' and m.created_at >= start_at and m.created_at < end_at
            union all
            select c.created_at::date, true, null, false, null
            from public.conversations c where c.created_at >= start_at and c.created_at < end_at
        ),
        chat_counts as (
            select day, count(*) filter (where created) as conversations_created,
                count(turn_conversation) as completed_turns,
                count(distinct turn_conversation) as conversations_with_completed_turns,
                count(*) filter (where cited) as cited_replies,
                count(*) filter (where not created) as eligible,
                count(rating) as rated,
                count(*) filter (where rating = 1) as positive,
                count(*) filter (where rating = -1) as negative
            from chat_activity group by grouping sets ((), (day))
        ),
        chat as (
            select day, conversations_created, completed_turns, conversations_with_completed_turns,
                round(completed_turns::numeric / nullif(conversations_with_completed_turns, 0), 6)
                    as average_completed_turns,
                cited_replies, round(cited_replies::numeric / nullif(completed_turns, 0), 6) as citation_share,
                pg_catalog.jsonb_build_object('eligible', eligible, 'rated', rated, 'positive', positive,
                    'negative', negative, 'positive_share', round(positive::numeric / nullif(rated, 0), 6),
                    'rated_share', round(rated::numeric / nullif(eligible, 0), 6)) as feedback
            from chat_counts
        ),
        tool_rows as (
            select tool_name, latency_ms, status, result ->> 'outcome' as outcome,
                pg_catalog.isfinite(completed_at) is true and completed_at >= created_at as valid_completion,
                case when ticket_job_id is not null then 'ticket_investigation'
                     when conversation_id is null then 'ticket_confirmation' else 'chat' end as scope
            from public.tool_runs
            where created_at >= start_at and created_at < end_at and ticket_job_id is null
            union all
            select tool_name, latency_ms, status, result ->> 'outcome',
                pg_catalog.isfinite(completed_at) is true and completed_at >= created_at,
                'ticket_investigation'
            from public.tool_runs
            where created_at >= worker_start and created_at < end_at and ticket_job_id is not null
        ),
        tool_classes as materialized (
            select scope, tool_name, latency_ms, outcome,
                (case scope
                    when 'chat' then tool_name in ('search_products', 'list_orders', 'get_order',
                        'list_tickets', 'get_ticket', 'check_return_policy', 'calculate_refund')
                        and outcome in ('ok', 'empty', 'incomplete', 'invalid_input', 'denied', 'not_found',
                            'ambiguous', 'unsupported', 'unavailable', 'timeout', 'cancelled')
                    when 'ticket_confirmation' then tool_name = 'create_ticket'
                        and outcome in ('created', 'replayed', 'invalid_input', 'denied', 'not_found',
                            'ambiguous', 'unsupported', 'unavailable', 'timeout', 'cancelled')
                    else tool_name in ('get_order', 'search_products', 'retrieve_public', 'load_financial_facts',
                        'check_return_policy', 'calculate_refund')
                        and outcome in ('ok', 'empty', 'incomplete', 'denied', 'unavailable', 'timeout')
                 end) and valid_completion and status = case when outcome in
                    ('ok', 'empty', 'incomplete', 'created', 'replayed')
                    then 'success'::public.tool_run_status else 'failed'::public.tool_run_status end as valid
            from tool_rows
        ),
        tool_stats as (
            select scope, tool_name as tool,
                count(*) filter (where valid is not true) as excluded,
                count(*) filter (where valid) as recorded,
                count(*) filter (where valid and outcome in ('ok', 'empty', 'incomplete', 'created', 'replayed')) as successes,
                count(*) filter (where valid and outcome in ('unavailable', 'timeout')) as issues,
                count(latency_ms) filter (where valid) as latency_n,
                round(avg(latency_ms) filter (where valid), 3) as mean_ms,
                percentile_cont(array[0.5, 0.95]::double precision[])
                    within group (order by latency_ms) filter (where valid) as percentiles,
                pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
                    'ok', nullif(count(*) filter (where valid and outcome = 'ok'), 0),
                    'empty', nullif(count(*) filter (where valid and outcome = 'empty'), 0),
                    'incomplete', nullif(count(*) filter (where valid and outcome = 'incomplete'), 0),
                    'created', nullif(count(*) filter (where valid and outcome = 'created'), 0),
                    'replayed', nullif(count(*) filter (where valid and outcome = 'replayed'), 0),
                    'invalid_input', nullif(count(*) filter (where valid and outcome = 'invalid_input'), 0),
                    'denied', nullif(count(*) filter (where valid and outcome = 'denied'), 0),
                    'not_found', nullif(count(*) filter (where valid and outcome = 'not_found'), 0),
                    'ambiguous', nullif(count(*) filter (where valid and outcome = 'ambiguous'), 0),
                    'unsupported', nullif(count(*) filter (where valid and outcome = 'unsupported'), 0),
                    'unavailable', nullif(count(*) filter (where valid and outcome = 'unavailable'), 0),
                    'timeout', nullif(count(*) filter (where valid and outcome = 'timeout'), 0),
                    'cancelled', nullif(count(*) filter (where valid and outcome = 'cancelled'), 0)
                )) as outcomes
            from tool_classes group by scope, tool_name
        ),
        daily as (
            select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                'date', d.day, 'partial', false,
                'tickets_created', coalesce(t.created, 0),
                'first_recorded_resolved', coalesce(r.first_resolved, 0),
                'resolution_events', coalesce(t.resolved, 0), 'reopen_events', coalesce(t.reopened, 0),
                'close_events', coalesce(t.closed, 0),
                'resolution_time', coalesce(r.resolution_time,
                    '{"n":0,"missing_creation":0,"invalid_duration":0,"earlier_resolution_unobserved":0,"median_seconds":null,"p90_seconds":null}'::jsonb),
                'escalation_proposals', coalesce(e.proposals, 0),
                'unique_escalated_tickets', coalesce(e.unique_tickets, 0), 'approved', coalesce(e.approved, 0),
                'rejected', coalesce(e.rejected, 0), 'acknowledged', coalesce(e.acknowledged, 0),
                'superseded', coalesce(e.superseded, 0), 'takeovers', coalesce(h.takeovers, 0),
                'public_replies', coalesce(h.public_replies, 0), 'returns_to_ai', coalesce(h.returns_to_ai, 0),
                'conversations_created', coalesce(c.conversations_created, 0),
                'completed_turns', coalesce(c.completed_turns, 0),
                'conversations_with_completed_turns', coalesce(c.conversations_with_completed_turns, 0),
                'average_completed_turns', c.average_completed_turns, 'cited_replies', coalesce(c.cited_replies, 0),
                'citation_share', c.citation_share, 'feedback', coalesce(c.feedback,
                    '{"eligible":0,"rated":0,"positive":0,"negative":0,"positive_share":null,"rated_share":null}'::jsonb)
            ) order by d.day) as rows
            from days d left join ticket_activity t on t.day = d.day
            left join resolution_stats r on r.day = d.day left join review_stats e on e.day = d.day
            left join human_stats h on h.day = d.day left join chat c on c.day = d.day
        )
        select pg_catalog.jsonb_build_object(
            'range', pg_catalog.jsonb_build_object('selection', p_days::text || 'd',
                'timezone', 'UTC', 'start_at', start_at, 'end_at', end_at, 'as_of', snapshot_at,
                'partial_last_day', false),
            'tickets', pg_catalog.jsonb_build_object('created', t.created, 'first_recorded_resolved', r.first_resolved,
                'resolution_events', t.resolved, 'reopen_events', t.reopened, 'close_events', t.closed,
                'resolution_time', r.resolution_time),
            'attribution', pg_catalog.jsonb_build_object('total', r.first_resolved, 'ai_only', r.ai_only,
                'human_involved', r.human_involved, 'unknown', r.unknown,
                'ai_only_share', round(r.ai_only::numeric / nullif(r.first_resolved, 0), 6),
                'human_involved_share', round(r.human_involved::numeric / nullif(r.first_resolved, 0), 6),
                'unknown_share', round(r.unknown::numeric / nullif(r.first_resolved, 0), 6),
                'known_share', round((r.ai_only + r.human_involved)::numeric / nullif(r.first_resolved, 0), 6)),
            'escalations', pg_catalog.to_jsonb(e) - 'day', 'human', pg_catalog.to_jsonb(h) - 'day',
            'worker', pg_catalog.to_jsonb(w), 'chat', pg_catalog.to_jsonb(c) - 'day',
            'daily', coalesce(daily.rows, '[]'::jsonb),
            'tools', pg_catalog.jsonb_build_object(
                'worker_window', case when worker_start < end_at then
                    pg_catalog.jsonb_build_object('start_at', worker_start, 'end_at', end_at) end,
                'excluded_unclassifiable', (select coalesce(sum(excluded), 0) from tool_stats),
                'groups', (select coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                    'scope', scope, 'tool', tool, 'recorded', recorded, 'latency_n', latency_n,
                    'success_share', round(successes::numeric / nullif(recorded, 0), 6),
                    'operational_issue_share', round(issues::numeric / nullif(recorded, 0), 6),
                    'mean_ms', mean_ms, 'median_ms', round(percentiles[1]::numeric, 3),
                    'p95_ms', round(percentiles[2]::numeric, 3), 'outcomes', outcomes
                ) order by scope, tool), '[]'::jsonb) from tool_stats where recorded > 0)),
            'provider', '{"status":"unavailable","reason":"no_durable_provider_history"}'::jsonb,
            'coverage', '{
                "ticket_creation":{"status":"full","reason_codes":["retained_rows"],"source_phase":0,"covered_from":null},
                "resolution":{"status":"limited","reason_codes":["recorded_transitions","legacy_gaps"],"source_phase":6,"covered_from":null},
                "escalations":{"status":"limited","reason_codes":["ticket_linked","recorded_receipts"],"source_phase":12,"covered_from":null},
                "human":{"status":"limited","reason_codes":["recorded_receipts"],"source_phase":13,"covered_from":null},
                "worker":{"status":"limited","reason_codes":["retained_rows","audit_events"],"source_phase":12,"covered_from":null},
                "chat":{"status":"limited","reason_codes":["retained_rows","linked_replies"],"source_phase":7,"covered_from":null},
                "feedback":{"status":"limited","reason_codes":["current_ratings"],"source_phase":7,"covered_from":null},
                "tools":{"status":"limited","reason_codes":["best_effort","worker_retention"],"source_phase":11,"covered_from":null},
                "provider":{"status":"unavailable","reason_codes":["no_durable_provider_history"],"source_phase":14,"covered_from":null},
                "security":{"status":"unavailable","reason_codes":["no_unified_security_ledger"],"source_phase":null,"covered_from":null}
            }'::jsonb
        )
        from ticket_activity t cross join resolution_stats r cross join review_stats e
        cross join human_stats h cross join worker w cross join chat c cross join daily
        where t.day is null and r.day is null and e.day is null and h.day is null and c.day is null
    );
end
$$;

commit;
