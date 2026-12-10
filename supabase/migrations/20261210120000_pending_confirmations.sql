-- Phase 23 (T-23.4): Durable Pending Confirmation Foundation
--
-- Introduces public.pending_confirmations (PD-08) with:
--   1. Customer, conversation, and originating user-message consistency.
--   2. Canonical parameter JSON bounds, 32-byte SHA-256 parameters_hash,
--      expected_state_version, and client_request_id idempotency.
--   3. Authoritative 10-minute DB expiry (expires_at = created_at + 10 min).
--   4. Partial unique index enforcing at most one active 'pending'
--      confirmation per conversation.
--   5. Immutable binding fields and strict lifecycle state transitions.
--   6. RLS (customer-own SELECT), zero direct client writes, and scoped
--      SECURITY DEFINER functions for shoppilot_api (consume, cancel, supersede).
--
-- Canonical parameter representation and hashing contract:
--   parameters_hash = SHA-256(compact ASCII JSON of validated parameters),
--   matching the 32-byte digest convention used by orders/payments/returns.
--   A caller-supplied hash is never treated as authorization; callers must
--   supply the hash of the validated parameters and expected_state_version,
--   which consume_pending_confirmation() verifies against the stored row.
--
-- Forward-only. Does not modify previously accepted migrations.

begin;

-- =====================================================================
-- 1. Composite uniqueness on public.conversations for customer consistency
-- =====================================================================

alter table public.conversations
    add constraint conversations_id_user_unique
        unique (id, user_id);

-- =====================================================================
-- 2. Create public.pending_confirmations
-- =====================================================================

create table public.pending_confirmations (
    id uuid primary key default gen_random_uuid(),
    customer_id uuid not null references public.profiles(id) on delete cascade,
    conversation_id uuid not null references public.conversations(id) on delete cascade,
    user_message_id uuid not null references public.messages(id) on delete cascade,
    operation_type text not null
        check (operation_type in (
            'create_order',
            'cancel_order',
            'initiate_return',
            'create_ticket',
            'simulate_payment'
        )),
    target_resource_id uuid,
    parameters_json jsonb not null default '{}'::jsonb,
    parameters_hash bytea not null
        check (pg_catalog.octet_length(parameters_hash) = 32),
    expected_state_version text,
    status text not null default 'pending'
        check (status in (
            'pending',
            'confirmed',
            'cancelled',
            'expired',
            'superseded',
            'executed',
            'failed'
        )),
    expires_at timestamptz not null default (pg_catalog.now() + interval '10 minutes')
        check (pg_catalog.isfinite(expires_at)),
    consumed_at timestamptz
        check (consumed_at is null or pg_catalog.isfinite(consumed_at)),
    client_request_id uuid not null,
    created_at timestamptz not null default pg_catalog.now()
        check (pg_catalog.isfinite(created_at)),

    constraint pending_confirmations_conversation_customer_fkey
        foreign key (conversation_id, customer_id)
        references public.conversations(id, user_id) on delete cascade,
    constraint pending_confirmations_message_conversation_fkey
        foreign key (user_message_id, conversation_id)
        references public.messages(id, conversation_id) on delete cascade,
    constraint pending_confirmations_customer_request_unique
        unique (customer_id, client_request_id),
    constraint pending_confirmations_target_resource_shape
        check (
            (operation_type in ('cancel_order', 'initiate_return', 'simulate_payment')
             and target_resource_id is not null)
            or operation_type in ('create_order', 'create_ticket')
        ),
    constraint pending_confirmations_parameters_json_shape
        check (
            pg_catalog.jsonb_typeof(parameters_json) = 'object'
            and pg_catalog.octet_length(parameters_json::text) <= 8192
        ),
    constraint pending_confirmations_expected_state_shape
        check (
            (
                expected_state_version is null
                and operation_type in ('create_order', 'create_ticket')
            )
            or (
                expected_state_version is not null
                and pg_catalog.char_length(pg_catalog.btrim(expected_state_version)) between 1 and 200
            )
        ),
    constraint pending_confirmations_expiry_window
        check (expires_at = created_at + interval '10 minutes'),
    constraint pending_confirmations_lifecycle_shape
        check (
            (
                status in ('pending', 'cancelled', 'expired', 'superseded')
                and consumed_at is null
            )
            or (
                status in ('confirmed', 'executed', 'failed')
                and consumed_at is not null
                and consumed_at >= created_at
            )
        )
);

-- At most one active 'pending' confirmation per conversation (PD-08).
create unique index pending_confirmations_one_pending_per_conversation
    on public.pending_confirmations (conversation_id)
    where status = 'pending';

create index pending_confirmations_customer_created_idx
    on public.pending_confirmations (customer_id, created_at desc);

create index pending_confirmations_conversation_created_idx
    on public.pending_confirmations (conversation_id, created_at desc);

-- =====================================================================
-- 3. Originating user-message & lifecycle-transition triggers
-- =====================================================================

create function private.enforce_pending_confirmation_origin()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if not exists (
        select 1
        from public.messages m
        where m.id = new.user_message_id
          and m.conversation_id = new.conversation_id
          and m.role = 'user'
    ) then
        raise exception
            'user_message_id must reference a user message in the same conversation'
            using errcode = '23514',
                  constraint = 'pending_confirmations_origin_is_user';
    end if;

    return new;
end;
$$;

revoke all on function private.enforce_pending_confirmation_origin() from public;

create trigger pending_confirmations_enforce_origin
    before insert
    on public.pending_confirmations
    for each row
    execute function private.enforce_pending_confirmation_origin();

create function private.enforce_pending_confirmation_lifecycle()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    if old.customer_id is distinct from new.customer_id
       or old.conversation_id is distinct from new.conversation_id
       or old.user_message_id is distinct from new.user_message_id
       or old.operation_type is distinct from new.operation_type
       or old.target_resource_id is distinct from new.target_resource_id
       or old.parameters_json is distinct from new.parameters_json
       or old.parameters_hash is distinct from new.parameters_hash
       or old.expected_state_version is distinct from new.expected_state_version
       or old.client_request_id is distinct from new.client_request_id
       or old.created_at is distinct from new.created_at
       or old.expires_at is distinct from new.expires_at
    then
        raise exception 'pending confirmation binding fields are immutable'
            using errcode = '23514',
                  constraint = 'pending_confirmations_immutable_fields';
    end if;

    if old.consumed_at is not null and new.consumed_at is distinct from old.consumed_at then
        raise exception 'pending confirmation consumed_at is immutable'
            using errcode = '23514',
                  constraint = 'pending_confirmations_consumed_immutable';
    end if;

    if old.status = new.status then
        return new;
    end if;

    if (old.status = 'pending' and new.status in ('confirmed', 'cancelled', 'expired', 'superseded'))
       or (old.status = 'confirmed' and new.status in ('executed', 'failed'))
    then
        return new;
    end if;

    raise exception 'Invalid pending confirmation status transition: % -> %', old.status, new.status
        using errcode = '23514',
              constraint = 'pending_confirmations_status_transition';
end;
$$;

revoke all on function private.enforce_pending_confirmation_lifecycle() from public;

create trigger pending_confirmations_enforce_lifecycle
    before update
    on public.pending_confirmations
    for each row
    execute function private.enforce_pending_confirmation_lifecycle();

-- =====================================================================
-- 4. RLS & Table Privileges
-- =====================================================================

alter table public.pending_confirmations enable row level security;
alter table public.pending_confirmations force row level security;

revoke all on public.pending_confirmations from public, anon, authenticated;

create policy pending_confirmations_select_own
    on public.pending_confirmations
    for select
    to authenticated
    using (customer_id = (select auth.uid()));

grant select, insert on public.pending_confirmations to shoppilot_api;

-- =====================================================================
-- 5. Scoped Lifecycle Functions (consume, cancel, supersede)
-- =====================================================================

create function public.consume_pending_confirmation(
    p_actor uuid,
    p_confirmation_id uuid,
    p_conversation_id uuid,
    p_operation_type text,
    p_target_resource_id uuid,
    p_parameters_hash bytea,
    p_expected_state_version text
)
returns public.pending_confirmations
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_row public.pending_confirmations%rowtype;
begin
    if p_actor is null or not exists (
        select 1
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'customer'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_confirmation_id is null
       or p_conversation_id is null
       or p_operation_type is null
       or p_parameters_hash is null
       or pg_catalog.octet_length(p_parameters_hash) <> 32
    then
        raise exception 'Valid confirmation binding parameters are required' using errcode = '22023';
    end if;

    select * into v_row
    from public.pending_confirmations pc
    where pc.id = p_confirmation_id
    for update;

    if not found then
        raise exception 'Pending confirmation not found' using errcode = 'P0002';
    end if;

    if v_row.customer_id is distinct from p_actor
       or v_row.conversation_id is distinct from p_conversation_id
       or not exists (
           select 1
           from public.conversations c
           where c.id = v_row.conversation_id
             and c.user_id = p_actor
       )
    then
        raise exception 'Confirmation access denied' using errcode = '42501';
    end if;

    if v_row.consumed_at is not null or v_row.status in ('confirmed', 'executed', 'failed') then
        raise exception 'Confirmation has already been consumed'
            using errcode = '23514';
    end if;

    if v_row.status is distinct from 'pending' then
        raise exception 'Confirmation is not pending: %', v_row.status
            using errcode = '23514';
    end if;

    if v_row.expires_at <= v_now then
        raise exception 'Confirmation has expired'
            using errcode = '23514';
    end if;

    if v_row.operation_type is distinct from p_operation_type then
        raise exception 'Confirmation operation mismatch'
            using errcode = '23514';
    end if;

    if v_row.target_resource_id is distinct from p_target_resource_id then
        raise exception 'Confirmation target resource mismatch'
            using errcode = '23514';
    end if;

    if v_row.parameters_hash is distinct from p_parameters_hash then
        raise exception 'Confirmation parameters hash mismatch'
            using errcode = '23514';
    end if;

    if v_row.expected_state_version is distinct from p_expected_state_version then
        raise exception 'Confirmation expected state version mismatch'
            using errcode = '23514';
    end if;

    update public.pending_confirmations
    set status = 'confirmed',
        consumed_at = v_now
    where id = v_row.id
    returning * into v_row;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'customer',
        'confirmation.consumed',
        'public.pending_confirmations',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'confirmation_id', v_row.id,
                'conversation_id', v_row.conversation_id,
                'operation_type', v_row.operation_type,
                'target_resource_id', v_row.target_resource_id,
                'client_request_id', v_row.client_request_id
            )
        )
    );

    return v_row;
end;
$$;

revoke all on function public.consume_pending_confirmation(uuid, uuid, uuid, text, uuid, bytea, text)
    from public, anon, authenticated, service_role;
grant execute on function public.consume_pending_confirmation(uuid, uuid, uuid, text, uuid, bytea, text)
    to shoppilot_api;

create function public.cancel_pending_confirmation(
    p_actor uuid,
    p_confirmation_id uuid,
    p_conversation_id uuid
)
returns public.pending_confirmations
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_row public.pending_confirmations%rowtype;
begin
    if p_actor is null or not exists (
        select 1
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'customer'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_confirmation_id is null or p_conversation_id is null then
        raise exception 'Confirmation and conversation identifiers are required' using errcode = '22023';
    end if;

    select * into v_row
    from public.pending_confirmations pc
    where pc.id = p_confirmation_id
    for update;

    if not found then
        raise exception 'Pending confirmation not found' using errcode = 'P0002';
    end if;

    if v_row.customer_id is distinct from p_actor
       or v_row.conversation_id is distinct from p_conversation_id
    then
        raise exception 'Confirmation access denied' using errcode = '42501';
    end if;

    if v_row.status is distinct from 'pending' then
        raise exception 'Confirmation is not pending: %', v_row.status
            using errcode = '23514';
    end if;

    if v_row.expires_at <= v_now then
        raise exception 'Confirmation has expired'
            using errcode = '23514';
    end if;

    update public.pending_confirmations
    set status = 'cancelled'
    where id = v_row.id
    returning * into v_row;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'customer',
        'confirmation.cancelled',
        'public.pending_confirmations',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'confirmation_id', v_row.id,
                'conversation_id', v_row.conversation_id,
                'operation_type', v_row.operation_type,
                'target_resource_id', v_row.target_resource_id
            )
        )
    );

    return v_row;
end;
$$;

revoke all on function public.cancel_pending_confirmation(uuid, uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.cancel_pending_confirmation(uuid, uuid, uuid)
    to shoppilot_api;

create function public.supersede_pending_confirmation(
    p_actor uuid,
    p_conversation_id uuid,
    p_confirmation_id uuid default null
)
returns setof public.pending_confirmations
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_conv_owner uuid;
    v_row public.pending_confirmations%rowtype;
    v_new_status text;
begin
    if p_actor is null or not exists (
        select 1
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'customer'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_conversation_id is null then
        raise exception 'Conversation identifier is required' using errcode = '22023';
    end if;

    select c.user_id into v_conv_owner
    from public.conversations c
    where c.id = p_conversation_id
    for update;

    if not found then
        raise exception 'Conversation not found' using errcode = 'P0002';
    end if;

    if v_conv_owner is distinct from p_actor then
        raise exception 'Conversation access denied' using errcode = '42501';
    end if;

    if p_confirmation_id is not null then
        select * into v_row
        from public.pending_confirmations pc
        where pc.id = p_confirmation_id
        for update;

        if not found then
            raise exception 'Pending confirmation not found' using errcode = 'P0002';
        end if;

        if v_row.customer_id is distinct from p_actor
           or v_row.conversation_id is distinct from p_conversation_id
        then
            raise exception 'Confirmation access denied' using errcode = '42501';
        end if;

        if v_row.status is distinct from 'pending' then
            raise exception 'Confirmation is not pending: %', v_row.status
                using errcode = '23514';
        end if;
    else
        select * into v_row
        from public.pending_confirmations pc
        where pc.conversation_id = p_conversation_id
          and pc.status = 'pending'
        for update;

        if not found then
            return;
        end if;
    end if;

    v_new_status := case
        when v_row.expires_at <= v_now then 'expired'
        else 'superseded'
    end;

    update public.pending_confirmations
    set status = v_new_status
    where id = v_row.id
    returning * into v_row;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'customer',
        case when v_new_status = 'expired' then 'confirmation.expired' else 'confirmation.superseded' end,
        'public.pending_confirmations',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'confirmation_id', v_row.id,
                'conversation_id', v_row.conversation_id,
                'operation_type', v_row.operation_type,
                'target_resource_id', v_row.target_resource_id
            )
        )
    );

    return next v_row;
end;
$$;

revoke all on function public.supersede_pending_confirmation(uuid, uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.supersede_pending_confirmation(uuid, uuid, uuid)
    to shoppilot_api;

commit;
