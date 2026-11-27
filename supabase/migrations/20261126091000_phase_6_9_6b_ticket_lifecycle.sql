-- Phase 6.9.6b: ticket lifecycle enforcement and updated_at maintenance.
--
-- The allowed transition matrix is the one defined in
-- docs/architecture.md -> "Ticket Lifecycle":
--
--     open             -> in_progress
--     in_progress      -> waiting_customer, resolved, escalated
--     waiting_customer -> open
--     escalated        -> open
--     resolved         -> closed, open
--     closed           -> (terminal)
--
-- Every other pair is rejected, including any transition out of
-- `closed`. A same-status update is not a transition and is allowed;
-- the application omits unchanged fields, so it normally never sends
-- one. The trigger is the single authoritative matrix: the service
-- layer maps the named constraint violation to HTTP 409 and does not
-- keep a second copy of the rules.
--
-- Concurrency: the row lock taken by UPDATE serializes concurrent
-- writers at READ COMMITTED; a waiter re-reads the committed row, so
-- the trigger always validates against the current status. This rejects
-- transitions that are invalid against current state. It does NOT
-- detect every stale client: two sequential valid transitions sent from
-- the same stale view can both succeed (e.g. open->in_progress, then a
-- queued in_progress->resolved). Optimistic version tokens are
-- deliberately deferred; see the 6.9.6 report.
--
-- updated_at is maintained for every writer, including direct database
-- updates that bypass the API, but only when a column actually changes.
--
-- Forward-only. This file opens its own transaction because the
-- migration runner does not (same as M3/M4).

begin;

create function private.set_ticket_updated_at()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    -- `new` is compared before it is overwritten, so a statement that
    -- changes no column does not move the timestamp.
    if new is not distinct from old then
        return new;
    end if;

    new.updated_at = now();
    return new;
end;
$$;

revoke execute
on function private.set_ticket_updated_at()
from public;

create trigger tickets_set_updated_at
    before update
    on public.tickets
    for each row
    execute function private.set_ticket_updated_at();

create function private.enforce_ticket_status_transition()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    if old.status = new.status then
        return new;
    end if;

    if (old.status = 'open' and new.status = 'in_progress')
       or (
           old.status = 'in_progress'
           and new.status in ('waiting_customer', 'resolved', 'escalated')
       )
       or (old.status = 'waiting_customer' and new.status = 'open')
       or (old.status = 'escalated' and new.status = 'open')
       or (old.status = 'resolved' and new.status in ('closed', 'open'))
    then
        return new;
    end if;

    raise exception
        'Invalid ticket status transition: % -> %', old.status, new.status
        using
            errcode = '23514',
            constraint = 'tickets_status_transition';
end;
$$;

revoke execute
on function private.enforce_ticket_status_transition()
from public;

create trigger tickets_enforce_status_transition
    before update of status
    on public.tickets
    for each row
    execute function private.enforce_ticket_status_transition();

do $$
begin
    if not exists (
        select 1
        from pg_enum e
        join pg_type t on t.oid = e.enumtypid
        join pg_namespace n on n.oid = t.typnamespace
        where n.nspname = 'public'
          and t.typname = 'ticket_status'
          and e.enumlabel = 'escalated'
    ) then
        raise exception 'ticket_status.escalated is missing (apply M6a first)';
    end if;

    if to_regprocedure('private.set_ticket_updated_at()') is null then
        raise exception 'private.set_ticket_updated_at() is missing';
    end if;

    if to_regprocedure('private.enforce_ticket_status_transition()') is null then
        raise exception 'private.enforce_ticket_status_transition() is missing';
    end if;

    if not exists (
        select 1
        from pg_trigger
        where tgrelid = 'public.tickets'::regclass
          and tgname = 'tickets_set_updated_at'
          and not tgisinternal
    ) then
        raise exception 'tickets_set_updated_at trigger is missing';
    end if;

    if not exists (
        select 1
        from pg_trigger
        where tgrelid = 'public.tickets'::regclass
          and tgname = 'tickets_enforce_status_transition'
          and not tgisinternal
    ) then
        raise exception 'tickets_enforce_status_transition trigger is missing';
    end if;
end
$$;

commit;
