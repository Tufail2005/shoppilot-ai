-- Phase 25 (T-25.1): Deterministic Order Cancellation, Inventory Provenance,
-- Minimum INR Financial-Fact Support, and Commerce Refund Decisions
--
-- Forward-only migration:
--   1. Fixes public.cancel_order_with_restoration(uuid, uuid, text) to enforce
--      the reservation-provenance safeguards (order_items + customer
--      'order.created' audit log) already used by historical reconciliation and
--      runtime expiry, so legacy/seeded orders never inflate inventory.
--   2. Relaxes shoppilot_ticket.order_facts monetary-currency constraint from
--      USD-only to ('USD', 'INR') for minimum INR support (PD-09).
--   3. Extends shoppilot_ticket.refund_decisions and public.escalations to
--      support direct commerce order-cancellation refund decisions and admin
--      escalations without fabricating synthetic ticket/job/message rows.
--   4. Creates public.order_cancellations for durable client_request_id +
--      SHA-256 fingerprint idempotency with RLS.
--   5. Creates scoped SECURITY DEFINER helper
--      public.create_cancellation_refund_decision(uuid, uuid) granted only to
--      shoppilot_api.

begin;

-- =====================================================================
-- 1. Fix public.cancel_order_with_restoration reservation provenance
-- =====================================================================

create or replace function public.cancel_order_with_restoration(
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
    v_has_items boolean;
    v_has_created_audit boolean;
    v_stock_restored boolean := false;
    v_skip_reason text := null;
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

    if v_order.stock_restored_at is not null then
        v_skip_reason := 'already_restored';
    elsif not v_has_items then
        v_skip_reason := 'no_order_items';
    elsif not v_has_created_audit then
        v_skip_reason := 'unverified_reservation_provenance';
    else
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
        stock_restored_at = case
            when v_stock_restored then v_now
            else v_order.stock_restored_at
        end,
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
                'stock_restoration_skipped_reason', v_skip_reason,
                'requires_refund', v_has_succeeded_payment,
                'reason', v_clean_reason
            )
        )
    );

    return v_order;
end;
$$;

revoke all on function public.cancel_order_with_restoration(uuid, uuid, text)
    from public, anon, authenticated, service_role;
grant execute on function public.cancel_order_with_restoration(uuid, uuid, text)
    to shoppilot_api;

-- =====================================================================
-- 2. Minimum INR support on shoppilot_ticket.order_facts
-- =====================================================================

do $$
declare
    facts_currency_check text;
begin
    select c.conname into strict facts_currency_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.order_facts'::regclass
      and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) like '%settled_amount IS NULL%'
      and pg_catalog.pg_get_constraintdef(c.oid) like '%''USD''::text%';

    execute pg_catalog.format(
        'alter table shoppilot_ticket.order_facts drop constraint %I',
        facts_currency_check
    );
end;
$$;

alter table shoppilot_ticket.order_facts
    add constraint order_facts_monetary_currency_check
    check (
        (settled_amount is null and gross_merchandise is null and discount is null and tax is null
         and shipping is null and completed_external_refunds is null and external_reservations is null)
        or currency in ('USD', 'INR')
    );

-- =====================================================================
-- 3. Extend refund_decisions & escalations for commerce cancellations
-- =====================================================================

alter table shoppilot_ticket.refund_decisions
    alter column ticket_id drop not null,
    alter column job_id drop not null,
    alter column facts_revision drop not null,
    alter column policy_id drop not null,
    alter column confirmation_message_id drop not null,
    add column source_type text not null default 'ticket'
        check (source_type in ('ticket', 'order_cancellation', 'order_return')),
    add column payment_id uuid references public.payments(id) on delete restrict,
    add constraint refund_decisions_scope_shape check (
        (
            source_type = 'ticket'
            and ticket_id is not null
            and job_id is not null
            and facts_revision is not null
            and policy_id is not null
            and confirmation_message_id is not null
        )
        or (
            source_type in ('order_cancellation', 'order_return')
            and ticket_id is null
            and job_id is null
            and confirmation_message_id is null
            and payment_id is not null
        )
    );

create unique index refund_decisions_one_active_commerce_per_order
    on shoppilot_ticket.refund_decisions (order_id)
    where source_type in ('order_cancellation', 'order_return')
      and disposition in ('pending_review', 'internally_approved');

alter table public.escalations
    drop constraint escalations_scope_shape,
    drop constraint escalations_refund_scope,
    add constraint escalations_scope_shape check (
        (conversation_id is not null and ticket_id is null and ticket_job_id is null and refund_decision_id is null)
        or (conversation_id is null and ticket_id is not null and ticket_job_id is not null
            and type in ('verify_facts', 'support_remedy', 'refund_decision', 'fulfillment_review'))
        or (conversation_id is null and ticket_id is null and ticket_job_id is null
            and refund_decision_id is not null and type = 'refund_decision')
    ),
    add constraint escalations_refund_scope check (
        refund_decision_id is null
        or (ticket_job_id is not null and type in ('refund_decision', 'fulfillment_review'))
        or (conversation_id is null and ticket_id is null and ticket_job_id is null and type = 'refund_decision')
    ),
    add constraint escalations_refund_decision_fkey
        foreign key (refund_decision_id)
        references shoppilot_ticket.refund_decisions(id) on delete restrict;

-- =====================================================================
-- 4. Durable idempotency table for order cancellations
-- =====================================================================

create table public.order_cancellations (
    id uuid primary key default gen_random_uuid(),
    order_id uuid not null references public.orders(id) on delete restrict,
    actor_id uuid not null references public.profiles(id) on delete restrict,
    actor_role public.user_role not null check (actor_role in ('customer', 'admin')),
    reason text,
    stock_restored boolean not null,
    refund_decision_id uuid references shoppilot_ticket.refund_decisions(id) on delete restrict,
    escalation_id uuid references public.escalations(id) on delete restrict,
    client_request_id uuid not null,
    request_fingerprint bytea not null check (octet_length(request_fingerprint) = 32),
    created_at timestamptz not null default now() check (isfinite(created_at)),

    constraint order_cancellations_one_per_order unique (order_id),
    constraint order_cancellations_actor_request_unique unique (actor_id, client_request_id),
    constraint order_cancellations_reason_shape
        check (reason is null or pg_catalog.char_length(pg_catalog.btrim(reason)) between 1 and 500)
);

alter table public.order_cancellations enable row level security;
alter table public.order_cancellations force row level security;

revoke all on public.order_cancellations from public, anon, authenticated;

create policy order_cancellations_select_own
    on public.order_cancellations
    for select
    to authenticated
    using (
        exists (
            select 1
            from public.orders o
            where o.id = order_id
              and o.customer_id = (select auth.uid())
        )
    );

grant select, insert on public.order_cancellations to shoppilot_api;

-- =====================================================================
-- 5. Scoped SECURITY DEFINER cancellation refund-decision helper
-- =====================================================================

create function public.create_cancellation_refund_decision(
    p_actor uuid,
    p_order_id uuid
)
returns table (
    stock_restored boolean,
    refund_decision_id uuid,
    escalation_id uuid,
    order_id uuid,
    currency text,
    calculated_amount numeric(12, 2),
    reserved_amount numeric(12, 2),
    disposition text,
    reason text,
    settlement text,
    decided_at timestamptz
)
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_actor_role text;
    v_order public.orders%rowtype;
    v_cancel_meta jsonb;
    v_previous_status text;
    v_stock_restored boolean := false;
    v_payment public.payments%rowtype;
    v_succeeded_count integer := 0;
    v_facts shoppilot_ticket.order_facts%rowtype;
    v_has_facts boolean := false;
    v_prior_reserved numeric := 0;
    v_limit numeric(12, 2);
    v_disposition text;
    v_reason text;
    v_reserved numeric(12, 2);
    v_decision shoppilot_ticket.refund_decisions%rowtype;
    v_escalation_id uuid := null;
begin
    if p_order_id is null then
        raise exception 'Order identifier is required' using errcode = '22023';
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

    if v_order.status is distinct from 'cancelled' then
        raise exception 'Order must be cancelled before creating refund decision' using errcode = '23514';
    end if;

    select a.metadata into v_cancel_meta
    from public.audit_logs a
    where a.action = 'order.cancelled'
      and a.resource = 'public.orders'
      and a.metadata->>'order_id' = v_order.id::text
    order by a.created_at desc, a.id desc
    limit 1;

    v_previous_status := v_cancel_meta->>'previous_status';
    v_stock_restored := coalesce((v_cancel_meta->>'stock_restored')::boolean, false);

    if v_previous_status not in ('pending', 'confirmed') then
        raise exception 'Missing cancellation audit state' using errcode = '23514';
    end if;

    select count(*)::integer into v_succeeded_count
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded';

    if v_previous_status = 'pending' then
        if v_succeeded_count > 0 then
            raise exception 'Contradictory payment evidence on pending order' using errcode = '23514';
        end if;
        return query
        select
            v_stock_restored,
            null::uuid,
            null::uuid,
            v_order.id,
            v_order.currency,
            null::numeric(12, 2),
            null::numeric(12, 2),
            null::text,
            null::text,
            null::text,
            null::timestamptz;
        return;
    end if;

    -- Confirmed order requires exactly one authoritative succeeded payment.
    if v_succeeded_count <> 1 then
        raise exception 'Missing or contradictory succeeded payment evidence' using errcode = '23514';
    end if;

    select * into strict v_payment
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded'
    for update;

    if v_payment.customer_id is distinct from v_order.customer_id
       or v_payment.currency is distinct from v_order.currency
       or v_payment.amount is distinct from v_order.total
       or v_order.currency not in ('INR', 'USD')
       or v_payment.amount <= 0
    then
        raise exception 'Order and payment financial evidence mismatch' using errcode = '23514';
    end if;

    -- Check optional order_facts consistency if any financial facts exist.
    select * into v_facts
    from shoppilot_ticket.order_facts f
    where f.order_id = v_order.id
    order by f.revision desc
    limit 1;
    v_has_facts := found;

    if v_has_facts then
        if v_facts.conflicting
           or (v_facts.currency is not null and v_facts.currency is distinct from v_order.currency)
           or (v_facts.settled_amount is not null and v_facts.settled_amount is distinct from v_payment.amount)
           or coalesce(v_facts.completed_external_refunds, 0) > 0
           or coalesce(v_facts.external_reservations, 0) > 0
        then
            raise exception 'Conflicting or unsupported order financial facts' using errcode = '23514';
        end if;
    end if;

    select coalesce(sum(d.reserved_amount), 0) into v_prior_reserved
    from shoppilot_ticket.refund_decisions d
    where d.order_id = v_order.id
      and d.disposition in ('internally_approved', 'pending_review');

    if v_prior_reserved > 0 or exists (
        select 1
        from shoppilot_ticket.refund_decisions d
        where d.order_id = v_order.id
          and d.disposition in ('internally_approved', 'pending_review')
    ) then
        raise exception 'Active refund decision already exists for order' using errcode = '23505';
    end if;

    -- PD-04: INR <= 500.00 inclusive, historical USD <= 50.00 inclusive.
    v_limit := case v_order.currency
        when 'INR' then 500.00
        when 'USD' then 50.00
    end;

    if v_payment.amount <= v_limit then
        v_disposition := 'internally_approved';
        v_reason := 'within_limit';
        v_reserved := v_payment.amount;
    else
        v_disposition := 'pending_review';
        v_reason := 'above_limit';
        v_reserved := 0;
    end if;

    insert into shoppilot_ticket.refund_decisions (
        order_id,
        source_type,
        payment_id,
        origin,
        currency,
        requested_scope,
        calculated_amount,
        disposition,
        reason,
        reserved_amount,
        settlement,
        decided_at
    )
    values (
        v_order.id,
        'order_cancellation',
        v_payment.id,
        'synthetic',
        v_order.currency,
        'whole_order',
        v_payment.amount,
        v_disposition,
        v_reason,
        v_reserved,
        'not_settled',
        v_now
    )
    returning * into v_decision;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        v_actor_role::public.actor_type,
        'refund_decision.created',
        'shoppilot_ticket.refund_decisions',
        pg_catalog.jsonb_build_object(
            'order_id', v_order.id,
            'payment_id', v_payment.id,
            'decision_id', v_decision.id,
            'source_type', 'order_cancellation',
            'currency', v_decision.currency,
            'calculated_amount', v_decision.calculated_amount,
            'reserved_amount', v_decision.reserved_amount,
            'disposition', v_decision.disposition,
            'reason', v_decision.reason,
            'settlement', v_decision.settlement
        )
    );

    if v_decision.disposition = 'pending_review' then
        insert into public.escalations (
            type,
            refund_decision_id,
            status,
            proposed_action,
            created_at
        )
        values (
            'refund_decision',
            v_decision.id,
            'pending',
            pg_catalog.jsonb_build_object(
                'required_decision', 'refund_decision',
                'source_type', 'order_cancellation',
                'order_id', v_order.id,
                'payment_id', v_payment.id,
                'refund_decision_id', v_decision.id,
                'currency', v_decision.currency,
                'amount', v_decision.calculated_amount::text,
                'reason', v_decision.reason
            ),
            v_now
        )
        returning id into v_escalation_id;

        insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
        values (
            p_actor,
            v_actor_role::public.actor_type,
            'escalation.created',
            'public.escalations',
            pg_catalog.jsonb_build_object(
                'escalation_id', v_escalation_id,
                'order_id', v_order.id,
                'refund_decision_id', v_decision.id,
                'type', 'refund_decision',
                'currency', v_decision.currency,
                'amount', v_decision.calculated_amount
            )
        );
    end if;

    return query
    select
        v_stock_restored,
        v_decision.id,
        v_escalation_id,
        v_decision.order_id,
        v_decision.currency,
        v_decision.calculated_amount::numeric(12, 2),
        v_decision.reserved_amount::numeric(12, 2),
        v_decision.disposition,
        v_decision.reason,
        v_decision.settlement,
        v_decision.decided_at;
end;
$$;

revoke all on function public.create_cancellation_refund_decision(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.create_cancellation_refund_decision(uuid, uuid)
    to shoppilot_api;

-- Also allow shoppilot_api to read a committed refund decision summary by ID
-- (without exposing raw shoppilot_ticket tables) for idempotent cancellation replays.
create function public.get_cancellation_refund_summary(
    p_actor uuid,
    p_refund_decision_id uuid
)
returns table (
    refund_decision_id uuid,
    escalation_id uuid,
    order_id uuid,
    currency text,
    calculated_amount numeric(12, 2),
    reserved_amount numeric(12, 2),
    disposition text,
    reason text,
    settlement text,
    decided_at timestamptz
)
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
    v_actor_role text;
    v_order_customer_id uuid;
begin
    if p_actor is null or p_refund_decision_id is null then
        return;
    end if;

    select p.role::text into v_actor_role
    from public.profiles p
    where p.id = p_actor
      and p.role in ('customer', 'admin');

    if v_actor_role is null then
        return;
    end if;

    select o.customer_id into v_order_customer_id
    from shoppilot_ticket.refund_decisions d
    join public.orders o on o.id = d.order_id
    where d.id = p_refund_decision_id;

    if not found then
        return;
    end if;

    if v_actor_role = 'customer' and v_order_customer_id is distinct from p_actor then
        return;
    end if;

    return query
    select
        d.id,
        e.id,
        d.order_id,
        d.currency,
        d.calculated_amount::numeric(12, 2),
        d.reserved_amount::numeric(12, 2),
        d.disposition,
        d.reason,
        d.settlement,
        d.decided_at
    from shoppilot_ticket.refund_decisions d
    left join public.escalations e on e.refund_decision_id = d.id
    where d.id = p_refund_decision_id;
end;
$$;

revoke all on function public.get_cancellation_refund_summary(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.get_cancellation_refund_summary(uuid, uuid)
    to shoppilot_api;

commit;
