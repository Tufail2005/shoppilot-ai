-- Phase 25 — T-25.5: Cross-Return Inventory Guard, Active Admin Check, and Order Lifecycle Read Helper
--
-- Forward-only migration:
--   1. Replaces public.dispose_order_return(uuid, uuid, text) to:
--      - Verify active, non-banned, non-deleted administrator account in auth.users.
--      - Enforce whole-order single inventory restoration across all returns for the order
--        (checking both orders.stock_restored_at IS NULL and no prior restocked return on
--        the same order_id), and stamp orders.stock_restored_at when restocked.
--   2. Adds public.list_order_refund_decision_summaries(uuid, uuid) (SECURITY DEFINER,
--      search_path = '', EXECUTE granted only to shoppilot_api) for authorized order
--      lifecycle reads without exposing internal financial facts or private escalation notes.

begin;

create or replace function public.dispose_order_return(
    p_actor uuid,
    p_return_id uuid,
    p_disposition text
)
returns public.returns
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_actor_role text;
    v_order_id uuid;
    v_order public.orders%rowtype;
    v_return public.returns%rowtype;
    v_item_count integer := 0;
begin
    if p_actor is null or p_return_id is null or p_disposition is null then
        raise exception 'Actor, return ID, and disposition are required'
            using errcode = '22023';
    end if;

    if p_disposition not in ('restocked', 'damaged_discarded') then
        raise exception 'Unsupported inventory disposition: %', p_disposition
            using errcode = '22023';
    end if;

    -- Verify active administrator authorization inside the SECURITY DEFINER boundary.
    select p.role::text
    into v_actor_role
    from public.profiles p
    join auth.users u on u.id = p.id
    where p.id = p_actor
      and p.role = 'admin'
      and u.deleted_at is null
      and (u.banned_until is null or u.banned_until <= v_now);

    if not found or v_actor_role is distinct from 'admin' then
        raise exception 'Admin role required' using errcode = '42501';
    end if;

    -- Resolve order_id first so lock acquisition order is consistently:
    -- orders -> returns -> products (matching settle_refund_decision).
    select r.order_id
    into v_order_id
    from public.returns r
    where r.id = p_return_id;

    if not found then
        raise exception 'Return not found' using errcode = 'P0002';
    end if;

    select *
    into v_order
    from public.orders o
    where o.id = v_order_id
    for update;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    select *
    into v_return
    from public.returns r
    where r.id = p_return_id
    for update;

    if not found then
        raise exception 'Return not found' using errcode = 'P0002';
    end if;

    -- Eligible return statuses: requested, approved, completed.
    -- Rejected returns cannot be physically restocked or disposed.
    if v_return.status not in ('requested', 'approved', 'completed') then
        raise exception 'Return cannot be disposed from status: %', v_return.status
            using errcode = '23514';
    end if;

    if v_order.status not in ('delivered', 'refunded') then
        raise exception 'Order status ineligible for return disposition: %', v_order.status
            using errcode = '23514';
    end if;

    if v_return.inventory_disposition <> 'pending_inspection' then
        raise exception 'Return inventory disposition already finalized: %', v_return.inventory_disposition
            using errcode = '23514';
    end if;

    if v_return.restocked_at is not null then
        raise exception 'Return inventory already restocked'
            using errcode = '23514';
    end if;

    v_now := pg_catalog.clock_timestamp();

    if p_disposition = 'restocked' then
        if v_order.stock_restored_at is not null then
            raise exception 'Order stock was already restored by cancellation, expiry, or return'
                using errcode = '23514';
        end if;

        if exists (
            select 1
            from public.returns r2
            where r2.order_id = v_order.id
              and (r2.restocked_at is not null or r2.inventory_disposition = 'restocked')
        ) then
            raise exception 'Order stock was already restored by another return'
                using errcode = '23514';
        end if;

        select count(*)::integer
        into v_item_count
        from public.order_items oi
        where oi.order_id = v_order.id
          and oi.quantity > 0;

        if v_item_count = 0 then
            raise exception 'Order has no valid items to restock'
                using errcode = '23514';
        end if;

        -- Lock affected product rows in deterministic UUID order to prevent deadlocks.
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

        update public.orders o
        set stock_restored_at = v_now,
            updated_at = v_now
        where o.id = v_order.id
          and o.stock_restored_at is null;

        update public.returns r
        set inventory_disposition = 'restocked',
            restocked_at = v_now,
            updated_at = v_now
        where r.id = v_return.id
          and r.inventory_disposition = 'pending_inspection'
          and r.restocked_at is null
        returning * into strict v_return;
    else
        update public.returns r
        set inventory_disposition = 'damaged_discarded',
            restocked_at = null,
            updated_at = v_now
        where r.id = v_return.id
          and r.inventory_disposition = 'pending_inspection'
          and r.restocked_at is null
        returning * into strict v_return;
    end if;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'admin'::public.actor_type,
        case
            when p_disposition = 'restocked' then 'return.restocked'
            else 'return.damaged_discarded'
        end,
        'public.returns',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'return_id', v_return.id,
                'order_id', v_order.id,
                'customer_id', v_return.customer_id,
                'return_status', v_return.status,
                'previous_inventory_disposition', 'pending_inspection',
                'inventory_disposition', v_return.inventory_disposition,
                'restocked_at', v_return.restocked_at
            )
        )
    );

    return v_return;
end;
$$;

revoke all on function public.dispose_order_return(uuid, uuid, text)
    from public, anon, authenticated, service_role;
grant execute on function public.dispose_order_return(uuid, uuid, text)
    to shoppilot_api;

create function public.list_order_refund_decision_summaries(
    p_actor uuid,
    p_order_id uuid
)
returns table (
    id uuid,
    order_id uuid,
    source_type text,
    currency text,
    calculated_amount numeric(12, 2),
    reserved_amount numeric(12, 2),
    disposition text,
    reason text,
    settlement text,
    settled_at timestamptz,
    settlement_ref text,
    escalation_id uuid,
    decided_at timestamptz
)
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_actor_role text;
    v_order_customer_id uuid;
begin
    if p_actor is null or p_order_id is null then
        raise exception 'Actor and order_id are required' using errcode = '22023';
    end if;

    select p.role::text
    into v_actor_role
    from public.profiles p
    join auth.users u on u.id = p.id
    where p.id = p_actor
      and p.role in ('customer', 'admin')
      and u.deleted_at is null
      and (u.banned_until is null or u.banned_until <= v_now);

    if v_actor_role is null then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    select o.customer_id
    into v_order_customer_id
    from public.orders o
    where o.id = p_order_id;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    if v_actor_role = 'customer' and v_order_customer_id is distinct from p_actor then
        raise exception 'Order access denied' using errcode = '42501';
    end if;

    return query
    select
        d.id,
        d.order_id,
        d.source_type,
        d.currency,
        d.calculated_amount::numeric(12, 2),
        d.reserved_amount::numeric(12, 2),
        d.disposition,
        d.reason,
        d.settlement,
        d.settled_at,
        d.settlement_ref,
        case
            when v_actor_role = 'admin' then e.id
            else null::uuid
        end as escalation_id,
        d.decided_at
    from shoppilot_ticket.refund_decisions d
    left join public.escalations e on e.refund_decision_id = d.id
    where d.order_id = p_order_id
      and d.source_type in ('order_cancellation', 'order_return')
    order by d.decided_at desc, d.id desc;
end;
$$;

revoke all on function public.list_order_refund_decision_summaries(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.list_order_refund_decision_summaries(uuid, uuid)
    to shoppilot_api;

commit;
