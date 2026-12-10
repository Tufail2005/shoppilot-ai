-- Phase 24 (T-24.3): Runtime Order Expiry & Lazy Payment Reconciliation
--
-- Implements PD-02 runtime expiration:
--   1. private.reconcile_one_expired_pending_order(public.orders, timestamptz, text)
--      shared deterministic helper that rechecks status, expiry, and succeeded
--      payment evidence under row lock, restores products.stock (ORDER BY id ASC
--      FOR UPDATE, guarded by stock_restored_at IS NULL and verified order_items +
--      customer 'order.created' audit provenance), transitions pending -> cancelled,
--      and emits an authoritative system audit event (actor_type = 'system',
--      actor_id = NULL).
--   2. public.expire_stale_pending_orders(integer)
--      bounded batch sweep using FOR UPDATE OF o SKIP LOCKED for periodic cleanup.
--   3. public.expire_pending_order_for_payment(uuid, uuid)
--      scoped lazy expiry reconciliation invoked by simulate_payment when a
--      customer attempts payment on an expired pending order.
--
-- Forward-only. Preserves least-privilege grants (no unrestricted UPDATE on
-- public.orders; EXECUTE granted only to shoppilot_api).

begin;

create function private.reconcile_one_expired_pending_order(
    p_order public.orders,
    p_now timestamptz,
    p_reason text
)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := coalesce(p_now, pg_catalog.clock_timestamp());
    v_has_items boolean;
    v_has_created_audit boolean;
    v_stock_restored boolean := false;
    v_skip_reason text := null;
begin
    if p_order.status is distinct from 'pending'
       or p_order.expires_at is null
       or p_order.expires_at > v_now
       or exists (
           select 1
           from public.payments p
           where p.order_id = p_order.id
             and p.status = 'succeeded'
       )
    then
        return false;
    end if;

    v_has_items := exists (
        select 1
        from public.order_items oi
        where oi.order_id = p_order.id
    );
    v_has_created_audit := exists (
        select 1
        from public.audit_logs a
        where a.actor_type = 'customer'
          and a.action = 'order.created'
          and a.resource = 'public.orders'
          and a.metadata->>'order_id' = p_order.id::text
    );

    if p_order.stock_restored_at is not null then
        v_skip_reason := 'already_restored';
    elsif not v_has_items then
        v_skip_reason := 'no_order_items';
    elsif not v_has_created_audit then
        v_skip_reason := 'unverified_reservation_provenance';
    else
        -- Lock product rows in deterministic ascending ID order to prevent deadlocks.
        perform 1
        from public.products p
        where p.id in (
            select oi.product_id
            from public.order_items oi
            where oi.order_id = p_order.id
        )
        order by p.id asc
        for update;

        update public.products p
        set stock = p.stock + restored.qty,
            updated_at = v_now
        from (
            select oi.product_id, pg_catalog.sum(oi.quantity)::integer as qty
            from public.order_items oi
            where oi.order_id = p_order.id
            group by oi.product_id
        ) restored
        where p.id = restored.product_id;

        v_stock_restored := true;
    end if;

    update public.orders
    set status = 'cancelled',
        stock_restored_at = case
            when v_stock_restored then v_now
            else p_order.stock_restored_at
        end,
        updated_at = v_now
    where id = p_order.id;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        null,
        'system',
        'order.expired_reconciled',
        'public.orders',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'order_id', p_order.id,
                'previous_status', 'pending',
                'new_status', 'cancelled',
                'currency', p_order.currency,
                'total', p_order.total,
                'expires_at', p_order.expires_at,
                'stock_restored', v_stock_restored,
                'stock_restoration_skipped_reason', v_skip_reason,
                'reason', p_reason
            )
        )
    );

    return true;
end;
$$;

revoke all on function private.reconcile_one_expired_pending_order(public.orders, timestamptz, text)
    from public, anon, authenticated, shoppilot_api, service_role;

create function public.expire_stale_pending_orders(
    p_limit integer default 100
)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_order public.orders%rowtype;
    v_expired_count integer := 0;
begin
    if p_limit is null or p_limit < 1 or p_limit > 1000 then
        raise exception 'Invalid expiry batch limit' using errcode = '22023';
    end if;

    for v_order in
        select o.*
        from public.orders o
        where o.status = 'pending'
          and o.expires_at is not null
          and o.expires_at <= v_now
          and not exists (
              select 1
              from public.payments p
              where p.order_id = o.id
                and p.status = 'succeeded'
          )
        order by o.expires_at asc, o.created_at asc, o.id asc
        limit p_limit
        for update of o skip locked
    loop
        if private.reconcile_one_expired_pending_order(
            v_order,
            pg_catalog.clock_timestamp(),
            'periodic_pending_order_expired'
        ) then
            v_expired_count := v_expired_count + 1;
        end if;
    end loop;

    return v_expired_count;
end;
$$;

revoke all on function public.expire_stale_pending_orders(integer)
    from public, anon, authenticated, service_role;
grant execute on function public.expire_stale_pending_orders(integer)
    to shoppilot_api;

create function public.expire_pending_order_for_payment(
    p_actor uuid,
    p_order_id uuid
)
returns boolean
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

    return private.reconcile_one_expired_pending_order(
        v_order,
        pg_catalog.clock_timestamp(),
        'lazy_payment_expiry'
    );
end;
$$;

revoke all on function public.expire_pending_order_for_payment(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.expire_pending_order_for_payment(uuid, uuid)
    to shoppilot_api;

commit;
