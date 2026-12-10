-- Phase 23 (T-23.2): Order Status Transition Enforcement & Scoped Transition Functions
--
-- Enforces the PD-01 order lifecycle transition matrix at the database level via
-- private.enforce_order_status_transition() on public.orders, and provides
-- narrowly scoped SECURITY DEFINER functions for shoppilot_api:
--   1. public.confirm_order_payment(uuid, uuid, uuid)
--   2. public.cancel_order_with_restoration(uuid, uuid, text)
--   3. public.admin_advance_order_status(uuid, uuid, public.order_status)
--   4. public.mark_order_refunded(uuid, uuid, uuid)
--
-- Forward-only. Preserves all historical orders, currencies, stock, and
-- refund decisions untouched. Does not grant unrestricted UPDATE on orders,
-- payments, or returns.

begin;

-- =====================================================================
-- 1. Order Status Transition Trigger (PD-01)
-- =====================================================================

create function private.enforce_order_status_transition()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    if old.status = new.status then
        return new;
    end if;

    if (old.status = 'pending' and new.status in ('confirmed', 'cancelled'))
       or (old.status = 'confirmed' and new.status in ('processing', 'cancelled', 'refunded'))
       or (old.status = 'processing' and new.status = 'shipped')
       or (old.status = 'shipped' and new.status = 'delivered')
       or (old.status = 'delivered' and new.status = 'refunded')
       or (old.status = 'cancelled' and new.status = 'refunded')
    then
        return new;
    end if;

    raise exception
        'Invalid order status transition: % -> %', old.status, new.status
        using
            errcode = '23514',
            constraint = 'orders_status_transition';
end;
$$;

revoke all on function private.enforce_order_status_transition() from public;

create trigger orders_enforce_status_transition
    before update of status
    on public.orders
    for each row
    execute function private.enforce_order_status_transition();

-- =====================================================================
-- 2. Scoped Payment Confirmation (pending -> confirmed)
-- =====================================================================

create function public.confirm_order_payment(
    p_actor uuid,
    p_order_id uuid,
    p_payment_id uuid
)
returns public.orders
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_order public.orders%rowtype;
    v_payment public.payments%rowtype;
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

    if p_order_id is null or p_payment_id is null then
        raise exception 'Order and payment identifiers are required' using errcode = '22023';
    end if;

    select * into v_order
    from public.orders o
    where o.id = p_order_id
    for update;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    if v_order.customer_id is distinct from p_actor then
        raise exception 'Order access denied' using errcode = '42501';
    end if;

    select * into v_payment
    from public.payments p
    where p.id = p_payment_id
    for update;

    if not found then
        raise exception 'Payment not found' using errcode = 'P0002';
    end if;

    if v_payment.order_id is distinct from v_order.id
       or v_payment.customer_id is distinct from p_actor then
        raise exception 'Payment does not belong to order' using errcode = '23514';
    end if;

    if v_payment.status is distinct from 'succeeded' then
        raise exception 'Payment is not in succeeded status: %', v_payment.status
            using errcode = '23514';
    end if;

    if v_payment.amount is distinct from v_order.total
       or v_payment.currency is distinct from v_order.currency then
        raise exception 'Payment amount or currency mismatch' using errcode = '23514';
    end if;

    if v_order.status is distinct from 'pending' then
        raise exception 'Order is not eligible for payment confirmation: %', v_order.status
            using errcode = '23514';
    end if;

    if v_order.expires_at is not null and v_order.expires_at <= v_now then
        raise exception 'Order has expired' using errcode = '23514';
    end if;

    update public.orders
    set status = 'confirmed',
        updated_at = v_now
    where id = v_order.id
    returning * into v_order;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'customer',
        'order.payment_confirmed',
        'public.orders',
        pg_catalog.jsonb_build_object(
            'order_id', v_order.id,
            'payment_id', v_payment.id,
            'previous_status', 'pending',
            'new_status', 'confirmed',
            'amount', v_payment.amount,
            'currency', v_payment.currency
        )
    );

    return v_order;
end;
$$;

revoke all on function public.confirm_order_payment(uuid, uuid, uuid)
    from public, anon, authenticated;
grant execute on function public.confirm_order_payment(uuid, uuid, uuid)
    to shoppilot_api;

-- =====================================================================
-- 3. Scoped Cancellation with Exactly-Once Stock Restoration (PD-03)
-- =====================================================================

create function public.cancel_order_with_restoration(
    p_actor uuid,
    p_order_id uuid,
    p_reason text default null
)
returns public.orders
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_actor_role text;
    v_order public.orders%rowtype;
    v_previous_status public.order_status;
    v_stock_restored boolean := false;
    v_has_succeeded_payment boolean := false;
    v_clean_reason text;
begin
    if p_order_id is null then
        raise exception 'Order identifier is required' using errcode = '22023';
    end if;

    v_clean_reason := nullif(pg_catalog.btrim(p_reason), '');
    if v_clean_reason is not null and pg_catalog.char_length(v_clean_reason) > 500 then
        raise exception 'Cancellation reason exceeds maximum length' using errcode = '22023';
    end if;

    if p_actor is not null then
        select p.role::text into v_actor_role
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role in ('customer', 'admin')
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now);
    end if;

    if v_actor_role is null then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    select * into v_order
    from public.orders o
    where o.id = p_order_id
    for update;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    if v_actor_role = 'customer' and v_order.customer_id is distinct from p_actor then
        raise exception 'Order access denied' using errcode = '42501';
    end if;

    if v_order.status not in ('pending', 'confirmed') then
        raise exception 'Order cannot be cancelled from status: %', v_order.status
            using errcode = '23514';
    end if;

    v_previous_status := v_order.status;

    if v_order.stock_restored_at is null then
        -- Lock product rows in ascending ID order to prevent deadlocks.
        perform 1
        from public.products p
        where p.id in (
            select oi.product_id
            from public.order_items oi
            where oi.order_id = v_order.id
        )
        order by p.id asc
        for update;

        update public.products p
        set stock = p.stock + restored.qty,
            updated_at = v_now
        from (
            select oi.product_id, pg_catalog.sum(oi.quantity)::integer as qty
            from public.order_items oi
            where oi.order_id = v_order.id
            group by oi.product_id
        ) restored
        where p.id = restored.product_id;

        v_stock_restored := true;
    end if;

    update public.orders
    set status = 'cancelled',
        stock_restored_at = coalesce(v_order.stock_restored_at, v_now),
        updated_at = v_now
    where id = v_order.id
    returning * into v_order;

    v_has_succeeded_payment := exists (
        select 1
        from public.payments p
        where p.order_id = v_order.id
          and p.status = 'succeeded'
    );

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        v_actor_role::public.actor_type,
        'order.cancelled',
        'public.orders',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'order_id', v_order.id,
                'previous_status', v_previous_status::text,
                'new_status', 'cancelled',
                'stock_restored', v_stock_restored,
                'requires_refund', v_has_succeeded_payment,
                'reason', v_clean_reason
            )
        )
    );

    return v_order;
end;
$$;

revoke all on function public.cancel_order_with_restoration(uuid, uuid, text)
    from public, anon, authenticated;
grant execute on function public.cancel_order_with_restoration(uuid, uuid, text)
    to shoppilot_api;

-- =====================================================================
-- 4. Scoped Admin Fulfilment (confirmed -> processing -> shipped -> delivered)
-- =====================================================================

create function public.admin_advance_order_status(
    p_actor uuid,
    p_order_id uuid,
    p_target_status public.order_status
)
returns public.orders
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_order public.orders%rowtype;
    v_previous_status public.order_status;
begin
    if p_actor is null or not exists (
        select 1
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'admin'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_order_id is null or p_target_status is null then
        raise exception 'Order identifier and target status are required' using errcode = '22023';
    end if;

    if p_target_status not in ('processing', 'shipped', 'delivered') then
        raise exception 'Invalid fulfilment target status: %', p_target_status
            using errcode = '23514';
    end if;

    select * into v_order
    from public.orders o
    where o.id = p_order_id
    for update;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    if not (
        (v_order.status = 'confirmed' and p_target_status = 'processing')
        or (v_order.status = 'processing' and p_target_status = 'shipped')
        or (v_order.status = 'shipped' and p_target_status = 'delivered')
    ) then
        raise exception 'Invalid fulfilment transition: % -> %', v_order.status, p_target_status
            using errcode = '23514';
    end if;

    v_previous_status := v_order.status;

    update public.orders
    set status = p_target_status,
        updated_at = v_now
    where id = v_order.id
    returning * into v_order;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'admin',
        'order.fulfilment_updated',
        'public.orders',
        pg_catalog.jsonb_build_object(
            'order_id', v_order.id,
            'previous_status', v_previous_status::text,
            'new_status', p_target_status::text
        )
    );

    return v_order;
end;
$$;

revoke all on function public.admin_advance_order_status(uuid, uuid, public.order_status)
    from public, anon, authenticated;
grant execute on function public.admin_advance_order_status(uuid, uuid, public.order_status)
    to shoppilot_api;

-- =====================================================================
-- 5. Scoped Refund-Settled Status Transition (to refunded)
-- =====================================================================

create function public.mark_order_refunded(
    p_actor uuid,
    p_order_id uuid,
    p_refund_decision_id uuid
)
returns public.orders
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_order public.orders%rowtype;
    v_refund shoppilot_ticket.refund_decisions%rowtype;
    v_payment public.payments%rowtype;
    v_previous_status public.order_status;
    v_settled_total numeric(12, 2);
begin
    if p_actor is null or not exists (
        select 1
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'admin'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_order_id is null or p_refund_decision_id is null then
        raise exception 'Order and refund decision identifiers are required' using errcode = '22023';
    end if;

    select * into v_order
    from public.orders o
    where o.id = p_order_id
    for update;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    if v_order.status not in ('confirmed', 'delivered', 'cancelled') then
        raise exception 'Order cannot be marked refunded from status: %', v_order.status
            using errcode = '23514';
    end if;

    select * into v_refund
    from shoppilot_ticket.refund_decisions rd
    where rd.id = p_refund_decision_id
    for update;

    if not found then
        raise exception 'Refund decision not found' using errcode = 'P0002';
    end if;

    if v_refund.order_id is distinct from v_order.id then
        raise exception 'Refund decision does not belong to order' using errcode = '23514';
    end if;

    if v_refund.currency is distinct from v_order.currency then
        raise exception 'Refund currency does not match order currency' using errcode = '23514';
    end if;

    if v_refund.requested_scope is distinct from 'whole_order' then
        raise exception 'Whole-order refund scope required' using errcode = '23514';
    end if;

    if v_refund.disposition is distinct from 'internally_approved'
       or v_refund.settlement is distinct from 'settled'
       or v_refund.settled_at is null
       or v_refund.settlement_ref is null
       or v_refund.reserved_amount is null
       or v_refund.reserved_amount <= 0 then
        raise exception 'Refund decision is not settled' using errcode = '23514';
    end if;

    select * into v_payment
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded'
    for share;

    if found then
        if v_payment.currency is distinct from v_order.currency
           or v_payment.amount is distinct from v_order.total then
            raise exception 'Payment and order totals or currencies are inconsistent'
                using errcode = '23514';
        end if;
    end if;

    select coalesce(pg_catalog.sum(rd.reserved_amount), 0.00)
    into v_settled_total
    from shoppilot_ticket.refund_decisions rd
    where rd.order_id = v_order.id
      and rd.currency = v_order.currency
      and rd.settlement = 'settled';

    if v_settled_total < v_order.total then
        raise exception 'Partial refund settlement cannot mark whole order refunded'
            using errcode = '23514';
    end if;

    if v_settled_total > v_order.total then
        raise exception 'Settled refund amount exceeds order total'
            using errcode = '23514';
    end if;

    v_previous_status := v_order.status;

    update public.orders
    set status = 'refunded',
        updated_at = v_now
    where id = v_order.id
    returning * into v_order;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'admin',
        'order.refunded',
        'public.orders',
        pg_catalog.jsonb_build_object(
            'order_id', v_order.id,
            'refund_decision_id', v_refund.id,
            'previous_status', v_previous_status::text,
            'new_status', 'refunded',
            'settled_total', v_settled_total,
            'currency', v_order.currency,
            'settlement_ref', v_refund.settlement_ref
        )
    );

    return v_order;
end;
$$;

revoke all on function public.mark_order_refunded(uuid, uuid, uuid)
    from public, anon, authenticated;
grant execute on function public.mark_order_refunded(uuid, uuid, uuid)
    to shoppilot_api;

-- =====================================================================
-- 6. Verification assertions
-- =====================================================================

do $$
begin
    if pg_catalog.to_regprocedure('private.enforce_order_status_transition()') is null then
        raise exception 'private.enforce_order_status_transition() is missing';
    end if;

    if not exists (
        select 1
        from pg_catalog.pg_trigger
        where tgrelid = 'public.orders'::regclass
          and tgname = 'orders_enforce_status_transition'
          and not tgisinternal
    ) then
        raise exception 'orders_enforce_status_transition trigger is missing';
    end if;

    if pg_catalog.to_regprocedure('public.confirm_order_payment(uuid,uuid,uuid)') is null
       or pg_catalog.to_regprocedure('public.cancel_order_with_restoration(uuid,uuid,text)') is null
       or pg_catalog.to_regprocedure('public.admin_advance_order_status(uuid,uuid,public.order_status)') is null
       or pg_catalog.to_regprocedure('public.mark_order_refunded(uuid,uuid,uuid)') is null then
        raise exception 'One or more T-23.2 order transition functions are missing';
    end if;
end
$$;

commit;
