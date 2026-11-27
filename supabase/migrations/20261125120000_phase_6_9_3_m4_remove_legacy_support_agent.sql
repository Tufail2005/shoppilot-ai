-- Phase 6.9.3 (M4): remove the legacy human support_agent role.
--
-- Every authenticated human is a customer or an admin from this migration
-- on. The AI support agent is a trusted backend execution component
-- introduced in Phase 6.9.4; it is not a profile role.
--
-- The migration:
--   1. demotes every legacy support_agent profile to customer (never to
--      admin) and records one system audit event per demotion,
--   2. replaces the private staff helper and the five policies that used
--      it with admin-only equivalents,
--   3. replaces the user_role enum with customer/admin.
--
-- Existing ticket assignments are deliberately untouched. The seeded
-- legacy accounts stay (as customers) because tickets still reference
-- them; Phase 6.9.5 corrects ticket assignment and can retire them.
--
-- Forward-only. The migration runner does not open a transaction for a
-- migration file (verified against the local CLI: `LOCK TABLE` fails with
-- "can only be used in transaction blocks"), so this file opens and
-- commits its own. The profiles lock keeps a concurrent role write from
-- appearing between the demotion and the enum cast.
--
-- Rollback is a new forward migration. It must NOT restore staff
-- permissions automatically: re-adding the enum value and the legacy
-- helper is a manual, reviewed decision, and roles are restored from the
-- audit metadata only when that decision is made.

begin;

lock table public.profiles in access exclusive mode;

create type public.user_role_v2 as enum (
    'customer',
    'admin'
);

-- Same shape as the Phase 3.10 helper: auth.uid() only, SECURITY DEFINER
-- to avoid RLS recursion, empty search_path, no PUBLIC EXECUTE.
create or replace function private.is_admin()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1
        from public.profiles
        where id = (select auth.uid())
          and role::text = 'admin'
    );
$$;

revoke execute on function private.is_admin() from public;

grant execute on function private.is_admin() to authenticated;

-- Demote and audit atomically: one system event per demoted profile.
-- actor_id stays NULL: no human performed this action.
with demoted as (
    update public.profiles
       set role = 'customer'::public.user_role,
           updated_at = now()
     where role::text = 'support_agent'
    returning id
)
insert into public.audit_logs (
    actor_id,
    actor_type,
    action,
    resource,
    metadata
)
select
    null,
    'system',
    'role.demoted_legacy_support_agent',
    'public.profiles',
    jsonb_build_object(
        'profile_id', demoted.id,
        'previous_role', 'support_agent',
        'new_role', 'customer',
        'reason', 'phase_6_9_3_legacy_role_removal'
    )
from demoted;

-- Rewrite the five helper-dependent policies. Policy names are kept so
-- the Phase 6.9.2a policy inventory tests stay meaningful; "staff" now
-- means admin.
drop policy if exists "orders_select_customer_or_staff"
on public.orders;

create policy "orders_select_customer_or_staff"
on public.orders
for select
to authenticated
using (
    customer_id = (select auth.uid())
    or
    (select private.is_admin())
);

drop policy if exists "tickets_select_customer_or_staff"
on public.tickets;

create policy "tickets_select_customer_or_staff"
on public.tickets
for select
to authenticated
using (
    customer_id = (select auth.uid())
    or
    (select private.is_admin())
);

drop policy if exists "documents_select_by_visibility"
on public.documents;

create policy "documents_select_by_visibility"
on public.documents
for select
to authenticated
using (
    visibility = 'public'
    or
    (select private.is_admin())
);

drop policy if exists "order_items_select_via_order_access"
on public.order_items;

create policy "order_items_select_via_order_access"
on public.order_items
for select
to authenticated
using (
    exists (
        select 1
        from public.orders as o
        where o.id = order_items.order_id
          and (
              o.customer_id = (select auth.uid())
              or
              (select private.is_admin())
          )
    )
);

drop policy if exists "document_chunks_select_via_document_access"
on public.document_chunks;

create policy "document_chunks_select_via_document_access"
on public.document_chunks
for select
to authenticated
using (
    exists (
        select 1
        from public.documents as d
        where d.id = document_chunks.document_id
          and (
              d.visibility = 'public'
              or
              (select private.is_admin())
          )
    )
);

-- No policy references the legacy helper any more.
drop function private.is_support_agent_or_admin();

-- Replace the enum. Every row was demoted above, so the cast cannot fail.
alter table public.profiles
    alter column role drop default;

alter table public.profiles
    alter column role type public.user_role_v2
    using (role::text::public.user_role_v2);

drop type public.user_role;

alter type public.user_role_v2 rename to user_role;

alter table public.profiles
    alter column role set default 'customer'::public.user_role;

-- Recreate the signup function against the renamed enum. Ownership
-- (postgres), SECURITY DEFINER, empty search_path and the restricted ACL
-- are preserved explicitly.
create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    insert into public.profiles (
        id,
        role,
        full_name
    )
    values (
        new.id,
        'customer'::public.user_role,
        new.raw_user_meta_data ->> 'full_name'
    );

    return new;
end;
$$;

revoke all on function public.handle_new_user() from public;
revoke all on function public.handle_new_user() from anon, authenticated;

do $$
begin
    if exists (
        select 1
        from public.profiles
        where role::text not in ('customer', 'admin')
    ) then
        raise exception 'non-customer/admin profile role remains';
    end if;

    if exists (
        select 1
        from pg_enum e
        join pg_type t on t.oid = e.enumtypid
        join pg_namespace n on n.oid = t.typnamespace
        where n.nspname = 'public'
          and t.typname = 'user_role'
          and e.enumlabel = 'support_agent'
    ) then
        raise exception 'user_role still contains support_agent';
    end if;

    if to_regprocedure('private.is_support_agent_or_admin()') is not null then
        raise exception 'legacy staff helper still exists';
    end if;

    if to_regprocedure('private.is_admin()') is null then
        raise exception 'private.is_admin() is missing';
    end if;
end
$$;

commit;
