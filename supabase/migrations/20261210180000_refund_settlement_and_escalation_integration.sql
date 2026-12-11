-- Phase 25 (T-25.3): Deterministic Refund Settlement, Escalation Integration,
-- Paid Cancellation Rejection Safeguard, and Cross-Workflow Race Fix
--
-- Forward-only migration:
--   1. Enforces unique non-null settlement_ref on shoppilot_ticket.refund_decisions
--      and adds commerce escalation queue index on public.escalations.
--   2. Updates public.mark_order_refunded to accept both 'internally_approved'
--      and 'approved' dispositions.
--   3. Creates scoped SECURITY DEFINER settlement and summary helpers:
--      - public.settle_refund_decision(uuid, uuid)
--      - public.get_refund_decision_summary(uuid, uuid)
--      - public.list_unsettled_approved_refunds(uuid, integer)
--      granted only to shoppilot_api.
--   4. Fixes shoppilot_ticket.evaluate_return_refund to treat pending_review
--      refund_decisions on the same order as 'already_reserved'.
--   5. Extends shoppilot_ticket.escalation_decisions, check_escalation_receipt,
--      review_receipt, escalation_review_projection, escalation_review_facts,
--      admin_escalation_queue, and decide_escalation to support direct-commerce
--      refund escalations (ticket_id IS NULL) while blocking rejection of paid
--      order_cancellation refunds.

begin;

-- =====================================================================
-- 1. Settlement uniqueness & commerce escalation queue index
-- =====================================================================

create unique index if not exists refund_decisions_settlement_ref_unique
    on shoppilot_ticket.refund_decisions (settlement_ref)
    where settlement_ref is not null;

create index if not exists escalations_admin_commerce_queue
    on public.escalations (status, created_at desc, id)
    where ticket_id is null and refund_decision_id is not null;

-- =====================================================================
-- 2. Update public.mark_order_refunded for approved dispositions
-- =====================================================================

create or replace function public.mark_order_refunded(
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

    if v_refund.disposition not in ('internally_approved', 'approved')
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

-- =====================================================================
-- 3. Deterministic Refund Settlement & Summary Functions
-- =====================================================================

create function public.settle_refund_decision(
    p_actor uuid,
    p_refund_decision_id uuid
)
returns table (
    replayed boolean,
    refund_decision_id uuid,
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
    decided_at timestamptz,
    escalation_id uuid,
    order_status public.order_status,
    return_id uuid,
    return_status text,
    cumulative_settled numeric(12, 2),
    paid_amount numeric(12, 2)
)
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_actor_role text;
    v_order_id uuid;
    v_order public.orders%rowtype;
    v_decision shoppilot_ticket.refund_decisions%rowtype;
    v_return public.returns%rowtype;
    v_has_return boolean := false;
    v_escalation_id uuid := null;
    v_succeeded_count integer := 0;
    v_payment public.payments%rowtype;
    v_has_payment boolean := false;
    v_facts shoppilot_ticket.order_facts%rowtype;
    v_has_facts boolean := false;
    v_paid_amount numeric(12, 2);
    v_other_settled numeric(12, 2) := 0;
    v_other_reserved numeric(12, 2) := 0;
    v_ext_completed numeric(12, 2) := 0;
    v_ext_reserved numeric(12, 2) := 0;
    v_cumulative_settled numeric(12, 2);
    v_total_obligations numeric(12, 2);
    v_settlement_ref text;
    v_previous_order_status public.order_status;
begin
    if p_refund_decision_id is null then
        raise exception 'Refund decision identifier is required' using errcode = '22023';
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

    select rd.order_id into v_order_id
    from shoppilot_ticket.refund_decisions rd
    where rd.id = p_refund_decision_id;

    if not found then
        raise exception 'Refund decision not found' using errcode = 'P0002';
    end if;

    -- Consistent lock ordering: orders -> refund_decisions -> returns/payments.
    select * into v_order
    from public.orders o
    where o.id = v_order_id
    for update;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    select * into v_decision
    from shoppilot_ticket.refund_decisions rd
    where rd.id = p_refund_decision_id
    for update;

    if not found or v_decision.order_id is distinct from v_order.id then
        raise exception 'Refund decision not found' using errcode = 'P0002';
    end if;

    if v_actor_role = 'customer' then
        if v_order.customer_id is distinct from p_actor then
            raise exception 'Order access denied' using errcode = '42501';
        end if;
        if v_decision.source_type not in ('order_cancellation', 'order_return')
           or v_decision.disposition is distinct from 'internally_approved'
           or v_decision.reason is distinct from 'within_limit'
        then
            raise exception 'Insufficient permissions' using errcode = '42501';
        end if;
    end if;

    if v_decision.source_type = 'order_return' then
        select * into v_return
        from public.returns r
        where r.order_id = v_order.id
          and r.status in ('requested', 'approved', 'completed')
        order by r.created_at desc, r.id desc
        limit 1
        for update;
        v_has_return := found;
    end if;

    select e.id into v_escalation_id
    from public.escalations e
    where e.refund_decision_id = v_decision.id
    order by e.created_at desc, e.id desc
    limit 1;

    -- Verify authoritative payment and financial-fact evidence.
    select count(*)::integer into v_succeeded_count
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded';

    select * into v_facts
    from shoppilot_ticket.order_facts f
    where f.order_id = v_order.id
    order by f.revision desc
    limit 1;
    v_has_facts := found;

    if v_has_facts then
        if v_facts.conflicting
           or (v_facts.currency is not null and v_facts.currency is distinct from v_order.currency)
           or coalesce(v_facts.completed_external_refunds, 0) < 0
           or coalesce(v_facts.external_reservations, 0) < 0
        then
            raise exception 'Conflicting or unsupported order financial facts' using errcode = '23514';
        end if;
    end if;

    if v_decision.source_type in ('order_cancellation', 'order_return') then
        if v_succeeded_count <> 1 or v_decision.payment_id is null then
            raise exception 'Missing or contradictory succeeded payment evidence' using errcode = '23514';
        end if;

        select * into v_payment
        from public.payments p
        where p.id = v_decision.payment_id
          and p.order_id = v_order.id
          and p.status = 'succeeded'
        for share;

        if not found then
            raise exception 'Missing or contradictory succeeded payment evidence' using errcode = '23514';
        end if;
        v_has_payment := true;

        if v_payment.customer_id is distinct from v_order.customer_id
           or v_payment.currency is distinct from v_order.currency
           or v_payment.amount is distinct from v_order.total
           or v_payment.amount <= 0
        then
            raise exception 'Order and payment financial evidence mismatch' using errcode = '23514';
        end if;

        if v_has_facts and v_facts.settled_amount is not null and v_facts.settled_amount is distinct from v_payment.amount then
            raise exception 'Conflicting order financial facts' using errcode = '23514';
        end if;

        v_paid_amount := v_payment.amount;
    else
        if v_succeeded_count > 1 then
            raise exception 'Contradictory succeeded payment evidence' using errcode = '23514';
        end if;

        if v_succeeded_count = 1 then
            select * into strict v_payment
            from public.payments p
            where p.order_id = v_order.id
              and p.status = 'succeeded'
            for share;
            v_has_payment := true;

            if v_payment.customer_id is distinct from v_order.customer_id
               or v_payment.currency is distinct from v_order.currency
               or v_payment.amount is distinct from v_order.total
               or v_payment.amount <= 0
            then
                raise exception 'Order and payment financial evidence mismatch' using errcode = '23514';
            end if;

            if v_has_facts and v_facts.settled_amount is not null and v_facts.settled_amount is distinct from v_payment.amount then
                raise exception 'Conflicting order financial facts' using errcode = '23514';
            end if;

            v_paid_amount := v_payment.amount;
        else
            if not v_has_facts
               or v_facts.payment_state is distinct from 'settled'
               or v_facts.currency is distinct from v_order.currency
               or v_facts.settled_amount is null
               or v_facts.settled_amount is distinct from v_order.total
               or v_facts.settled_amount <= 0
            then
                raise exception 'Missing or contradictory payment evidence' using errcode = '23514';
            end if;
            v_paid_amount := v_facts.settled_amount;
        end if;
    end if;

    v_ext_completed := coalesce(case when v_has_facts then v_facts.completed_external_refunds else 0 end, 0);
    v_ext_reserved := coalesce(case when v_has_facts then v_facts.external_reservations else 0 end, 0);

    -- Idempotent replay for already-settled decisions.
    if v_decision.settlement = 'settled' then
        if v_decision.settled_at is null or v_decision.settlement_ref is null then
            raise exception 'Corrupted settled refund decision state' using errcode = '23514';
        end if;

        select coalesce(pg_catalog.sum(rd.reserved_amount), 0.00)
        into v_other_settled
        from shoppilot_ticket.refund_decisions rd
        where rd.order_id = v_order.id
          and rd.settlement = 'settled';

        v_cumulative_settled := (v_other_settled + v_ext_completed)::numeric(12, 2);

        return query
        select
            true,
            v_decision.id,
            v_decision.order_id,
            v_decision.source_type,
            v_decision.currency,
            v_decision.calculated_amount::numeric(12, 2),
            v_decision.reserved_amount::numeric(12, 2),
            v_decision.disposition,
            v_decision.reason,
            v_decision.settlement,
            v_decision.settled_at,
            v_decision.settlement_ref,
            v_decision.decided_at,
            v_escalation_id,
            v_order.status,
            v_return.id,
            v_return.status,
            v_cumulative_settled,
            v_paid_amount;
        return;
    end if;

    if v_decision.disposition not in ('internally_approved', 'approved') then
        raise exception 'Refund decision is not approved for settlement' using errcode = '23514';
    end if;

    if v_decision.settlement not in ('not_settled', 'pending_settlement', 'failed') then
        raise exception 'Refund decision cannot be settled from state: %', v_decision.settlement
            using errcode = '23514';
    end if;

    if v_decision.currency not in ('INR', 'USD')
       or v_decision.currency is distinct from v_order.currency
    then
        raise exception 'Refund currency does not match order currency' using errcode = '23514';
    end if;

    if v_decision.requested_scope is distinct from 'whole_order' then
        raise exception 'Whole-order refund scope required' using errcode = '23514';
    end if;

    if v_decision.calculated_amount is null
       or v_decision.calculated_amount <= 0
       or v_decision.reserved_amount is null
       or v_decision.reserved_amount is distinct from v_decision.calculated_amount
    then
        raise exception 'Refund decision reservation amount is invalid' using errcode = '23514';
    end if;

    if v_order.status not in ('confirmed', 'delivered', 'cancelled') then
        raise exception 'Order cannot be settled from status: %', v_order.status
            using errcode = '23514';
    end if;

    if v_decision.source_type = 'order_cancellation' and v_order.status is distinct from 'cancelled' then
        raise exception 'Cancelled order required for cancellation refund settlement' using errcode = '23514';
    end if;

    if v_decision.source_type = 'order_return' then
        if v_order.status is distinct from 'delivered'
           or not v_has_return
           or v_return.status not in ('requested', 'approved')
        then
            raise exception 'Active return on delivered order required for return settlement'
                using errcode = '23514';
        end if;
    end if;

    -- Recalculate cumulative settled amounts and outstanding reservations under order lock.
    select
        coalesce(pg_catalog.sum(rd.reserved_amount) filter (where rd.settlement = 'settled'), 0.00),
        coalesce(pg_catalog.sum(rd.reserved_amount) filter (
            where rd.disposition in ('internally_approved', 'approved')
              and rd.settlement in ('not_settled', 'pending_settlement')
        ), 0.00)
    into v_other_settled, v_other_reserved
    from shoppilot_ticket.refund_decisions rd
    where rd.order_id = v_order.id
      and rd.id <> v_decision.id;

    v_cumulative_settled := (v_other_settled + v_ext_completed + v_decision.reserved_amount)::numeric(12, 2);
    v_total_obligations := (v_cumulative_settled + v_other_reserved + v_ext_reserved)::numeric(12, 2);

    if v_total_obligations > v_paid_amount or v_cumulative_settled > v_paid_amount then
        raise exception 'Refund settlement exceeds authoritative refundable balance' using errcode = '23514';
    end if;

    v_settlement_ref := 'SIM-REF-' || pg_catalog.upper(pg_catalog.replace(pg_catalog.gen_random_uuid()::text, '-', ''));

    update shoppilot_ticket.refund_decisions rd
    set settlement = 'settled',
        settled_at = v_now,
        settlement_ref = v_settlement_ref
    where rd.id = v_decision.id
      and rd.settlement in ('not_settled', 'pending_settlement', 'failed')
    returning * into strict v_decision;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        v_actor_role::public.actor_type,
        'refund.settled',
        'shoppilot_ticket.refund_decisions',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'order_id', v_order.id,
                'decision_id', v_decision.id,
                'source_type', v_decision.source_type,
                'escalation_id', v_escalation_id,
                'return_id', v_return.id,
                'amount', v_decision.reserved_amount,
                'currency', v_decision.currency,
                'settlement', v_decision.settlement,
                'settlement_ref', v_decision.settlement_ref,
                'cumulative_settled', v_cumulative_settled,
                'paid_amount', v_paid_amount
            )
        )
    );

    if v_decision.source_type = 'order_return' and v_has_return and v_return.status <> 'completed' then
        update public.returns r
        set status = 'completed',
            updated_at = v_now
        where r.id = v_return.id
        returning * into strict v_return;

        insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
        values (
            p_actor,
            v_actor_role::public.actor_type,
            'return.completed',
            'public.returns',
            pg_catalog.jsonb_build_object(
                'return_id', v_return.id,
                'order_id', v_order.id,
                'refund_decision_id', v_decision.id,
                'inventory_disposition', v_return.inventory_disposition
            )
        );
    end if;

    if v_cumulative_settled = v_paid_amount and v_order.status is distinct from 'refunded' then
        v_previous_order_status := v_order.status;

        update public.orders o
        set status = 'refunded',
            updated_at = v_now
        where o.id = v_order.id
        returning * into strict v_order;

        insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
        values (
            p_actor,
            v_actor_role::public.actor_type,
            'order.refunded',
            'public.orders',
            pg_catalog.jsonb_build_object(
                'order_id', v_order.id,
                'refund_decision_id', v_decision.id,
                'previous_status', v_previous_order_status::text,
                'new_status', 'refunded',
                'settled_total', v_cumulative_settled,
                'currency', v_order.currency,
                'settlement_ref', v_decision.settlement_ref
            )
        );
    end if;

    return query
    select
        false,
        v_decision.id,
        v_decision.order_id,
        v_decision.source_type,
        v_decision.currency,
        v_decision.calculated_amount::numeric(12, 2),
        v_decision.reserved_amount::numeric(12, 2),
        v_decision.disposition,
        v_decision.reason,
        v_decision.settlement,
        v_decision.settled_at,
        v_decision.settlement_ref,
        v_decision.decided_at,
        v_escalation_id,
        v_order.status,
        v_return.id,
        v_return.status,
        v_cumulative_settled,
        v_paid_amount;
end;
$$;

revoke all on function public.settle_refund_decision(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.settle_refund_decision(uuid, uuid)
    to shoppilot_api;

create function public.get_refund_decision_summary(
    p_actor uuid,
    p_refund_decision_id uuid
)
returns table (
    refund_decision_id uuid,
    escalation_id uuid,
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
        d.source_type,
        d.currency,
        d.calculated_amount::numeric(12, 2),
        d.reserved_amount::numeric(12, 2),
        d.disposition,
        d.reason,
        d.settlement,
        d.settled_at,
        d.settlement_ref,
        d.decided_at
    from shoppilot_ticket.refund_decisions d
    left join public.escalations e on e.refund_decision_id = d.id
    where d.id = p_refund_decision_id;
end;
$$;

revoke all on function public.get_refund_decision_summary(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.get_refund_decision_summary(uuid, uuid)
    to shoppilot_api;

create function public.list_unsettled_approved_refunds(
    p_actor uuid,
    p_limit integer default 50
)
returns table (
    refund_decision_id uuid
)
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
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

    if p_limit is null or p_limit not between 1 and 100 then
        raise exception 'Invalid limit' using errcode = '22023';
    end if;

    return query
    select d.id
    from shoppilot_ticket.refund_decisions d
    where d.disposition in ('internally_approved', 'approved')
      and d.settlement in ('not_settled', 'pending_settlement', 'failed')
      and d.source_type in ('order_cancellation', 'order_return')
    order by d.decided_at asc, d.id asc
    limit p_limit;
end;
$$;

revoke all on function public.list_unsettled_approved_refunds(uuid, integer)
    from public, anon, authenticated, service_role;
grant execute on function public.list_unsettled_approved_refunds(uuid, integer)
    to shoppilot_api;

-- =====================================================================
-- 4. Fix evaluate_return_refund cross-workflow pending_review check
-- =====================================================================

create or replace function shoppilot_ticket.evaluate_return_refund(target uuid, evaluated_at timestamptz)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare f shoppilot_ticket.order_facts%rowtype; p shoppilot_ticket.return_policies%rowtype;
    o public.orders%rowtype; items jsonb; eligibility text := 'undetermined'; reason text;
    finance_reason text; net numeric; policy_amount numeric; balance numeric; local_reservations numeric;
    has_pending_review boolean := false;
begin
    select * into o from public.orders where id=target;
    select * into f from shoppilot_ticket.order_facts where order_id=target order by revision desc limit 1;
    select * into p from shoppilot_ticket.return_policies where id=f.policy_id and origin=f.origin;
    if not shoppilot_ticket.synthetic_enabled() then reason := 'financial_mode_off';
    elsif f.conflicting then reason := 'conflicting_facts';
    elsif f.policy_id is null or p.id is null then reason := 'unknown_policy';
    elsif p.origin<>'synthetic' or f.origin<>'synthetic' or f.purchased_at<p.effective_from
        or f.purchased_at>=p.effective_until
        or o.currency is distinct from p.currency
        or (f.currency is not null and (f.currency<>p.currency or f.currency is distinct from o.currency))
        then reason := 'policy_scope_mismatch';
    elsif f.delivered_at is null then reason := 'missing_delivery';
    elsif f.delivered_at>evaluated_at or f.delivered_at<f.purchased_at then reason := 'invalid_delivery';
    else
        items := shoppilot_ticket.order_items_identity(target);
        if items->>'valid' is distinct from 'true' or items->>'digest' is distinct from encode(f.item_digest,'hex')
           or (items->>'count')::integer is distinct from f.item_count then reason := 'incomplete_item_set';
        elsif f.any_final_sale is null then reason := 'unknown_final_sale';
        elsif p.require_condition and f.condition_ok is null then reason := 'missing_condition';
        elsif p.require_packaging and f.packaging_ok is null then reason := 'missing_packaging';
        elsif f.prior_return_count is null then reason := 'unknown_return_history';
        else
            reason := case
                when o.status<>p.eligible_status then 'status_excluded'
                when (evaluated_at at time zone p.timezone_name)::date -
                     (f.delivered_at at time zone p.timezone_name)::date > p.window_days then 'outside_window'
                when f.any_final_sale then 'final_sale'
                when p.require_condition and not f.condition_ok then 'condition_excluded'
                when p.require_packaging and not f.packaging_ok then 'packaging_excluded'
                when f.prior_return_count>0 then 'prior_return'
            end;
            eligibility := case when reason is null then 'eligible' else 'ineligible' end;
        end if;
    end if;
    if eligibility='eligible' then
        if f.payment_state='unpaid' then finance_reason := 'unpaid';
        elsif f.payment_state is distinct from 'settled' or f.currency is distinct from p.currency
            or o.currency is distinct from p.currency
            or f.gross_merchandise is null or f.discount is null or f.tax is null or f.shipping is null
            or f.ledger_complete_at is null or f.ledger_complete_at>evaluated_at
            or f.ledger_complete_at<evaluated_at-interval '24 hours'
            then finance_reason := 'unknown_financial_basis';
        else
            select coalesce(sum(reserved_amount),0),
                   coalesce(bool_or(disposition='pending_review' and source_type in ('order_cancellation','order_return')), false)
                into local_reservations, has_pending_review
                from shoppilot_ticket.refund_decisions
                where order_id=target and disposition in ('internally_approved','pending_review');
            net := f.gross_merchandise-f.discount;
            policy_amount := net + case when p.include_tax then f.tax else 0 end
                + case when p.include_shipping then f.shipping else 0 end;
            balance := f.settled_amount-f.completed_external_refunds-f.external_reservations-local_reservations;
            finance_reason := case
                when net<0 or net+f.tax+f.shipping<>f.settled_amount or balance<0
                    or policy_amount>f.settled_amount then 'financial_conflict'
                when f.external_reservations+local_reservations>0 or has_pending_review then 'already_reserved'
                when balance=0 and f.completed_external_refunds>0 then 'already_refunded'
                when policy_amount=0 then 'zero_refundable'
                when f.completed_external_refunds>0 or policy_amount>balance then 'partial_refund_unsupported'
            end;
        end if;
    end if;
    return jsonb_build_object('eligibility',eligibility,'reason',reason,'finance_reason',finance_reason,
        'policy_id',p.id,'facts_revision',f.revision,'currency',p.currency,
        'amount',case when eligibility='eligible' and finance_reason is null then policy_amount::text end,
        'approval_limit',p.auto_approval_limit::text);
end;
$$;

-- =====================================================================
-- 5. Extend escalation_decisions & review projections for commerce scope
-- =====================================================================

do $$
declare
    currency_check text;
begin
    select c.conname into strict currency_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.escalation_decisions'::regclass
      and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) like '%currency = ''USD''::text%';

    execute pg_catalog.format(
        'alter table shoppilot_ticket.escalation_decisions drop constraint %I',
        currency_check
    );
end;
$$;

alter table shoppilot_ticket.escalation_decisions
    alter column ticket_id drop not null,
    alter column job_id drop not null,
    alter column message_id drop not null,
    add constraint escalation_decisions_scope_shape check (
        (
            escalation_type in ('verify_facts', 'support_remedy')
            and ticket_id is not null and job_id is not null and message_id is not null
            and num_nonnulls(refund_decision_id, order_id, currency, calculated_amount, settlement,
                facts_revision, policy_id, policy_version, prior_disposition, prior_reason,
                prior_reserved_amount, disposition, reason, reserved_amount) = 0
        )
        or (
            ticket_id is not null and job_id is not null and message_id is not null
            and refund_decision_id is not null and order_id is not null and currency = 'USD'
            and calculated_amount is not null and calculated_amount > 0
            and settlement = 'not_settled' and facts_revision is not null
            and policy_id is not null and policy_version is not null
            and prior_disposition is not null and prior_reason is not null and prior_reserved_amount is not null
            and disposition is not null and reason is not null and reserved_amount is not null
            and (
                (escalation_type = 'refund_decision' and prior_disposition = 'pending_review' and prior_reserved_amount = 0
                 and ((action = 'approve' and disposition = 'internally_approved' and reason = 'human_approved' and reserved_amount = calculated_amount)
                      or (action = 'reject' and disposition = 'rejected' and reason = 'human_rejected' and reserved_amount = 0)))
                or (escalation_type = 'fulfillment_review' and action = 'acknowledge'
                    and prior_disposition = 'internally_approved' and disposition = prior_disposition
                    and reason = prior_reason and reserved_amount = prior_reserved_amount)
            )
        )
        or (
            ticket_id is null and job_id is null and message_id is null
            and escalation_type = 'refund_decision'
            and refund_decision_id is not null and order_id is not null and currency in ('USD', 'INR')
            and calculated_amount is not null and calculated_amount > 0
            and settlement = 'not_settled'
            and prior_disposition = 'pending_review' and prior_reason is not null and prior_reserved_amount = 0
            and disposition is not null and reason is not null and reserved_amount is not null
            and (
                (action = 'approve' and disposition = 'internally_approved' and reason = 'human_approved' and reserved_amount = calculated_amount)
                or (action = 'reject' and disposition = 'rejected' and reason = 'human_rejected' and reserved_amount = 0)
            )
        )
    );

create or replace function shoppilot_ticket.check_escalation_receipt() returns trigger
language plpgsql set search_path = '' as $$
begin
    if new.ticket_id is null then
        if new.job_id is not null or new.message_id is not null then
            raise exception 'Direct-commerce escalation receipt must not reference ticket job or message'
                using errcode = '23514';
        end if;
        if not exists (
            select 1
            from public.escalations e
            where e.id = new.escalation_id
              and e.ticket_id is null
              and e.ticket_job_id is null
              and e.refund_decision_id = new.refund_decision_id
              and e.status::text = new.outcome
              and e.resolved_by = new.actor_id
              and e.resolved_at = new.decided_at
        ) or not exists (
            select 1
            from shoppilot_ticket.refund_decisions d
            where d.id = new.refund_decision_id
              and d.ticket_id is null
              and d.job_id is null
              and d.source_type in ('order_cancellation', 'order_return')
              and (d.order_id, d.currency, d.calculated_amount, d.settlement, d.disposition, d.reason, d.reserved_amount)
                  is not distinct from
                  (new.order_id, new.currency, new.calculated_amount, new.settlement, new.disposition, new.reason, new.reserved_amount)
        ) or new.outcome_digest is distinct from shoppilot_ticket.review_outcome_digest(new) then
            raise exception 'Escalation receipt does not match committed outcome' using errcode = '23514';
        end if;
        return new;
    end if;

    if not exists (
        select 1 from public.escalations e join public.ticket_messages m on m.id=new.message_id
        where e.id=new.escalation_id and e.ticket_id=new.ticket_id and m.ticket_id=new.ticket_id
          and e.refund_decision_id is not distinct from new.refund_decision_id
          and e.status::text=new.outcome and e.resolved_by=new.actor_id and e.resolved_at=new.decided_at
          and m.sender_type='admin' and m.sender_id=new.actor_id and not m.is_internal
    ) or (new.refund_decision_id is not null and not exists (
        select 1 from shoppilot_ticket.refund_decisions d
        join shoppilot_ticket.return_policies p on p.id=d.policy_id and p.origin=d.origin
        where d.id=new.refund_decision_id and d.ticket_id=new.ticket_id and d.job_id=new.job_id
          and (d.order_id,d.currency,d.calculated_amount,d.settlement,d.facts_revision,d.policy_id,p.version,
               d.disposition,d.reason,d.reserved_amount)
              is not distinct from
              (new.order_id,new.currency,new.calculated_amount,new.settlement,new.facts_revision,new.policy_id,
               new.policy_version,new.disposition,new.reason,new.reserved_amount)
    )) or new.outcome_digest is distinct from shoppilot_ticket.review_outcome_digest(new) then
        raise exception 'Escalation receipt does not match committed outcome' using errcode='23514';
    end if;
    return new;
end;
$$;

create or replace function shoppilot_ticket.review_receipt(r shoppilot_ticket.escalation_decisions,replayed boolean)
returns jsonb language plpgsql stable set search_path = '' as $$
begin
    if r.outcome_digest is distinct from shoppilot_ticket.review_outcome_digest(r) then
        raise exception 'Invalid escalation decision receipt';
    end if;
    return jsonb_build_object(
        'decision_id',r.id,'escalation_id',r.escalation_id,'action',r.action,
        'outcome',r.outcome,'status',r.outcome,'client_request_id',r.client_request_id,
        'fingerprint',r.applied_fingerprint,'replayed',replayed,'reason_present',r.decision_reason is not null,
        'decided_at',r.decided_at,
        'message',case when r.message_id is not null then jsonb_build_object('id',r.message_id) else null end,
        'refund',case when r.refund_decision_id is not null then jsonb_build_object(
            'decision_id',r.refund_decision_id,'disposition',r.disposition,'reason',r.reason,
            'currency',r.currency,'calculated_amount',(r.calculated_amount::numeric(12,2))::text,
            'reserved_amount',(r.reserved_amount::numeric(12,2))::text,'settlement',r.settlement)
        end
    );
end;
$$;

create or replace function shoppilot_ticket.escalation_review_projection(target uuid)
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
    select jsonb_build_object(
        'escalation_id', e.id,
        'scope', case
            when e.ticket_id is not null then 'ticket'
            when e.refund_decision_id is not null then 'commerce'
            else 'conversation'
        end,
        'type', e.type,
        'status', e.status,
        'created_at', e.created_at,
        'resolved_at', e.resolved_at,
        'resolved_by', e.resolved_by,
        'ticket_id', e.ticket_id,
        'ticket_job_id', e.ticket_job_id,
        'refund_decision_id', e.refund_decision_id,
        'proposal_is_object', coalesce(jsonb_typeof(e.proposed_action) = 'object', false),
        'proposal_bytes', octet_length(e.proposed_action::text),
        'proposed_required_decision', case when jsonb_typeof(e.proposed_action) = 'object'
            then e.proposed_action->>'required_decision' end,
        'proposed_reason', case when jsonb_typeof(e.proposed_action) = 'object'
            and e.proposed_action->>'reason' ~ '^[a-z][a-z0-9_]{0,63}$'
            then e.proposed_action->>'reason' end,
        'proposed_order_id', case when jsonb_typeof(e.proposed_action) = 'object'
            then e.proposed_action->>'order_id' end,
        'ticket_order_id', t.order_id,
        'ticket_status', t.status,
        'ticket_priority', t.priority,
        'ticket_subject', left(t.subject, 200),
        'ticket_assigned_to_type', t.assigned_to_type,
        'ticket_assigned_admin_id', t.assigned_admin_id,
        'ticket_created_at', t.created_at,
        'ticket_updated_at', t.updated_at,
        'job_generation', j.generation,
        'job_status', j.status,
        'job_outcome', j.outcome,
        'job_created_at', j.created_at,
        'job_completed_at', j.completed_at,
        'latest_generation', (
            select max(g.generation) from shoppilot_ticket.jobs g
            where g.ticket_id = e.ticket_id
        ),
        'decision_id', d.id,
        'decision_source_type', d.source_type,
        'decision_ticket_id', d.ticket_id,
        'decision_job_id', d.job_id,
        'decision_order_id', d.order_id,
        'decision_disposition', d.disposition,
        'decision_reason', d.reason,
        'decision_currency', d.currency,
        'calculated_amount', d.calculated_amount::text,
        'reserved_amount', d.reserved_amount::text
    ) || jsonb_build_object(
        'settlement', d.settlement,
        'settled_at', d.settled_at,
        'settlement_ref', d.settlement_ref,
        'decided_at', d.decided_at,
        'facts_revision', d.facts_revision,
        'policy_id', d.policy_id,
        'policy_version', p.version,
        'order_id', o.id,
        'order_status', o.status,
        'order_currency', o.currency,
        'order_total', o.total::text,
        'order_created_at', o.created_at,
        'return_id', ret.id,
        'return_status', ret.status,
        'financial_mode_enabled', shoppilot_ticket.synthetic_enabled(),
        'message', case when m.id is null then null else jsonb_build_object(
            'id', m.id,
            'content', m.content,
            'citations', m.citations,
            'created_at', m.created_at
        ) end
    )
    from public.escalations e
    left join public.tickets t on t.id = e.ticket_id
    left join shoppilot_ticket.jobs j
        on j.id = e.ticket_job_id and j.ticket_id = e.ticket_id
    left join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id
    left join shoppilot_ticket.return_policies p
        on p.id = d.policy_id and p.origin = d.origin
    left join public.orders o on o.id = coalesce(t.order_id, d.order_id)
    left join lateral (
        select r.id, r.status
        from public.returns r
        where r.order_id = d.order_id
          and d.source_type = 'order_return'
        order by r.created_at desc, r.id desc
        limit 1
    ) ret on true
    left join public.ticket_messages m
        on m.ai_job_id = e.ticket_job_id
       and m.ticket_id = e.ticket_id
       and m.sender_type = 'ai'
       and not m.is_internal
    where e.id = target;
$$;

create or replace function shoppilot_ticket.escalation_review_facts(target uuid) returns jsonb
language sql stable security definer set search_path = '' as $$
    select f.facts || pg_catalog.jsonb_build_object('fingerprint',
        pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(pg_catalog.jsonb_build_array(
            case when e.ticket_id is not null then 'phase13.v2' else 'phase25.v1' end,
            e.id,f.facts->'scope',e.type,e.status,
            pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(e.proposed_action::text,'UTF8')),'hex'),
            t.id,t.customer_id,t.order_id,t.status,t.assigned_to_type,t.assigned_admin_id,t.subject,t.description,
            e.ticket_job_id,f.facts->'job_generation',f.facts->'job_status',f.facts->'job_outcome',
            f.facts->'latest_generation',j.source,j.predecessor_id,
            e.refund_decision_id,d.ticket_id,d.job_id,d.order_id,d.disposition,d.reason,d.currency,
            (d.calculated_amount::numeric(12,2))::text,(d.reserved_amount::numeric(12,2))::text,
            d.settlement,d.origin,d.requested_scope,d.confirmation_message_id,d.facts_revision,d.policy_id,
            f.facts->'policy_version',f.facts->'financial_mode_enabled',
            o.customer_id,o.status,o.total::text,latest.revision,
            f.facts->'message'->'id',f.facts->'message'->'content',f.facts->'message'->'citations',
            confirmation.sender_id,confirmation.sender_type,confirmation.is_internal,confirmation.content,
            confirmation.in_reply_to_message_id,confirmation.confirms_whole_refund,confirmation.confirmed_order_id,
            prompt.ai_job_id,prompt.clarification_kind,prompt.sender_type,prompt.is_internal
        )::text,'UTF8')),'hex'))
    from public.escalations e
    cross join lateral (select shoppilot_ticket.escalation_review_projection(e.id) as facts) f
    left join public.tickets t on t.id=e.ticket_id
    left join shoppilot_ticket.jobs j on j.id=e.ticket_job_id
    left join shoppilot_ticket.refund_decisions d on d.id=e.refund_decision_id
    left join public.orders o on o.id=coalesce(t.order_id,d.order_id)
    left join public.ticket_messages confirmation on confirmation.id=d.confirmation_message_id
    left join public.ticket_messages prompt on prompt.id=confirmation.in_reply_to_message_id
    left join lateral (
        select revision from shoppilot_ticket.order_facts where order_id=d.order_id
        order by revision desc limit 1
    ) latest on true
    where e.id=target;
$$;

create or replace function shoppilot_ticket.admin_escalation_queue(
    p_status text,p_type text,p_limit integer,p_offset integer
) returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare total bigint; items jsonb;
begin
    if p_status is null or p_status not in ('pending','approved','rejected','acknowledged','superseded','resolved')
       or (p_type is not null and p_type not in ('verify_facts','support_remedy','refund_decision','fulfillment_review'))
       or p_limit is null or p_limit not between 1 and 50
       or p_offset is null or p_offset not between 0 and 100000 then
        return jsonb_build_object('error','invalid');
    end if;
    select count(*) into total from public.escalations e
    where (e.ticket_id is not null or e.refund_decision_id is not null)
      and e.status=p_status::public.escalation_status
      and (p_type is null or e.type=p_type);
    select coalesce(jsonb_agg(shoppilot_ticket.escalation_review_projection(page.id)
            - 'message' - 'ticket_subject' order by page.created_at desc,page.id),'[]'::jsonb)
    into items from (
        select id,created_at from public.escalations e
        where (e.ticket_id is not null or e.refund_decision_id is not null)
          and e.status=p_status::public.escalation_status
          and (p_type is null or e.type=p_type)
        order by e.created_at desc,e.id limit p_limit offset p_offset
    ) page;
    return jsonb_build_object('total',total,'items',items);
end;
$$;

create or replace function shoppilot_ticket.decide_escalation(
    actor uuid,target uuid,requested_action text,fingerprint text,request_key uuid,internal_reason text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    e public.escalations%rowtype; t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype;
    o public.orders%rowtype; d shoppilot_ticket.refund_decisions%rowtype;
    r shoppilot_ticket.escalation_decisions%rowtype;
    ret public.returns%rowtype;
    p_row public.payments%rowtype;
    f_row shoppilot_ticket.order_facts%rowtype;
    has_facts boolean := false;
    succeeded_count integer := 0;
    prior_obligations numeric(12, 2) := 0;
    owner_id uuid; linked_order uuid; parent_ticket uuid; parent_job uuid; linked_refund uuid;
    locked_identities uuid[];
    snapshot jsonb; facts jsonb; template text; normalized_reason text; audit_action text;
begin
    normalized_reason := shoppilot_ticket.normalize_review_reason(internal_reason);
    if actor is null or target is null or fingerprint is null or char_length(fingerprint)<>64
       or fingerprint !~ '^[0-9a-f]{64}$'
       or request_key is null or requested_action is null or requested_action not in ('approve','reject','acknowledge')
       or (internal_reason is not null and char_length(normalized_reason) not between 3 and 500)
       or (requested_action='reject' and normalized_reason is null) then
        return jsonb_build_object('error','invalid');
    end if;
    if current_setting('transaction_isolation')<>'read committed' then
        raise exception 'Escalation decisions require READ COMMITTED' using errcode='40001';
    end if;
    perform pg_advisory_xact_lock(hashtextextended('phase13.decision:'||actor::text||':'||request_key::text,0));
    select e0.ticket_id,e0.ticket_job_id,e0.refund_decision_id,
           coalesce(t0.customer_id, o0.customer_id),
           coalesce(t0.order_id, d0.order_id)
    into parent_ticket,parent_job,linked_refund,owner_id,linked_order
    from public.escalations e0
    left join public.tickets t0 on t0.id=e0.ticket_id
    left join shoppilot_ticket.refund_decisions d0 on d0.id=e0.refund_decision_id
    left join public.orders o0 on o0.id=d0.order_id
    where e0.id=target;

    locked_identities := shoppilot_ticket.lock_review_identities(actor,owner_id);
    if not actor=any(locked_identities) or not shoppilot_ticket.review_identity_allowed(actor,'admin') then
        return jsonb_build_object('error','forbidden');
    end if;
    select * into r from shoppilot_ticket.escalation_decisions
    where actor_id=actor and client_request_id=request_key;
    if found then
        if r.request_digest is distinct from
           shoppilot_ticket.review_request_digest(actor,target,requested_action,fingerprint,normalized_reason) then
            return jsonb_build_object('error','idempotency_conflict');
        end if;
        return shoppilot_ticket.review_receipt(r,true);
    end if;
    if parent_ticket is null and linked_refund is null then
        return jsonb_build_object('error','not_found');
    end if;

    -- Direct-commerce escalation path (ticket_id IS NULL, refund_decision_id IS NOT NULL)
    if parent_ticket is null then
        perform shoppilot_ticket.lock_synthetic_activation();
        if linked_order is not null then
            select * into o from public.orders where id=linked_order for update;
        end if;
        select * into e from public.escalations where id=target for update;
        if e.id is null then return jsonb_build_object('error','not_found'); end if;
        if e.status<>'pending' then return jsonb_build_object('error','terminal'); end if;
        if e.ticket_id is not null or e.ticket_job_id is not null or e.refund_decision_id is distinct from linked_refund
           or e.type<>'refund_decision'
           or not owner_id=any(locked_identities) or not shoppilot_ticket.review_identity_allowed(owner_id,'customer')
           or o.id is null or o.customer_id is distinct from owner_id
        then return jsonb_build_object('error','incompatible_state'); end if;

        select * into d from shoppilot_ticket.refund_decisions where id=linked_refund for update;
        if d.id is null or d.ticket_id is not null or d.job_id is not null
           or d.source_type not in ('order_cancellation','order_return')
           or d.order_id is distinct from o.id
           or d.currency not in ('USD','INR') or d.currency is distinct from o.currency
           or d.requested_scope is distinct from 'whole_order'
           or d.disposition<>'pending_review' or d.reserved_amount<>0 or d.settlement<>'not_settled'
           or d.calculated_amount is null or d.calculated_amount<=0
        then return jsonb_build_object('error','incompatible_state'); end if;

        if requested_action not in ('approve','reject') then
            return jsonb_build_object('error','incompatible_action');
        end if;
        -- Paid cancellation rejection safeguard: customer must not remain charged for a cancelled order.
        if d.source_type='order_cancellation' and requested_action='reject' then
            return jsonb_build_object('error','incompatible_action');
        end if;

        if jsonb_typeof(e.proposed_action) is distinct from 'object' or octet_length(e.proposed_action::text)>8192
           or e.proposed_action->>'required_decision' is distinct from 'refund_decision'
           or e.proposed_action->>'order_id' is null
           or not pg_input_is_valid(e.proposed_action->>'order_id','uuid')
           or (e.proposed_action->>'order_id')::uuid is distinct from o.id
        then return jsonb_build_object('error','incompatible_state'); end if;

        if d.source_type='order_cancellation' and o.status is distinct from 'cancelled' then
            return jsonb_build_object('error','incompatible_state');
        end if;

        if d.source_type='order_return' then
            if o.status is distinct from 'delivered' then
                return jsonb_build_object('error','incompatible_state');
            end if;
            select * into ret from public.returns
            where order_id=o.id and status in ('requested','approved')
            order by created_at desc, id desc limit 1
            for update;
            if not found or ret.status is distinct from 'requested' then
                return jsonb_build_object('error','incompatible_state');
            end if;
        end if;

        snapshot := shoppilot_ticket.escalation_review_facts(e.id);
        if snapshot->>'fingerprint' is distinct from fingerprint then
            return jsonb_build_object('error','stale_fingerprint');
        end if;

        if requested_action='approve' then
            select count(*)::integer into succeeded_count
            from public.payments p where p.order_id=o.id and p.status='succeeded';
            if succeeded_count<>1 or d.payment_id is null then
                return jsonb_build_object('error','incompatible_state');
            end if;
            select * into p_row from public.payments p
            where p.id=d.payment_id and p.order_id=o.id and p.status='succeeded' for share;
            if not found or p_row.customer_id is distinct from o.customer_id
               or p_row.currency is distinct from o.currency
               or p_row.amount is distinct from o.total or p_row.amount<=0 then
                return jsonb_build_object('error','incompatible_state');
            end if;

            select * into f_row from shoppilot_ticket.order_facts f
            where f.order_id=o.id order by f.revision desc limit 1;
            has_facts := found;
            if has_facts then
                if f_row.conflicting
                   or (f_row.currency is not null and f_row.currency is distinct from o.currency)
                   or (f_row.settled_amount is not null and f_row.settled_amount is distinct from p_row.amount)
                   or coalesce(f_row.completed_external_refunds,0)<0
                   or coalesce(f_row.external_reservations,0)<0 then
                    return jsonb_build_object('error','incompatible_state');
                end if;
            end if;

            select coalesce(sum(rd.reserved_amount),0) into prior_obligations
            from shoppilot_ticket.refund_decisions rd
            where rd.order_id=o.id and rd.id<>d.id
              and (rd.disposition in ('internally_approved','approved') or rd.settlement in ('pending_settlement','settled'));

            prior_obligations := prior_obligations
                + coalesce(case when has_facts then f_row.completed_external_refunds else 0 end, 0)
                + coalesce(case when has_facts then f_row.external_reservations else 0 end, 0);

            if prior_obligations + d.calculated_amount > p_row.amount then
                return jsonb_build_object('error','incompatible_state');
            end if;
        end if;

        r.id := gen_random_uuid();
        r.escalation_id := e.id; r.ticket_id := null; r.job_id := null; r.escalation_type := e.type;
        r.actor_id := actor; r.actor_role := 'admin'; r.action := requested_action;
        r.client_request_id := request_key; r.decision_reason := normalized_reason;
        r.expected_fingerprint := fingerprint; r.applied_fingerprint := snapshot->>'fingerprint';
        r.request_digest := shoppilot_ticket.review_request_digest(actor,target,requested_action,fingerprint,normalized_reason);
        r.decided_at := clock_timestamp();
        r.prior_disposition := d.disposition; r.prior_reason := d.reason; r.prior_reserved_amount := d.reserved_amount;

        if requested_action='approve' then
            update shoppilot_ticket.refund_decisions set disposition='internally_approved',
                reason='human_approved',reserved_amount=calculated_amount
            where id=d.id and disposition='pending_review' returning * into strict d;
            if d.source_type='order_return' then
                update public.returns set status='approved',updated_at=r.decided_at
                where id=ret.id and status='requested';
            end if;
            r.outcome := 'approved'; audit_action := 'escalation.approved';
        else
            update shoppilot_ticket.refund_decisions set disposition='rejected',reason='human_rejected'
            where id=d.id and disposition='pending_review' returning * into strict d;
            if d.source_type='order_return' then
                update public.returns set status='rejected',updated_at=r.decided_at
                where id=ret.id and status='requested';
            end if;
            r.outcome := 'rejected'; audit_action := 'escalation.rejected';
        end if;

        r.refund_decision_id := d.id; r.order_id := d.order_id; r.currency := d.currency;
        r.calculated_amount := d.calculated_amount; r.settlement := d.settlement;
        r.facts_revision := d.facts_revision; r.policy_id := d.policy_id;
        r.policy_version := (snapshot->>'policy_version')::integer;
        r.disposition := d.disposition; r.reason := d.reason; r.reserved_amount := d.reserved_amount;
        r.message_id := null;

        update public.escalations set status=r.outcome::public.escalation_status,resolved_at=r.decided_at,resolved_by=actor
        where id=e.id and status='pending';
        if not found then raise exception 'Escalation decision state changed'; end if;

        r.outcome_digest := shoppilot_ticket.review_outcome_digest(r);
        insert into shoppilot_ticket.escalation_decisions select (r).*;

        insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
        values(actor,'admin',audit_action,'public.escalations',jsonb_strip_nulls(jsonb_build_object(
            'escalation_id',e.id,'order_id',o.id,'source_type',d.source_type,'return_id',ret.id,
            'receipt_id',r.id,'refund_decision_id',d.id,'from_status','pending','to_status',r.outcome,
            'action',r.action,'has_reason',normalized_reason is not null,'fingerprint',fingerprint,
            'client_request_id',request_key)));

        if requested_action='approve' then
            insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
            values(actor,'admin','refund.reserved','shoppilot_ticket.refund_decisions',jsonb_build_object(
                'decision_id',d.id,'receipt_id',r.id,'order_id',o.id,'source_type',d.source_type,
                'amount',d.reserved_amount,'currency',d.currency,'settlement',d.settlement,
                'disposition',d.disposition));
        end if;

        return shoppilot_ticket.review_receipt(r,false);
    end if;

    -- Existing ticket-scoped escalation path
    perform shoppilot_ticket.lock_synthetic_activation();
    if linked_order is not null then
        select * into o from public.orders where id=linked_order for update;
    end if;
    select * into t from public.tickets where id=parent_ticket for update;
    select * into j from shoppilot_ticket.jobs where id=parent_job for update;
    select * into e from public.escalations where id=target for update;
    if e.id is null then return jsonb_build_object('error','not_found'); end if;
    if e.status<>'pending' then return jsonb_build_object('error','terminal'); end if;
    if (e.ticket_id,e.ticket_job_id,e.refund_decision_id) is distinct from (parent_ticket,parent_job,linked_refund)
       or t.id is null or (t.customer_id,t.order_id) is distinct from (owner_id,linked_order)
       or j.ticket_id is distinct from parent_ticket
       or not owner_id=any(locked_identities) or not shoppilot_ticket.review_identity_allowed(owner_id,'customer')
       or (linked_order is not null and o.customer_id is distinct from owner_id)
       or t.assigned_to_type<>'ai' or t.assigned_admin_id is not null or t.status<>'escalated'
       or j.status<>'succeeded' or j.outcome is distinct from 'escalated'
       or exists (select 1 from shoppilot_ticket.jobs q where q.ticket_id=t.id and q.generation>j.generation)
    then return jsonb_build_object('error','incompatible_state'); end if;
    if not (
        (e.type='refund_decision' and requested_action in ('approve','reject'))
        or (e.type='fulfillment_review' and requested_action='acknowledge')
        or (e.type in ('verify_facts','support_remedy') and requested_action='reject')
    ) then return jsonb_build_object('error','incompatible_action'); end if;
    if jsonb_typeof(e.proposed_action) is distinct from 'object' or octet_length(e.proposed_action::text)>8192
       or e.proposed_action->>'required_decision' is distinct from e.type
       or (e.proposed_action->>'order_id' is not null and (
           not pg_input_is_valid(e.proposed_action->>'order_id','uuid')
           or case when pg_input_is_valid(e.proposed_action->>'order_id','uuid')
                   then (e.proposed_action->>'order_id')::uuid is distinct from t.order_id end
       )) then return jsonb_build_object('error','incompatible_state'); end if;

    if e.type in ('refund_decision','fulfillment_review') then
        select * into d from shoppilot_ticket.refund_decisions where id=linked_refund for update;
        if d.id is null or d.order_id is distinct from t.order_id or (d.ticket_id,d.job_id) is distinct from (t.id,j.id)
           or d.origin<>'synthetic' or d.currency<>'USD' or d.currency is distinct from o.currency
           or d.settlement<>'not_settled'
           or d.calculated_amount is null or d.calculated_amount<=0
           or (e.type='refund_decision' and (d.disposition<>'pending_review' or d.reserved_amount<>0))
           or (e.type='fulfillment_review' and (d.disposition<>'internally_approved'
               or d.reason<>'within_limit' or d.reserved_amount<>d.calculated_amount))
        then return jsonb_build_object('error','incompatible_state'); end if;
        perform 1 from public.ticket_messages m where m.id in (
            d.confirmation_message_id,
            (select in_reply_to_message_id from public.ticket_messages where id=d.confirmation_message_id)
        ) order by m.id for share;
    elsif linked_refund is not null then return jsonb_build_object('error','incompatible_state'); end if;

    snapshot := shoppilot_ticket.escalation_review_facts(e.id);
    if snapshot->>'fingerprint' is distinct from fingerprint then
        return jsonb_build_object('error','stale_fingerprint');
    end if;
    if requested_action='approve' then
        if j.source<>'reply' or d.requested_scope<>'whole_order'
           or e.proposed_action->>'order_id' is null or e.proposed_action->>'reason' is distinct from d.reason
           or shoppilot_ticket.ticket_question(coalesce(t.description,t.subject))
              !~ '^(full refund|i (request|want|would like) a (full|whole-order) refund for (my|the|this) (linked )?order)$'
           or (t.description is not null and shoppilot_ticket.ticket_question(t.subject) not in
               ('question','support question','refund request','full refund',
                shoppilot_ticket.ticket_question(t.description))) then
            return jsonb_build_object('error','incompatible_state');
        end if;
        perform 1 from public.ticket_messages reply
        join public.ticket_messages prompt on prompt.id=reply.in_reply_to_message_id and prompt.ticket_id=reply.ticket_id
        where reply.id=d.confirmation_message_id and reply.ticket_id=t.id
          and reply.sender_type='customer' and reply.sender_id=t.customer_id and not reply.is_internal
          and reply.confirms_whole_refund and reply.confirmed_order_id=t.order_id
          and shoppilot_ticket.ticket_question(reply.content)='i confirm the full-order refund request'
          and prompt.ai_job_id=j.predecessor_id and prompt.sender_type='ai' and not prompt.is_internal
          and prompt.clarification_kind='refund_confirmation'
        for share of reply,prompt;
        if not found then return jsonb_build_object('error','incompatible_state'); end if;
        facts := shoppilot_ticket.evaluate_return_refund(t.order_id,clock_timestamp());
        if facts->>'eligibility' is distinct from 'eligible' or facts->>'finance_reason' is not null
           or facts->>'currency' is distinct from 'USD'
           or (facts->>'policy_id')::uuid is distinct from d.policy_id
           or (facts->>'facts_revision')::integer is distinct from d.facts_revision
           or (facts->>'amount')::numeric is distinct from d.calculated_amount
           or (d.reason='above_limit' and ((facts->>'approval_limit') is null
               or d.calculated_amount<=(facts->>'approval_limit')::numeric))
           or (d.reason='auto_approval_disabled' and facts->>'approval_limit' is not null)
           or not shoppilot_ticket.synthetic_enabled()
        then return jsonb_build_object('error','incompatible_state'); end if;
    end if;

    r.id := gen_random_uuid();
    r.escalation_id := e.id; r.ticket_id := t.id; r.job_id := j.id; r.escalation_type := e.type;
    r.actor_id := actor; r.actor_role := 'admin'; r.action := requested_action;
    r.client_request_id := request_key; r.decision_reason := normalized_reason;
    r.expected_fingerprint := fingerprint; r.applied_fingerprint := snapshot->>'fingerprint';
    r.request_digest := shoppilot_ticket.review_request_digest(actor,target,requested_action,fingerprint,normalized_reason);
    r.decided_at := clock_timestamp();
    if d.id is not null then
        r.prior_disposition := d.disposition; r.prior_reason := d.reason; r.prior_reserved_amount := d.reserved_amount;
    end if;

    case requested_action
        when 'approve' then
            update shoppilot_ticket.refund_decisions set disposition='internally_approved',
                reason='human_approved',reserved_amount=calculated_amount
            where id=d.id and disposition='pending_review' returning * into strict d;
            r.outcome := 'approved'; audit_action := 'escalation.approved';
            template := 'A team member approved the calculated refund of USD '||d.calculated_amount::numeric(12,2)::text||
                ' for internal processing. No refund has been settled and no money has been transferred.';
        when 'reject' then
            r.outcome := 'rejected'; audit_action := 'escalation.rejected';
            if d.id is not null then
                update shoppilot_ticket.refund_decisions set disposition='rejected',reason='human_rejected'
                where id=d.id and disposition='pending_review' returning * into strict d;
                template := 'A team member reviewed the calculated refund and did not approve it. No refund has been issued.';
            else
                template := 'A team member reviewed this request. No further automatic action was taken.';
            end if;
        when 'acknowledge' then
            r.outcome := 'acknowledged'; audit_action := 'escalation.acknowledged';
            template := 'A team member reviewed the recorded refund approval. No refund has been settled and no money has been transferred.';
    end case;
    if d.id is not null then
        r.refund_decision_id := d.id; r.order_id := d.order_id; r.currency := d.currency;
        r.calculated_amount := d.calculated_amount; r.settlement := d.settlement;
        r.facts_revision := d.facts_revision; r.policy_id := d.policy_id;
        r.policy_version := (snapshot->>'policy_version')::integer;
        r.disposition := d.disposition; r.reason := d.reason; r.reserved_amount := d.reserved_amount;
    end if;
    update public.escalations set status=r.outcome::public.escalation_status,resolved_at=r.decided_at,resolved_by=actor
    where id=e.id and status='pending';
    if not found then raise exception 'Escalation decision state changed'; end if;
    insert into public.ticket_messages(ticket_id,sender_type,sender_id,is_internal,content,created_at)
    values(t.id,'admin',actor,false,template,r.decided_at) returning id into r.message_id;
    r.outcome_digest := shoppilot_ticket.review_outcome_digest(r);
    insert into shoppilot_ticket.escalation_decisions select (r).*;
    insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
    values(actor,'admin',audit_action,'public.escalations',jsonb_strip_nulls(jsonb_build_object(
        'escalation_id',e.id,'ticket_id',t.id,'job_id',j.id,'receipt_id',r.id,'refund_decision_id',d.id,
        'message_id',r.message_id,'from_status','pending','to_status',r.outcome,'action',r.action,
        'has_reason',normalized_reason is not null,'fingerprint',fingerprint,'client_request_id',request_key)));
    if requested_action='approve' then
        insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
        values(actor,'admin','refund.reserved','shoppilot_ticket.refund_decisions',jsonb_build_object(
            'decision_id',d.id,'receipt_id',r.id,'amount',d.reserved_amount,'currency',d.currency,
            'settlement',d.settlement,'disposition',d.disposition));
    end if;
    return shoppilot_ticket.review_receipt(r,false);
end;
$$;

commit;
