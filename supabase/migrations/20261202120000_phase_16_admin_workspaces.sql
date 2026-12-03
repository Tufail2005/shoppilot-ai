begin;

-- The API binds the verified JWT subject; SQL revalidates the account and role.
-- Both functions are read-only projections over private operational tables.
create function shoppilot_ticket.admin_document_list(
    p_actor uuid,
    p_limit integer,
    p_offset integer,
    p_status public.document_status,
    p_visibility public.document_visibility,
    p_id uuid
) returns jsonb language plpgsql stable security definer set search_path = ''
as $$
declare
    snapshot_at timestamptz := pg_catalog.statement_timestamp();
begin
    if p_actor is null or not exists (
        select 1 from public.profiles p join auth.users u on u.id = p.id
        where p.id = p_actor and p.role = 'admin'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= snapshot_at)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_limit is null or p_limit not between 1 and 50
       or p_offset is null or p_offset not between 0 and 100000 then
        raise exception 'Invalid pagination' using errcode = '22023';
    end if;

    return (
        with filtered as not materialized (
            select
                d.id,
                d.title,
                d.visibility,
                d.status,
                d.version,
                d.created_at,
                d.updated_at,
                d.failure_stage,
                case
                    when d.status <> 'processing' then null
                    when d.ingestion_expires_at is null then 'unclaimed'
                    when d.ingestion_expires_at > snapshot_at then 'live'
                    else 'expired'
                end as ingestion_claim
            from public.documents d
            where (p_status is null or d.status = p_status)
              and (p_visibility is null or d.visibility = p_visibility)
              and (p_id is null or d.id = p_id)
        ), page as (
            select *
            from filtered
            order by created_at desc, id
            limit p_limit offset p_offset
        )
        select pg_catalog.jsonb_build_object(
            'as_of', snapshot_at,
            'limit', p_limit,
            'offset', p_offset,
            'total', (select count(*) from filtered),
            'items', coalesce(
                (select pg_catalog.jsonb_agg(
                    pg_catalog.to_jsonb(page)
                    order by created_at desc, id)
                 from page),
                '[]'::jsonb)
        )
    );
end;
$$;

create function shoppilot_ticket.admin_ai_operations(p_actor uuid)
returns jsonb language plpgsql stable security definer set search_path = ''
as $$
declare
    snapshot_at timestamptz := pg_catalog.statement_timestamp();
    minute_at timestamptz := pg_catalog.date_trunc('minute', snapshot_at);
    day_at date := (snapshot_at at time zone 'America/Los_Angeles')::date;
begin
    if p_actor is null or not exists (
        select 1 from public.profiles p join auth.users u on u.id = p.id
        where p.id = p_actor and p.role = 'admin'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= snapshot_at)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    return (
        with active as (
            select
                j.ticket_id, j.generation, j.status, j.attempt_count,
                j.available_at, j.lease_expires_at, j.failure_code, j.updated_at
            from shoppilot_ticket.jobs j
            join public.tickets t on t.id = j.ticket_id
            where j.status in ('queued', 'running')
        ), queue as (
            select
                count(*) as active,
                count(*) filter (where status = 'queued' and available_at <= snapshot_at) as due_queued,
                count(*) filter (where status = 'queued' and available_at > snapshot_at) as delayed_queued,
                count(*) filter (where status = 'running' and lease_expires_at > snapshot_at) as running_live,
                count(*) filter (where status = 'running' and lease_expires_at <= snapshot_at) as running_expired
            from active
        ), paused as (
            select count(*) as paused
            from public.tickets t
            cross join lateral (
                select j.status from shoppilot_ticket.jobs j
                where j.ticket_id = t.id order by j.generation desc limit 1
            ) latest
            where t.assigned_to_type = 'ai' and t.status in ('open', 'in_progress')
              and latest.status in ('failed', 'cancelled')
        ), preview as (
            select *
            from active
            where (status = 'running' and lease_expires_at <= snapshot_at)
               or (status = 'queued' and available_at > snapshot_at)
            order by
                case when status = 'running' then 0 else 1 end,
                case when status = 'running' then lease_expires_at else available_at end,
                ticket_id
            limit 10
        ), budget as (
            select
                b.quota_group as scope,
                b.model,
                b.rpm,
                b.tpm,
                b.rpd,
                b.max_active,
                greatest(b.minute_start, minute_at) + interval '1 minute' as minute_resets_at,
                greatest(b.day_start, day_at) as pacific_day,
                ((greatest(b.day_start, day_at) + 1)::timestamp at time zone 'America/Los_Angeles') as day_resets_at,
                case when b.minute_start < minute_at then 0 else b.requests_minute end as requests_minute,
                case when b.minute_start < minute_at then 0 else b.tokens_minute end as charged_input_tokens_minute,
                case when b.day_start < day_at then 0 else b.requests_day end as requests_day,
                (select count(*) from shoppilot_guardrail.provider_permits p
                 where p.quota_group = b.quota_group and p.expires_at > snapshot_at) as active_permits,
                case
                    when b.cooldown_until = '-infinity'::timestamptz then 'none'
                    when b.cooldown_until > snapshot_at then 'active'
                    else 'expired'
                end as cooldown_state,
                nullif(b.cooldown_until, '-infinity'::timestamptz) as cooldown_until
            from shoppilot_guardrail.provider_budget b
        )
        select pg_catalog.jsonb_build_object(
            'as_of', snapshot_at,
            'queue', pg_catalog.to_jsonb(q) || pg_catalog.to_jsonb(p)
                || pg_catalog.jsonb_build_object(
                    'global_limit', c.global_limit,
                    'available_slots', case when c.global_limit is not null
                        then greatest(c.global_limit - q.active, 0) end,
                    'diagnostics', coalesce(
                        (select pg_catalog.jsonb_agg(
                            pg_catalog.to_jsonb(v)
                            order by
                                case when v.status = 'running' then 0 else 1 end,
                                case when v.status = 'running'
                                    then v.lease_expires_at else v.available_at end,
                                v.ticket_id)
                         from preview v),
                        '[]'::jsonb)
                ),
            'budgets', coalesce(
                (select pg_catalog.jsonb_agg(
                    pg_catalog.to_jsonb(budget) order by scope)
                 from budget),
                '[]'::jsonb)
        )
        from queue q
        cross join paused p
        left join shoppilot_guardrail.queue_policy c on c.singleton
    );
end;
$$;

alter function shoppilot_ticket.admin_document_list(
    uuid, integer, integer, public.document_status, public.document_visibility, uuid
) owner to postgres;
alter function shoppilot_ticket.admin_ai_operations(uuid) owner to postgres;

-- Smallest correction for banned or deleted bearer accounts: role checks in
-- the API cannot read auth.users directly, so this trusted probe answers only
-- whether the account behind a verified JWT is still active.
create function shoppilot_ticket.account_is_active(p_actor uuid) returns boolean
language sql stable security definer set search_path = '' as $$
    select p_actor is not null and exists (
        select 1 from public.profiles p join auth.users u on u.id = p.id
        where p.id = p_actor and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= pg_catalog.statement_timestamp())
    );
$$;

alter function shoppilot_ticket.account_is_active(uuid) owner to postgres;

revoke all on function shoppilot_ticket.admin_document_list(
    uuid, integer, integer, public.document_status, public.document_visibility, uuid
), shoppilot_ticket.admin_ai_operations(uuid), shoppilot_ticket.account_is_active(uuid)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;

grant execute on function shoppilot_ticket.admin_document_list(
    uuid, integer, integer, public.document_status, public.document_visibility, uuid
), shoppilot_ticket.admin_ai_operations(uuid), shoppilot_ticket.account_is_active(uuid)
    to shoppilot_api;

commit;
