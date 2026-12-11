-- Phase 26 (T-26.2): Scoped Order Locking, Authoritative Expiry Time & Outcome Verification
--
-- 1. Adds public.get_authoritative_order_state(p_actor, p_order_id, p_for_update)
--    (SECURITY DEFINER, granted only to shoppilot_api) so confirmation
--    preparation and consumption can lock public.orders FOR UPDATE and read
--    authoritative order, return, payment, and refund state without granting
--    unrestricted UPDATE on public.orders to shoppilot_api.
-- 2. Updates public.consume_pending_confirmation and
--    public.cancel_pending_confirmation to evaluate expiry using
--    pg_catalog.clock_timestamp() AFTER acquiring the row lock.
-- 3. Adds public.verify_confirmation_outcome(p_actor, p_confirmation_id,
--    p_conversation_id, p_client_request_id) to verify committed
--    pending_confirmations + audit_logs evidence before rendering Path A receipts.
--
-- Forward-only. Does not modify previously accepted migrations.

begin;

-- =====================================================================
-- 1. Scoped authoritative order state & FOR UPDATE lock
-- =====================================================================

create function public.get_authoritative_order_state(
    p_actor uuid,
    p_order_id uuid,
    p_for_update boolean default false
)
returns table (
    id uuid,
    customer_id uuid,
    status text,
    total numeric,
    currency text,
    stock_restored_at timestamptz,
    has_active_return boolean,
    latest_payment_status text,
    refund_state text
)
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_order public.orders%rowtype;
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

    if p_order_id is null then
        raise exception 'Order identifier is required' using errcode = '22023';
    end if;

    if coalesce(p_for_update, false) then
        select * into v_order
        from public.orders o
        where o.id = p_order_id
        for update;
    else
        select * into v_order
        from public.orders o
        where o.id = p_order_id;
    end if;

    if not found then
        return;
    end if;

    if v_order.customer_id is distinct from p_actor then
        raise exception 'Target order access denied' using errcode = '42501';
    end if;

    return query
    select
        v_order.id,
        v_order.customer_id,
        v_order.status::text,
        v_order.total,
        v_order.currency::text,
        v_order.stock_restored_at,
        exists (
            select 1
            from public.returns r
            where r.order_id = v_order.id
              and r.status in ('requested', 'approved', 'completed')
        ) as has_active_return,
        coalesce(
            (
                select pay.status::text
                from public.payments pay
                where pay.order_id = v_order.id
                order by pay.created_at desc, pay.id desc
                limit 1
            ),
            'none'
        ) as latest_payment_status,
        coalesce(
            (
                select rd.disposition::text || ':' || rd.settlement::text
                from shoppilot_ticket.refund_decisions rd
                where rd.order_id = v_order.id
                order by rd.decided_at desc, rd.id desc
                limit 1
            ),
            'none'
        ) as refund_state;
end;
$$;

revoke all on function public.get_authoritative_order_state(uuid, uuid, boolean)
    from public, anon, authenticated, service_role;
grant execute on function public.get_authoritative_order_state(uuid, uuid, boolean)
    to shoppilot_api;

-- =====================================================================
-- 2. Post-lock authoritative clock_timestamp() expiry verification
-- =====================================================================

create or replace function public.consume_pending_confirmation(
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
    v_now timestamptz := pg_catalog.clock_timestamp();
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

    -- Re-read authoritative wall-clock DB time AFTER lock acquisition so
    -- transactions that waited on a lock cannot bypass expiry.
    v_now := pg_catalog.clock_timestamp();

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

create or replace function public.cancel_pending_confirmation(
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
    v_now timestamptz := pg_catalog.clock_timestamp();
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

    v_now := pg_catalog.clock_timestamp();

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
                'target_resource_id', v_row.target_resource_id,
                'client_request_id', v_row.client_request_id
            )
        )
    );

    return v_row;
end;
$$;

-- =====================================================================
-- 3. Scoped committed outcome receipt verification
-- =====================================================================

create function public.verify_confirmation_outcome(
    p_actor uuid,
    p_confirmation_id uuid,
    p_conversation_id uuid,
    p_client_request_id uuid
)
returns table (
    id uuid,
    customer_id uuid,
    conversation_id uuid,
    user_message_id uuid,
    operation_type text,
    target_resource_id uuid,
    parameters_json jsonb,
    parameters_hash bytea,
    expected_state_version text,
    status text,
    expires_at timestamptz,
    consumed_at timestamptz,
    client_request_id uuid,
    created_at timestamptz,
    audit_verified boolean
)
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_row public.pending_confirmations%rowtype;
    v_audit_ok boolean := false;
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

    if p_confirmation_id is null or p_conversation_id is null or p_client_request_id is null then
        raise exception 'Confirmation verification parameters are required' using errcode = '22023';
    end if;

    select * into v_row
    from public.pending_confirmations pc
    where pc.id = p_confirmation_id;

    if not found then
        return;
    end if;

    if v_row.customer_id is distinct from p_actor
       or v_row.conversation_id is distinct from p_conversation_id
    then
        raise exception 'Confirmation access denied' using errcode = '42501';
    end if;

    if v_row.client_request_id is distinct from p_client_request_id
       or v_row.status is distinct from 'executed'
       or v_row.consumed_at is null
    then
        return;
    end if;

    select exists (
        select 1
        from public.audit_logs al
        where al.actor_id = p_actor
          and al.action = 'confirmation.executed'
          and al.resource = 'public.pending_confirmations'
          and al.metadata->>'confirmation_id' = v_row.id::text
          and al.metadata->>'client_request_id' = v_row.client_request_id::text
    ) into v_audit_ok;

    return query
    select
        v_row.id,
        v_row.customer_id,
        v_row.conversation_id,
        v_row.user_message_id,
        v_row.operation_type::text,
        v_row.target_resource_id,
        v_row.parameters_json,
        v_row.parameters_hash,
        v_row.expected_state_version,
        v_row.status::text,
        v_row.expires_at,
        v_row.consumed_at,
        v_row.client_request_id,
        v_row.created_at,
        v_audit_ok;
end;
$$;

revoke all on function public.verify_confirmation_outcome(uuid, uuid, uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.verify_confirmation_outcome(uuid, uuid, uuid, uuid)
    to shoppilot_api;

commit;
