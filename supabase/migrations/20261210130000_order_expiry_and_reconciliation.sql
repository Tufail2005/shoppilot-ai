-- Phase 23 (T-23.5): Pending-Order Expiry Backfill & Historical Inventory Reconciliation
--
-- Implements PD-02 historical reconciliation:
--   1. Backfills expires_at = created_at + interval '30 minutes' on existing
--      pending orders where expires_at IS NULL.
--   2. Reconciles eligible expired unpaid pending orders (excluding any order
--      with a succeeded payment) to 'cancelled' under row-level locks.
--   3. Restores products.stock (ordered by product id ASC, guarded by
--      stock_restored_at IS NULL) ONLY when reservation provenance is verified
--      (order_items exist AND an authoritative customer 'order.created' audit
--      event exists for the order). Legacy/seeded orders without verified
--      stock-deduction provenance are cancelled without inflating stock.
--   4. Writes an authoritative system audit event (actor_type = 'system',
--      actor_id = NULL) for each reconciled order.
--   5. Preserves all non-pending orders (confirmed, processing, shipped,
--      delivered, cancelled, refunded), non-expired pending orders, payments,
--      refunds, and historical USD/INR amounts untouched.
--
-- Forward-only. System-only function in private schema; no client or
-- shoppilot_api execute grants.

begin;

create function private.reconcile_expired_pending_orders(
    p_now timestamptz default pg_catalog.now()
)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := coalesce(p_now, pg_catalog.now());
    v_order public.orders%rowtype;
    v_has_items boolean;
    v_has_created_audit boolean;
    v_stock_restored boolean;
    v_skip_reason text;
    v_reconciled_count integer := 0;
begin
    -- 1. Backfill missing expiry on all existing pending orders.
    update public.orders
    set expires_at = created_at + interval '30 minutes',
        updated_at = v_now
    where status = 'pending'
      and expires_at is null;

    -- 2. Reconcile expired unpaid pending orders in deterministic order.
    --    Orders with a succeeded payment are excluded so they are never
    --    treated as ordinary unpaid cancellations.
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
        order by o.created_at asc, o.id asc
        for update of o
    loop
        v_has_items := exists (
            select 1
            from public.order_items oi
            where oi.order_id = v_order.id
        );
        v_has_created_audit := exists (
            select 1
            from public.audit_logs a
            where a.actor_type = 'customer'
              and a.action = 'order.created'
              and a.resource = 'public.orders'
              and a.metadata->>'order_id' = v_order.id::text
        );

        v_stock_restored := false;
        v_skip_reason := null;

        if v_order.stock_restored_at is not null then
            v_skip_reason := 'already_restored';
        elsif not v_has_items then
            v_skip_reason := 'no_order_items';
        elsif not v_has_created_audit then
            v_skip_reason := 'unverified_reservation_provenance';
        else
            -- Lock product rows in deterministic ascending ID order.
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
            stock_restored_at = case
                when v_stock_restored then v_now
                else v_order.stock_restored_at
            end,
            updated_at = v_now
        where id = v_order.id;

        insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
        values (
            null,
            'system',
            'order.expired_reconciled',
            'public.orders',
            pg_catalog.jsonb_strip_nulls(
                pg_catalog.jsonb_build_object(
                    'order_id', v_order.id,
                    'previous_status', 'pending',
                    'new_status', 'cancelled',
                    'currency', v_order.currency,
                    'total', v_order.total,
                    'expires_at', v_order.expires_at,
                    'stock_restored', v_stock_restored,
                    'stock_restoration_skipped_reason', v_skip_reason,
                    'reason', 'historical_pending_order_expired'
                )
            )
        );

        v_reconciled_count := v_reconciled_count + 1;
    end loop;

    return v_reconciled_count;
end;
$$;

revoke all on function private.reconcile_expired_pending_orders(timestamptz)
    from public, anon, authenticated, shoppilot_api;

select private.reconcile_expired_pending_orders();

commit;
