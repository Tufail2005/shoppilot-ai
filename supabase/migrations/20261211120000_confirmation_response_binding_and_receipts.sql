-- Phase 26 (T-26.4): Confirmation Response-Message Binding & Return Eligibility Preview
--
-- 1. Adds response_message_id to public.pending_confirmations so Journey 10
--    recovery binds to the exact confirmation-response user message rather than
--    timestamp proximity alone.
-- 2. Updates public.consume_pending_confirmation and
--    public.verify_confirmation_outcome to record and return response_message_id.
-- 3. Adds read-only SECURITY DEFINER public.preview_order_return_eligibility()
--    so return preparation reuses the exact deterministic PostgreSQL eligibility
--    rules (delivery evidence, return_policies window, existing returns/refunds,
--    final-sale, and payment/refundable-balance checks) without duplicating them.
--
-- Forward-only. Does not modify previously accepted migrations.

begin;

-- =====================================================================
-- 1. Bind executed confirmations to exact confirmation-response message
-- =====================================================================

alter table public.pending_confirmations
    add column if not exists response_message_id uuid
    references public.messages(id) on delete set null;

create index if not exists pending_confirmations_response_message_idx
    on public.pending_confirmations (customer_id, conversation_id, response_message_id)
    where status = 'executed' and response_message_id is not null;

drop function if exists public.consume_pending_confirmation(uuid, uuid, uuid, text, uuid, bytea, text);

create function public.consume_pending_confirmation(
    p_actor uuid,
    p_confirmation_id uuid,
    p_conversation_id uuid,
    p_operation_type text,
    p_target_resource_id uuid,
    p_parameters_hash bytea,
    p_expected_state_version text,
    p_response_message_id uuid default null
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

    if p_response_message_id is not null and not exists (
        select 1
        from public.messages m
        where m.id = p_response_message_id
          and m.conversation_id = p_conversation_id
          and m.role = 'user'
    ) then
        raise exception 'Confirmation response message must be a user message in the same conversation'
            using errcode = '22023';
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
        consumed_at = v_now,
        response_message_id = p_response_message_id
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
                'client_request_id', v_row.client_request_id,
                'response_message_id', v_row.response_message_id
            )
        )
    );

    return v_row;
end;
$$;

revoke all on function public.consume_pending_confirmation(uuid, uuid, uuid, text, uuid, bytea, text, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.consume_pending_confirmation(uuid, uuid, uuid, text, uuid, bytea, text, uuid)
    to shoppilot_api;

-- =====================================================================
-- 2. Return response_message_id from verify_confirmation_outcome
-- =====================================================================

drop function if exists public.verify_confirmation_outcome(uuid, uuid, uuid, uuid);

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
    response_message_id uuid,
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
        v_row.response_message_id,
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

-- =====================================================================
-- 3. Deterministic return eligibility preview (read-only)
-- =====================================================================

create function public.preview_order_return_eligibility(
    p_actor uuid,
    p_order_id uuid
)
returns table (
    eligible boolean,
    reason_code text,
    order_status text,
    total numeric(12, 2),
    currency text,
    delivered_at timestamptz,
    window_days integer,
    return_deadline_date date,
    auto_approval_limit numeric(12, 2),
    requires_admin_approval boolean
)
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_order public.orders%rowtype;
    v_audit_delivery_count integer := 0;
    v_audit_delivered_at timestamptz;
    v_facts shoppilot_ticket.order_facts%rowtype;
    v_has_facts boolean := false;
    v_delivered_at timestamptz;
    v_purchase_at timestamptz;
    v_policy shoppilot_ticket.return_policies%rowtype;
    v_currency_policy_count integer := 0;
    v_matching_policy_count integer := 0;
    v_window_days integer := 30;
    v_timezone text := 'UTC';
    v_auto_limit numeric(12, 2);
    v_succeeded_count integer := 0;
    v_payment public.payments%rowtype;
    v_settled_amount numeric(12, 2) := 0;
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

    select * into v_order
    from public.orders o
    where o.id = p_order_id;

    if not found then
        raise exception 'Order not found' using errcode = 'P0002';
    end if;

    if v_order.customer_id is distinct from p_actor then
        raise exception 'Order access denied' using errcode = '42501';
    end if;

    if v_order.status is distinct from 'delivered' then
        return query
        select false, 'ineligible_status', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

    if exists (
        select 1
        from public.returns r
        where r.order_id = v_order.id
          and r.status in ('requested', 'approved', 'completed')
    ) then
        return query
        select false, 'active_return_exists', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

    if exists (
        select 1
        from shoppilot_ticket.refund_decisions d
        where d.order_id = v_order.id
          and d.source_type in ('order_cancellation', 'order_return')
    ) then
        return query
        select false, 'refund_decision_exists', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

    select count(*)::integer, max(a.created_at)
    into v_audit_delivery_count, v_audit_delivered_at
    from public.audit_logs a
    where a.action = 'order.fulfilment_updated'
      and a.resource = 'public.orders'
      and a.metadata->>'order_id' = v_order.id::text
      and a.metadata->>'new_status' = 'delivered';

    if v_audit_delivery_count > 1 then
        return query
        select false, 'missing_delivery_evidence', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

    select * into v_facts
    from shoppilot_ticket.order_facts f
    where f.order_id = v_order.id
    order by f.revision desc
    limit 1;
    v_has_facts := found;

    if v_has_facts and v_facts.conflicting then
        return query
        select false, 'ineligible_payment', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

    if v_has_facts and v_facts.delivered_at is not null then
        if v_audit_delivered_at is not null
           and v_facts.delivered_at is distinct from v_audit_delivered_at
        then
            return query
            select false, 'missing_delivery_evidence', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
                   null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
            return;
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
        return query
        select false, 'missing_delivery_evidence', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               null::timestamptz, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

    if v_order.currency not in ('INR', 'USD') then
        return query
        select false, 'unsupported_currency', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               v_delivered_at, null::integer, null::date, null::numeric(12, 2), false;
        return;
    end if;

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
            return query
            select false, 'policy_unavailable', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
                   v_delivered_at, null::integer, null::date, null::numeric(12, 2), false;
            return;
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
                return query
                select false, 'policy_unavailable', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
                       v_delivered_at, null::integer, null::date, null::numeric(12, 2), false;
                return;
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
            return query
            select false, 'policy_unavailable', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
                   v_delivered_at, null::integer, null::date, null::numeric(12, 2), false;
            return;
        end if;

        if v_policy.exclude_final_sale and v_has_facts and coalesce(v_facts.any_final_sale, false) then
            return query
            select false, 'final_sale', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
                   v_delivered_at, v_policy.window_days, null::date, null::numeric(12, 2), false;
            return;
        end if;

        v_window_days := v_policy.window_days;
        v_timezone := v_policy.timezone_name;
        v_auto_limit := case
            when v_policy.auto_approval_limit is null then null
            when v_order.currency = 'INR' then least(v_policy.auto_approval_limit, 500.00)
            when v_order.currency = 'USD' then least(v_policy.auto_approval_limit, 50.00)
        end;
    else
        v_window_days := 30;
        v_timezone := 'UTC';
        v_auto_limit := case v_order.currency
            when 'INR' then 500.00
            when 'USD' then 50.00
        end;
    end if;

    if ((v_now at time zone v_timezone)::date - (v_delivered_at at time zone v_timezone)::date) > v_window_days then
        return query
        select false, 'return_window_expired', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               v_delivered_at, v_window_days, ((v_delivered_at at time zone v_timezone)::date + v_window_days), v_auto_limit, false;
        return;
    end if;

    select count(*)::integer into v_succeeded_count
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded';

    if v_succeeded_count <> 1 then
        return query
        select false, 'ineligible_payment', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               v_delivered_at, v_window_days, ((v_delivered_at at time zone v_timezone)::date + v_window_days), v_auto_limit, false;
        return;
    end if;

    select * into strict v_payment
    from public.payments p
    where p.order_id = v_order.id
      and p.status = 'succeeded';

    if v_payment.customer_id is distinct from v_order.customer_id
       or v_payment.currency is distinct from v_order.currency
       or v_payment.amount is distinct from v_order.total
       or v_payment.amount <= 0
    then
        return query
        select false, 'ineligible_payment', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               v_delivered_at, v_window_days, ((v_delivered_at at time zone v_timezone)::date + v_window_days), v_auto_limit, false;
        return;
    end if;

    select coalesce(sum(d.reserved_amount), 0)::numeric(12, 2)
    into v_settled_amount
    from shoppilot_ticket.refund_decisions d
    where d.order_id = v_order.id
      and d.disposition in ('internally_approved', 'approved');

    if (v_payment.amount - v_settled_amount) < v_order.total then
        return query
        select false, 'ineligible_payment', v_order.status::text, v_order.total::numeric(12, 2), v_order.currency::text,
               v_delivered_at, v_window_days, ((v_delivered_at at time zone v_timezone)::date + v_window_days), v_auto_limit, false;
        return;
    end if;

    return query
    select
        true,
        'eligible',
        v_order.status::text,
        v_order.total::numeric(12, 2),
        v_order.currency::text,
        v_delivered_at,
        v_window_days,
        ((v_delivered_at at time zone v_timezone)::date + v_window_days),
        v_auto_limit,
        (v_auto_limit is null or v_order.total > v_auto_limit);
end;
$$;

revoke all on function public.preview_order_return_eligibility(uuid, uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.preview_order_return_eligibility(uuid, uuid)
    to shoppilot_api;

commit;
