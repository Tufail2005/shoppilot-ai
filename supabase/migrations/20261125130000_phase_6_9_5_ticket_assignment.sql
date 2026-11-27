-- Phase 6.9.5: single ticket assignment model + automatic AI assignment.
--
-- Before this migration public.tickets carried two unrelated assignment
-- columns: `assigned_to` (profiles, used by the API) and
-- `assigned_agent_id` (auth.users, used only by the seed). New tickets
-- were never assigned. This migration replaces both with one model:
--
--   assigned_to_type : ai | admin   (NOT NULL, default 'ai')
--   assigned_admin_id: nullable profiles FK, only for admin assignment
--
-- Pre-flight inventory (read-only, run before applying):
--
--   select t.id, t.assigned_to, p.role as assigned_to_role,
--          t.assigned_agent_id, ap.role as assigned_agent_role
--   from public.tickets t
--   left join public.profiles p on p.id = t.assigned_to
--   left join public.profiles ap on ap.id = t.assigned_agent_id
--   where t.assigned_to is not null or t.assigned_agent_id is not null
--   order by t.id;
--
-- Backfill precedence: a legacy value that resolves to an admin profile
-- is preserved; `assigned_to` wins when both columns point at different
-- admins; every other legacy assignment becomes AI. No ticket is
-- deleted and no assignment column value is used after the drop.
--
-- Forward-only. The whole file is one transaction.

begin;

create type public.ticket_assignee_type as enum ('ai', 'admin');

alter table public.tickets
    add column assigned_to_type public.ticket_assignee_type
        not null default 'ai',
    add column assigned_admin_id uuid;

-- Report legacy rows that will not keep a human assignment.
do $$
declare
    r record;
begin
    for r in
        select t.id, t.assigned_to, t.assigned_agent_id
        from public.tickets t
        where (t.assigned_to is not null or t.assigned_agent_id is not null)
          and not exists (
              select 1
              from public.profiles p
              where p.id in (t.assigned_to, t.assigned_agent_id)
                and p.role = 'admin'
          )
        order by t.id
    loop
        raise notice
            'ticket %: legacy assignment does not resolve to an admin; '
            'migrating to ai (assigned_to=%, assigned_agent_id=%)',
            r.id, r.assigned_to, r.assigned_agent_id;
    end loop;

    for r in
        select t.id, t.assigned_to, t.assigned_agent_id
        from public.tickets t
        where t.assigned_to is not null
          and t.assigned_agent_id is not null
          and t.assigned_to <> t.assigned_agent_id
        order by t.id
    loop
        raise notice
            'ticket %: conflicting legacy assignments; assigned_to takes '
            'precedence (assigned_to=%, assigned_agent_id=%)',
            r.id, r.assigned_to, r.assigned_agent_id;
    end loop;
end;
$$;

-- Preserve valid human assignments; everything else stays the AI default.
update public.tickets t
set assigned_to_type = 'admin',
    assigned_admin_id = t.assigned_to
where t.assigned_to is not null
  and exists (
      select 1
      from public.profiles p
      where p.id = t.assigned_to
        and p.role = 'admin'
  );

update public.tickets t
set assigned_to_type = 'admin',
    assigned_admin_id = t.assigned_agent_id
where t.assigned_to_type = 'ai'
  and t.assigned_agent_id is not null
  and exists (
      select 1
      from public.profiles p
      where p.id = t.assigned_agent_id
        and p.role = 'admin'
  );

alter table public.tickets
    add constraint tickets_assigned_admin_id_fkey
        foreign key (assigned_admin_id)
        references public.profiles(id)
        on delete restrict;

alter table public.tickets
    add constraint tickets_assignment_consistency check (
        (assigned_to_type = 'ai' and assigned_admin_id is null)
        or
        (assigned_to_type = 'admin' and assigned_admin_id is not null)
    );

-- Admin assignment validation. The advisory lock serializes this check
-- with administrator role changes (see the profiles trigger below): at
-- READ COMMITTED (the server default) an assignment and a demotion for
-- the same profile can never both commit against stale state. Advisory
-- locks need no table privilege, so the restricted application role can
-- keep inserting tickets.
create function private.enforce_ticket_admin_assignee()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
declare
    assignee_role public.user_role;
begin
    if new.assigned_to_type = 'admin'
       and new.assigned_admin_id is not null
    then
        perform pg_advisory_xact_lock(
            695, hashtext(new.assigned_admin_id::text)
        );

        select role into assignee_role
        from public.profiles
        where id = new.assigned_admin_id;

        if assignee_role is distinct from 'admin' then
            raise exception 'Ticket admin assignee must be an administrator'
                using errcode = '23514';
        end if;
    end if;

    return new;
end;
$$;

revoke execute
on function private.enforce_ticket_admin_assignee()
from public;

create trigger tickets_require_admin_assignee
    before insert or update of assigned_to_type, assigned_admin_id
    on public.tickets
    for each row
    execute function private.enforce_ticket_admin_assignee();

-- An administrator with assigned tickets cannot be demoted. Reassign
-- those tickets first (admin takeover is Phase 13). The advisory lock
-- is the same key the ticket trigger uses, so a concurrent assignment
-- either commits before this check or fails after the demotion commits.
create function private.prevent_assigned_admin_demotion()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    perform pg_advisory_xact_lock(695, hashtext(old.id::text));

    if exists (
        select 1
        from public.tickets
        where assigned_admin_id = old.id
    ) then
        raise exception
            'Administrator has assigned tickets; reassign them before changing the role'
            using errcode = '23514';
    end if;

    return new;
end;
$$;

revoke execute
on function private.prevent_assigned_admin_demotion()
from public;

create trigger profiles_prevent_assigned_admin_demotion
    before update of role
    on public.profiles
    for each row
    when (old.role = 'admin' and new.role <> 'admin')
    execute function private.prevent_assigned_admin_demotion();

-- Remove the legacy surface. Dropping assigned_to also drops
-- idx_tickets_assigned_to and its FK; dropping assigned_agent_id drops
-- its auth.users FK.
alter table public.tickets
    drop column assigned_to,
    drop column assigned_agent_id;

create index idx_tickets_assigned_admin_id
    on public.tickets (assigned_admin_id);

commit;
