-- Phase 25 — T-25.4: Administrator Return Inspection and Inventory Disposition (PD-07)
--
-- Adds a narrowly scoped SECURITY DEFINER function:
--   public.dispose_order_return(uuid, uuid, text)
--
-- Separation of concerns:
--   - Refund settlement (T-25.3) and physical return inspection/disposition (T-25.4)
--     are independent operations. Refund settlement does not prove physical receipt,
--     and physical disposition never creates/settles refunds or alters financial facts.
--   - Unlike cancellation reservation-provenance rules (which verify a customer
--     order.created audit log for unshipped reservations), a physically returned item
--     is verified by explicit admin inspection on a delivered/refunded order.
--   - To prevent overlapping inventory restoration, restocking requires
--     orders.stock_restored_at IS NULL, returns.restocked_at IS NULL, and
--     returns.inventory_disposition = 'pending_inspection'.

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
    v_actor_role text;
    v_order_id uuid;
    v_order public.orders%rowtype;
    v_return public.returns%rowtype;
    v_item_count integer := 0;
    v_now timestamptz;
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
    where p.id = p_actor;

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
            raise exception 'Order stock was already restored by cancellation or expiry'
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
