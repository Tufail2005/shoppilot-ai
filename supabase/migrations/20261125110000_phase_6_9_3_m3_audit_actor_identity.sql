-- Phase 6.9.3 (M3): typed audit actors.
--
-- audit_logs previously carried only an optional profiles FK, so an AI or
-- system action could not be recorded without inventing a human identity.
-- `actor_type` makes the actor class explicit. `actor_id` stays nullable
-- and still references profiles, so AI/system rows carry no human profile.
--
-- Historical rows are classified `legacy`: no actor_type was recorded, and
-- a profile's current role is not evidence of its role when the action was
-- logged. The `legacy` label is kept for those rows and for any future
-- actor whose identity cannot be established.
--
-- No GRANT is issued here. The backend does not read or write audit_logs
-- in this phase; Phase 6.9.8 grants the exact privileges audit writers
-- need. Clients remain denied by the Phase 6.9.2a privileges and RLS.
--
-- Forward-only. The migration runner does not open a transaction for a
-- migration file (verified against the local CLI: `LOCK TABLE` fails
-- with "can only be used in transaction blocks"), so this file opens
-- and commits its own.

begin;

create type public.actor_type as enum (
    'customer',
    'admin',
    'ai',
    'system',
    'legacy'
);

alter table public.audit_logs
    add column actor_type public.actor_type;

update public.audit_logs
    set actor_type = 'legacy'
    where actor_type is null;

-- No default on purpose: every future writer must state the actor class.
-- A default would silently misclassify forgotten inserts.
alter table public.audit_logs
    alter column actor_type set not null;

do $$
begin
    if exists (
        select 1
        from public.audit_logs
        where actor_type is null
    ) then
        raise exception 'audit_logs.actor_type backfill incomplete';
    end if;
end
$$;

commit;
