begin;

-- The API binds the verified JWT subject; SQL revalidates the account and role.
create function shoppilot_ticket.admin_overview(p_actor uuid)
returns jsonb language plpgsql stable security definer set search_path = ''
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

    return (
        with tickets as (
            select pg_catalog.jsonb_build_object(
                'by_status', pg_catalog.jsonb_build_object(
                    'open', count(*) filter (where status = 'open'),
                    'in_progress', count(*) filter (where status = 'in_progress'),
                    'waiting_customer', count(*) filter (where status = 'waiting_customer'),
                    'escalated', count(*) filter (where status = 'escalated'),
                    'resolved', count(*) filter (where status = 'resolved'),
                    'closed', count(*) filter (where status = 'closed')),
                'by_assignment', pg_catalog.jsonb_build_object(
                    'ai', count(*) filter (where assigned_to_type = 'ai'
                        and status in ('open', 'in_progress', 'waiting_customer', 'escalated')),
                    'admin', count(*) filter (where assigned_to_type = 'admin'
                        and status in ('open', 'in_progress', 'waiting_customer', 'escalated')))) as counts
            from public.tickets
        ), pending as (
            select count(*) as total from public.escalations
            where ticket_id is not null and status = 'pending'
        ), preview as (
            select id, created_at from public.escalations
            where ticket_id is not null and status = 'pending'
            order by created_at desc, id limit 5
        ), queue as (
            select
                count(*) filter (where status = 'queued' and available_at <= snapshot_at) as due,
                count(*) filter (where status = 'queued' and available_at > snapshot_at) as delayed,
                count(*) filter (where status = 'running' and lease_expires_at > snapshot_at) as live,
                count(*) filter (where status = 'running' and lease_expires_at <= snapshot_at) as expired
            from shoppilot_ticket.jobs where status in ('queued', 'running')
        ), paused as (
            select count(*) as total
            from public.tickets t
            cross join lateral (
                select j.status from shoppilot_ticket.jobs j
                where j.ticket_id = t.id order by j.generation desc limit 1
            ) latest
            where t.assigned_to_type = 'ai' and t.status in ('open', 'in_progress')
              and latest.status in ('failed', 'cancelled')
        ), documents as (
            select pg_catalog.jsonb_build_object(
                'ready', count(*) filter (where status = 'ready'),
                'processing', count(*) filter (where status = 'processing'),
                'failed', count(*) filter (where status = 'failed')) as counts
            from public.documents
        )
        select pg_catalog.jsonb_build_object(
            'as_of', snapshot_at,
            'tickets', t.counts,
            'escalations', pg_catalog.jsonb_build_object(
                'pending', e.total, 'recent_pending', coalesce((
                    select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                        'id', id, 'created_at', created_at) order by created_at desc, id)
                    from preview
                ), '[]'::jsonb)),
            'jobs', pg_catalog.jsonb_build_object(
                'due_queued', q.due, 'delayed_queued', q.delayed,
                'running_live', q.live, 'running_expired', q.expired, 'paused', p.total),
            'documents', d.counts)
        from tickets t cross join pending e cross join queue q
        cross join paused p cross join documents d
    );
end;
$$;

alter function shoppilot_ticket.admin_overview(uuid) owner to postgres;
revoke all on function shoppilot_ticket.admin_overview(uuid)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;
grant execute on function shoppilot_ticket.admin_overview(uuid) to shoppilot_api;

commit;
