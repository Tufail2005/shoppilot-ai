-- Phase 24 (T-24.1): Scoped Order Row-Lock Function for Payment Simulation
--
-- shoppilot_api intentionally holds only SELECT, INSERT on public.orders
-- (never UPDATE), which prevents direct SELECT ... FOR UPDATE on public.orders.
-- This scoped SECURITY DEFINER function acquires the row-level FOR UPDATE lock
-- for the authenticated customer's order and returns the locked order summary
-- plus post-lock authoritative pg_catalog.clock_timestamp().

begin;

create function public.lock_order_for_payment(
    p_actor uuid,
    p_order_id uuid
)
returns table (
    id uuid,
    customer_id uuid,
    status public.order_status,
    total numeric(12, 2),
    currency text,
    expires_at timestamptz,
    created_at timestamptz,
    db_clock_now timestamptz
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

    select o.* into v_order
    from public.orders o
    where o.id = p_order_id
    for update;

    if not found or v_order.customer_id is distinct from p_actor then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    -- Evaluate clock_timestamp() AFTER acquiring FOR UPDATE so lock-contention
    -- delays are reflected in the returned authoritative DB timestamp.
    return query
    select
        v_order.id,
        v_order.customer_id,
        v_order.status,
        v_order.total,
        v_order.currency,
        v_order.expires_at,
        v_order.created_at,
        pg_catalog.clock_timestamp();
end;
$$;

revoke all on function public.lock_order_for_payment(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.lock_order_for_payment(uuid, uuid)
    to shoppilot_api;

commit;
