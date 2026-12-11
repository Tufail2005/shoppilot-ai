-- Phase 25 (T-25.2): Deterministic Whole-Order Return Initiation
--
-- Forward-only migration:
--   Creates scoped SECURITY DEFINER helper public.initiate_order_return(...)
--   granted only to shoppilot_api, enforcing:
--     - Customer ownership and active profile checks
--     - Advisory lock + durable client_request_id + SHA-256 fingerprint idempotency
--     - Authoritative order lock (FOR UPDATE), status = 'delivered', and
--       active/completed return duplicate protection
--     - Authoritative delivery timestamp verification (no fallback to created_at)
--     - Applicable return_policies.window_days (or approved 30-day default)
--     - Authoritative payment / financial-fact verification, prior-obligation
--       and refundable-balance checks, PD-04 thresholds (<= 500.00 INR / <= 50.00 USD),
--       pending_inspection disposition, and atomic audit + escalation creation.

begin;

create function public.initiate_order_return(
    p_actor uuid,
    p_order_id uuid,
    p_reason text,
    p_client_request_id uuid,
    p_request_fingerprint bytea
)
returns table (
    replayed boolean,
    return_id uuid,
    return_order_id uuid,
    return_customer_id uuid,
    return_ticket_id uuid,
    return_reason text,
    return_status text,
    return_inventory_disposition text,
    return_restocked_at timestamptz,
    return_created_at timestamptz,
    return_updated_at timestamptz,
    order_id uuid,
    order_customer_id uuid,
    order_status public.order_status,
    order_total numeric(12, 2),
    order_currency text,
    order_created_at timestamptz,
    order_expires_at timestamptz,
    refund_decision_id uuid,
    escalation_id uuid,
    refund_order_id uuid,
    refund_currency text,
    refund_calculated_amount numeric(12, 2),
    refund_reserved_amount numeric(12, 2),
    refund_disposition text,
    refund_reason text,
    refund_settlement text,
    refund_decided_at timestamptz
)
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_actor_role text;
    v_clean_reason text;
    v_existing_return public.returns%rowtype;
    v_order public.orders%rowtype;
    v_decision shoppilot_ticket.refund_decisions%rowtype;
    v_escalation_id uuid := null;
    v_audit_delivery_count integer := 0;
    v_audit_delivered_at timestamptz := null;
    v_facts shoppilot_ticket.order_facts%rowtype;
    v_has_facts boolean := false;
    v_delivered_at timestamptz := null;
    v_purchase_at timestamptz;
    v_policy shoppilot_ticket.return_policies%rowtype;
    v_currency_policy_count integer := 0;
    v_matching_policy_count integer := 0;
    v_window_days integer := 30;
    v_timezone text := 'UTC';
    v_policy_id uuid := null;
    v_policy_origin text := 'synthetic';
    v_auto_limit numeric(12, 2);
    v_succeeded_count integer := 0;
    v_payment public.payments%rowtype;
    v_prior_decisions_reserved numeric := 0;
    v_prior_obligations numeric := 0;
    v_refundable_balance numeric(12, 2);
    v_disposition text;
    v_reason text;
    v_reserved numeric(12, 2);
    v_return public.returns%rowtype;
begin
    if p_order_id is null or p_client_request_id is null then
        raise exception 'Order identifier and client_request_id are required' using errcode = '22023';
    end if;

    if p_request_fingerprint is null or pg_catalog.octet_length(p_request_fingerprint) <> 32 then
        raise exception 'Valid 32-byte request fingerprint is required' using errcode = '22023';
    end if;

    v_clean_reason := pg_catalog.btrim(p_reason);
    if v_clean_reason is null
       or pg_catalog.char_length(v_clean_reason) < 1
       or pg_catalog.char_length(v_clean_reason) > 1000
    then
        raise exception 'Invalid return reason' using errcode = '22023';
    end if;

    if p_actor is not null then
        select p.role::text into v_actor_role
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'customer'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now);
    end if;

    if v_actor_role is null then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    perform pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended('order_return:' || p_actor::text || ':' || p_client_request_id::text, 0)
    );

    -- Resolve committed idempotency records before current eligibility checks.
    select * into v_existing_return
    from public.returns r
    where r.customer_id = p_actor
      and r.client_request_id = p_client_request_id;

    if found then
        if v_existing_return.request_fingerprint is distinct from p_request_fingerprint
           or v_existing_return.order_id is distinct from p_order_id
        then
            raise exception 'Return request ID conflict' using errcode = '23505';
        end if;

        select * into strict v_order
        from public.orders o
        where o.id = v_existing_return.order_id;

        select * into v_decision
        from shoppilot_ticket.refund_decisions d
        where d.order_id = v_existing_return.order_id
          and d.source_type = 'order_return'
        order by d.decided_at desc, d.id desc
        limit 1;

        if v_decision.id is not null then
            select e.id into v_escalation_id
            from public.escalations e
            where e.refund_decision_id = v_decision.id;
        end if;

        return query
        select
            true,
            v_existing_return.id,
            v_existing_return.order_id,
            v_existing_return.customer_id,
            v_existing_return.ticket_id,
            v_existing_return.reason,
            v_existing_return.status,
            v_existing_return.inventory_disposition,
            v_existing_return.restocked_at,
            v_existing_return.created_at,
            v_existing_return.updated_at,
            v_order.id,
            v_order.customer_id,
            v_order.status,
            v_order.total::numeric(12, 2),
            v_order.currency,
            v_order.created_at,
            v_order.expires_at,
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
        return;
    end if;

    -- Lock target order and verify ownership + delivered status.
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

    if v_order.status is distinct from 'delivered' then
        raise exception 'Order cannot be returned from status: %', v_order.status
            using errcode = '23514';
    end if;

    if exists (
        select 1
        from public.returns r
        where r.order_id = v_order.id
          and r.status in ('requested', 'approved', 'completed')
    ) then
        raise exception 'Return already exists for order' using errcode = '23505';
    end if;

    -- Verify authoritative delivery timestamp (never substitute orders.created_at).
    select count(*)::integer, max(a.created_at)
    into v_audit_delivery_count, v_audit_delivered_at
    from public.audit_logs a
    where a.action = 'order.fulfilment_updated'
      and a.resource = 'public.orders'
      and a.metadata->>'order_id' = v_order.id::text
      and a.metadata->>'new_status' = 'delivered';

    if v_audit_delivery_count > 1 then
        raise exception 'Contradictory delivery evidence' using errcode = '23514';
    end if;

    select * into v_facts
    from shoppilot_ticket.order_facts f
    where f.order_id = v_order.id
    order by f.revision desc
    limit 1;
    v_has_facts := found;

    if v_has_facts and v_facts.conflicting then
        raise exception 'Conflicting order financial facts' using errcode = '23514';
    end if;

    if v_has_facts and v_facts.delivered_at is not null then
        if v_audit_delivered_at is not null
           and v_facts.delivered_at is distinct from v_audit_delivered_at
        then
            raise exception 'Contradictory delivery evidence' using errcode = '23514';
        end if;
        v_delivered_at := v_facts.delivered_at;
    else
        v_delivered_at := v_audit_delivered_at;
    end if;

    if v_delivered_at is null
       or v_delivered_at > v_now
       or v_delivered_at < v_order.created_at
       or (v_has_facts and v_facts.purchased_at is not null and v_delivered_at < v_facts.purchased_at)
    then
        raise exception 'Missing or contradictory delivery evidence' using errcode = '23514';
    end if;

    if v_order.currency not in ('INR', 'USD') then
        raise exception 'Unsupported order currency' using errcode = '23514';
    end if;

    -- Evaluate applicable return_policies contract (or approved 30-day default when none configured).
    v_purchase_at := coalesce(
        case when v_has_facts then v_facts.purchased_at else null end,
        v_order.created_at
    );

    if v_has_facts and v_facts.policy_id is not null then
        select * into v_policy
        from shoppilot_ticket.return_policies p
        where p.id = v_facts.policy_id
          and p.origin = v_facts.origin;

        if not found then
            raise exception 'Applicable return policy not found' using errcode = '23514';
        end if;
    else
        select count(*)::integer into v_currency_policy_count
        from shoppilot_ticket.return_policies p
        where p.currency = v_order.currency;

        if v_currency_policy_count > 0 then
            select count(*)::integer into v_matching_policy_count
            from shoppilot_ticket.return_policies p
            where p.currency = v_order.currency
              and p.effective_from <= v_purchase_at
              and v_purchase_at < p.effective_until;

            if v_matching_policy_count <> 1 then
                raise exception 'Missing or contradictory return policy' using errcode = '23514';
            end if;

            select * into strict v_policy
            from shoppilot_ticket.return_policies p
            where p.currency = v_order.currency
              and p.effective_from <= v_purchase_at
              and v_purchase_at < p.effective_until;
        end if;
    end if;

    if v_policy.id is not null then
        if v_policy.currency is distinct from v_order.currency
           or v_policy.eligible_status is distinct from 'delivered'
           or v_policy.scope is distinct from 'whole_order'
           or v_purchase_at < v_policy.effective_from
           or v_purchase_at >= v_policy.effective_until
        then
            raise exception 'Return policy scope mismatch' using errcode = '23514';
        end if;

        if v_policy.exclude_final_sale and v_has_facts and coalesce(v_facts.any_final_sale, false) then
            raise exception 'Order contains final sale items' using errcode = '23514';
        end if;

        v_window_days := v_policy.window_days;
        v_timezone := v_policy.timezone_name;
        v_policy_id := v_policy.id;
        v_policy_origin := v_policy.origin;
        v_auto_limit := case
            when v_policy.auto_approval_limit is null then null
            when v_order.currency = 'INR' then least(v_policy.auto_approval_limit, 500.00)
            when v_order.currency = 'USD' then least(v_policy.auto_approval_limit, 50.00)
        end;
    else
        v_window_days := 30;
        v_timezone := 'UTC';
        v_policy_id := null;
        v_policy_origin := 'synthetic';
        v_auto_limit := case v_order.currency
            when 'INR' then 500.00
            when 'USD' then 50.00
        end;
    end if;

    if ((v_now at time zone v_timezone)::date - (v_delivered_at at time zone v_timezone)::date) > v_window_days then
        raise exception 'Return window has expired' using errcode = '23514';
    end if;

    -- Verify authoritative succeeded payment and financial facts consistency.
    select count(*)::integer into v_succeeded_count
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded';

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
       or v_payment.amount <= 0
    then
        raise exception 'Order and payment financial evidence mismatch' using errcode = '23514';
    end if;

    if v_has_facts then
        if (v_facts.currency is not null and v_facts.currency is distinct from v_order.currency)
           or (v_facts.settled_amount is not null and v_facts.settled_amount is distinct from v_payment.amount)
           or coalesce(v_facts.completed_external_refunds, 0) < 0
           or coalesce(v_facts.external_reservations, 0) < 0
        then
            raise exception 'Conflicting or unsupported order financial facts' using errcode = '23514';
        end if;
    end if;

    -- Prevent duplicate refund obligations across cancellation, return, and ticket workflows.
    if exists (
        select 1
        from shoppilot_ticket.refund_decisions d
        where d.order_id = v_order.id
          and (
              d.disposition = 'pending_review'
              or (
                  d.source_type in ('order_cancellation', 'order_return')
                  and d.disposition = 'internally_approved'
              )
              or (
                  d.disposition = 'internally_approved'
                  and d.settlement in ('not_settled', 'pending_settlement')
              )
          )
    ) then
        raise exception 'Active refund decision already exists for order' using errcode = '23505';
    end if;

    select coalesce(sum(d.reserved_amount), 0) into v_prior_decisions_reserved
    from shoppilot_ticket.refund_decisions d
    where d.order_id = v_order.id
      and (d.disposition = 'internally_approved' or d.settlement in ('pending_settlement', 'settled'));

    v_prior_obligations := coalesce(case when v_has_facts then v_facts.completed_external_refunds else 0 end, 0)
        + coalesce(case when v_has_facts then v_facts.external_reservations else 0 end, 0)
        + v_prior_decisions_reserved;

    v_refundable_balance := (v_payment.amount - v_prior_obligations)::numeric(12, 2);
    if v_refundable_balance <= 0 then
        raise exception 'No refundable balance remains for order' using errcode = '23514';
    end if;

    -- Apply PD-04 threshold on authoritative refundable balance.
    if v_auto_limit is null then
        v_disposition := 'pending_review';
        v_reason := 'auto_approval_disabled';
        v_reserved := 0;
    elsif v_refundable_balance <= v_auto_limit then
        v_disposition := 'internally_approved';
        v_reason := 'within_limit';
        v_reserved := v_refundable_balance;
    else
        v_disposition := 'pending_review';
        v_reason := 'above_limit';
        v_reserved := 0;
    end if;

    insert into public.returns (
        order_id,
        customer_id,
        ticket_id,
        reason,
        status,
        inventory_disposition,
        restocked_at,
        client_request_id,
        request_fingerprint,
        created_at,
        updated_at
    )
    values (
        v_order.id,
        p_actor,
        null,
        v_clean_reason,
        'requested',
        'pending_inspection',
        null,
        p_client_request_id,
        p_request_fingerprint,
        v_now,
        v_now
    )
    returning * into v_return;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'customer',
        'return.requested',
        'public.returns',
        pg_catalog.jsonb_build_object(
            'return_id', v_return.id,
            'order_id', v_order.id,
            'status', v_return.status,
            'inventory_disposition', v_return.inventory_disposition,
            'delivered_at', v_delivered_at,
            'window_days', v_window_days
        )
    );

    insert into shoppilot_ticket.refund_decisions (
        order_id,
        source_type,
        payment_id,
        policy_id,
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
        'order_return',
        v_payment.id,
        v_policy_id,
        v_policy_origin,
        v_order.currency,
        'whole_order',
        v_refundable_balance,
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
        'customer',
        'refund_decision.created',
        'shoppilot_ticket.refund_decisions',
        pg_catalog.jsonb_build_object(
            'order_id', v_order.id,
            'return_id', v_return.id,
            'payment_id', v_payment.id,
            'decision_id', v_decision.id,
            'source_type', 'order_return',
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
                'source_type', 'order_return',
                'order_id', v_order.id,
                'return_id', v_return.id,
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
            'customer',
            'escalation.created',
            'public.escalations',
            pg_catalog.jsonb_build_object(
                'escalation_id', v_escalation_id,
                'order_id', v_order.id,
                'return_id', v_return.id,
                'refund_decision_id', v_decision.id,
                'type', 'refund_decision',
                'currency', v_decision.currency,
                'amount', v_decision.calculated_amount
            )
        );
    end if;

    return query
    select
        false,
        v_return.id,
        v_return.order_id,
        v_return.customer_id,
        v_return.ticket_id,
        v_return.reason,
        v_return.status,
        v_return.inventory_disposition,
        v_return.restocked_at,
        v_return.created_at,
        v_return.updated_at,
        v_order.id,
        v_order.customer_id,
        v_order.status,
        v_order.total::numeric(12, 2),
        v_order.currency,
        v_order.created_at,
        v_order.expires_at,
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

revoke all on function public.initiate_order_return(uuid, uuid, text, uuid, bytea)
    from public, anon, authenticated, service_role;
grant execute on function public.initiate_order_return(uuid, uuid, text, uuid, bytea)
    to shoppilot_api;

commit;
