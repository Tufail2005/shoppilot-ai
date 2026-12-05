-- Phase 17 Part 3.1 workload isolation: the analytics cooldown also refuses to
-- start a full aggregate while the database is already executing customer
-- requests.
--
-- The 30-day aggregate reads roughly 600 MB and holds about one core for its
-- whole runtime on the reference corpus. Function settings cannot remove that
-- scan, so the measured isolation is temporal: do not start the aggregate when
-- other client backends in this database are already active. The signal is the
-- server's own activity view, so it is database-wide and shared by every API
-- process and administrator; no table, counter or background worker is added.
--
-- Three other active client backends on the four-vCPU reference host mean the
-- cores are committed and the aggregate would only displace customer work. A
-- rejected start does not consume the cooldown, so an explicit later retry is
-- admitted as soon as the load drops.
create or replace function shoppilot_guardrail.admit_analytics(subject uuid)
returns integer
language plpgsql security definer set search_path = '' as $$
declare
    sentinel constant uuid := '00000000-0000-0000-0000-000000000000';
    now_at timestamptz := pg_catalog.clock_timestamp();
    cooldown constant interval := interval '30 seconds';
    busy_backends constant integer := 3;
    existing timestamptz;
begin
    if subject is null
       or not shoppilot_ticket.account_is_active(subject)
       or not exists (
           select 1 from public.profiles p
           where p.id = subject and p.role = 'admin'
       ) then
        return -1;
    end if;
    -- -2 is "busy": the caller answers 503 with a short Retry-After. The check
    -- runs before the cooldown write, so a busy rejection never starts the
    -- window and never runs the aggregate.
    if (
        select count(*)
        from pg_catalog.pg_stat_activity a
        where a.datname = pg_catalog.current_database()
          and a.pid <> pg_catalog.pg_backend_pid()
          and a.backend_type = 'client backend'
          and a.state = 'active'
    ) >= busy_backends then
        return -2;
    end if;
    -- Serialize only the short check-and-set. The aggregate takes a separate
    -- try-lock so a report already running fails fast instead of queueing.
    perform pg_catalog.pg_advisory_xact_lock(1717, 3);
    delete from shoppilot_guardrail.request_windows w
    where w.operation = 'admin_analytics' and w.actor = sentinel
      and w.expires_at <= now_at;
    select max(w.expires_at) into existing
    from shoppilot_guardrail.request_windows w
    where w.operation = 'admin_analytics' and w.actor = sentinel;
    if existing is not null and existing > now_at then
        return greatest(1, pg_catalog.ceil(extract(epoch from existing - now_at))::integer);
    end if;
    insert into shoppilot_guardrail.request_windows(operation, actor, expires_at, used)
    values ('admin_analytics', sentinel, now_at + cooldown, 1);
    return 0;
end
$$;

alter function shoppilot_guardrail.admit_analytics(uuid) owner to postgres;
revoke all on function shoppilot_guardrail.admit_analytics(uuid)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;
grant execute on function shoppilot_guardrail.admit_analytics(uuid) to shoppilot_api;

-- The 30-day aggregate's distinct and percentile sorts spilled about 11 MiB
-- per run at the 16 MiB setting. On the reference corpus the measured 32 MiB
-- setting removes the spill entirely (0 temp files in 20 of 20 runs) and lowers
-- SQL p95 from 2937 to 2629 ms. One aggregate per database bounds the memory.
alter function shoppilot_ticket.admin_analytics(uuid, integer, date, date)
    set work_mem = '32MB';
