-- Phase 27 (T-27.2, T-27.3, T-27.4): Autonomous TicketWorker business execution,
-- evidence-gated resolution, and post-approval resumption/notification.
begin;

-- 1. Allow ticket-linked order_cancellation / order_return refund_decisions and escalation_decisions.
alter table shoppilot_ticket.escalation_decisions
    drop constraint if exists escalation_decisions_scope_shape,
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
            ((ticket_id is null and job_id is null) or (ticket_id is not null and job_id is not null))
            and message_id is null
            and escalation_type = 'refund_decision'
            and refund_decision_id is not null and order_id is not null and currency in ('USD', 'INR')
            and calculated_amount is not null and calculated_amount > 0
            and settlement = 'not_settled'
            and prior_disposition = 'pending_review' and prior_reason is not null and prior_reserved_amount = 0
            and ((action = 'approve' and disposition = 'internally_approved' and reason = 'human_approved' and reserved_amount = calculated_amount)
                 or (action = 'reject' and disposition = 'rejected' and reason = 'human_rejected' and reserved_amount = 0))
        )
    );

alter table shoppilot_ticket.refund_decisions
    drop constraint if exists refund_decisions_scope_shape,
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
            and (
                (ticket_id is null and job_id is null)
                or (ticket_id is not null and job_id is not null)
            )
            and confirmation_message_id is null
            and payment_id is not null
        )
    );

-- 2. Fenced business action execution for shoppilot_ticket_worker (T-27.2).
--    Verifies lease + fencing token under row lock, enforces ownership &
--    nonfinancial scope, and delegates to shared Phase 25 DB functions.
create or replace function shoppilot_ticket.execute_business_action(
    job uuid,
    token uuid,
    action text,
    client_request_id uuid,
    reason text default null
) returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    t public.tickets%rowtype;
    j shoppilot_ticket.jobs%rowtype;
    o public.orders%rowtype;
    v_cancel public.orders%rowtype;
    v_refund record;
    v_return record;
    v_settle record;
    v_rd shoppilot_ticket.refund_decisions%rowtype;
    v_oc public.order_cancellations%rowtype;
    v_escalation_id uuid;
    v_order_status text;
    v_refund_decision_id uuid;
    v_disposition text;
    v_settlement text;
    v_settlement_ref text;
    v_amount text;
    v_currency text;
    v_replayed boolean := false;
    v_has_payment boolean := false;
    v_reason text;
    v_fingerprint bytea;
begin
    if action is null or action not in ('cancel_order', 'initiate_return', 'settle_refund')
       or client_request_id is null then
        return jsonb_build_object('error', 'invalid');
    end if;

    t := shoppilot_ticket.lock_scope(job, token, true);
    if t.id is null or t.status <> 'in_progress' then
        return null;
    end if;

    select * into strict j from shoppilot_ticket.jobs where id = job;
    if j.claim_token is distinct from token
       or j.status <> 'running'
       or j.lease_expires_at is null
       or j.lease_expires_at <= pg_catalog.clock_timestamp() then
        return null;
    end if;

    if j.work_scope = 'nonfinancial' then
        return jsonb_build_object('error', 'nonfinancial_scope');
    end if;

    if t.order_id is null then
        return jsonb_build_object('error', 'missing_order');
    end if;

    select * into o from public.orders where id = t.order_id for update;
    if not found or o.customer_id is distinct from t.customer_id then
        return jsonb_build_object('error', 'order_not_found');
    end if;

    if action = 'cancel_order' then
        v_reason := coalesce(nullif(pg_catalog.btrim(reason), ''), 'Cancelled via AI support ticket');
        select * into v_oc from public.order_cancellations oc
        where oc.actor_id = t.customer_id and oc.client_request_id = execute_business_action.client_request_id;

        if found then
            v_replayed := true;
            v_order_status := o.status::text;
            v_currency := o.currency;
        else
            if o.status not in ('pending', 'confirmed') then
                return jsonb_build_object(
                    'error', 'ineligible_order_status',
                    'order_status', o.status::text
                );
            end if;
            select * into v_cancel
            from public.cancel_order_with_restoration(t.customer_id, t.order_id, v_reason);
            v_order_status := v_cancel.status::text;
            v_currency := v_cancel.currency;
        end if;

        select exists (
            select 1 from public.payments p
            where p.order_id = t.order_id and p.status = 'succeeded'
        ) into v_has_payment;

        if v_has_payment then
            select * into v_rd
            from shoppilot_ticket.refund_decisions rd
            where rd.order_id = t.order_id and rd.source_type = 'order_cancellation'
            order by rd.decided_at desc, rd.id desc
            limit 1;

            if found then
                v_refund_decision_id := v_rd.id;
                v_disposition := v_rd.disposition;
                v_settlement := v_rd.settlement;
                v_settlement_ref := v_rd.settlement_ref;
                v_amount := v_rd.calculated_amount::text;
                v_currency := v_rd.currency;
                select e.id into v_escalation_id
                from public.escalations e
                where e.refund_decision_id = v_rd.id
                order by e.created_at desc, e.id desc
                limit 1;
            else
                select * into v_refund
                from public.create_cancellation_refund_decision(t.customer_id, t.order_id);
                v_refund_decision_id := v_refund.refund_decision_id;
                v_disposition := v_refund.disposition;
                v_settlement := v_refund.settlement;
                v_escalation_id := v_refund.escalation_id;
                v_amount := v_refund.calculated_amount::text;
                v_currency := v_refund.currency;
            end if;

            if v_refund_decision_id is not null then
                update shoppilot_ticket.refund_decisions
                set ticket_id = coalesce(ticket_id, t.id),
                    job_id = coalesce(job_id, j.id)
                where id = v_refund_decision_id;
            end if;
            if v_escalation_id is not null then
                update public.escalations
                set ticket_id = coalesce(ticket_id, t.id),
                    ticket_job_id = coalesce(ticket_job_id, j.id)
                where id = v_escalation_id;
            end if;

            if v_disposition = 'internally_approved'
               and v_settlement in ('not_settled', 'pending_settlement', 'failed') then
                select * into v_settle
                from public.settle_refund_decision(t.customer_id, v_refund_decision_id);
                v_settlement := v_settle.settlement;
                v_settlement_ref := v_settle.settlement_ref;
                v_order_status := v_settle.order_status::text;
            end if;
        end if;

        if not v_replayed then
            v_fingerprint := pg_catalog.sha256(pg_catalog.convert_to(t.order_id::text || ':' || v_reason, 'UTF8'));
            insert into public.order_cancellations (
                order_id, actor_id, actor_role, reason, stock_restored,
                refund_decision_id, escalation_id, client_request_id, request_fingerprint
            ) values (
                t.order_id, t.customer_id, 'customer', v_reason, true,
                v_refund_decision_id, v_escalation_id, client_request_id, v_fingerprint
            ) on conflict do nothing;
        end if;

        return jsonb_strip_nulls(jsonb_build_object(
            'ok', true,
            'action', 'cancel_order',
            'order_id', t.order_id,
            'order_status', v_order_status,
            'refund_decision_id', v_refund_decision_id,
            'disposition', v_disposition,
            'settlement', v_settlement,
            'settlement_ref', v_settlement_ref,
            'escalation_id', v_escalation_id,
            'amount', v_amount,
            'currency', v_currency,
            'replayed', v_replayed
        ));
    end if;

    if action = 'initiate_return' then
        if o.status <> 'delivered' and not exists (
            select 1 from public.returns r
            where r.order_id = t.order_id
              and r.customer_id = t.customer_id
              and r.status in ('requested', 'approved', 'completed')
        ) then
            return jsonb_build_object(
                'error', 'ineligible_order_status',
                'order_status', o.status::text
            );
        end if;

        v_reason := coalesce(nullif(pg_catalog.btrim(reason), ''), 'Return initiated via AI support ticket');
        v_fingerprint := pg_catalog.sha256(pg_catalog.convert_to(t.order_id::text || ':' || v_reason, 'UTF8'));
        select * into v_return
        from public.initiate_order_return(
            t.customer_id,
            t.order_id,
            v_reason,
            client_request_id,
            v_fingerprint
        );
        v_replayed := coalesce(v_return.replayed, false);
        v_order_status := o.status::text;
        v_refund_decision_id := v_return.refund_decision_id;
        v_disposition := v_return.refund_disposition;
        v_settlement := v_return.refund_settlement;
        v_settlement_ref := null;
        v_escalation_id := v_return.escalation_id;
        v_amount := v_return.refund_calculated_amount::text;
        v_currency := v_return.refund_currency;

        if v_refund_decision_id is not null then
            update shoppilot_ticket.refund_decisions
            set ticket_id = coalesce(ticket_id, t.id),
                job_id = coalesce(job_id, j.id)
            where id = v_refund_decision_id;
        end if;
        if v_escalation_id is not null then
            update public.escalations
            set ticket_id = coalesce(ticket_id, t.id),
                ticket_job_id = coalesce(ticket_job_id, j.id)
            where id = v_escalation_id;
        end if;

        if v_disposition = 'internally_approved'
           and v_settlement in ('not_settled', 'pending_settlement', 'failed') then
            select * into v_settle
            from public.settle_refund_decision(t.customer_id, v_refund_decision_id);
            v_settlement := v_settle.settlement;
            v_settlement_ref := v_settle.settlement_ref;
            v_order_status := v_settle.order_status::text;
        end if;

        return jsonb_strip_nulls(jsonb_build_object(
            'ok', true,
            'action', 'initiate_return',
            'order_id', t.order_id,
            'order_status', v_order_status,
            'return_id', v_return.return_id,
            'return_status', v_return.return_status,
            'refund_decision_id', v_refund_decision_id,
            'disposition', v_disposition,
            'settlement', v_settlement,
            'settlement_ref', v_settlement_ref,
            'escalation_id', v_escalation_id,
            'amount', v_amount,
            'currency', v_currency,
            'replayed', v_replayed
        ));
    end if;

    -- action = 'settle_refund'
    select * into v_rd
    from shoppilot_ticket.refund_decisions rd
    where rd.order_id = t.order_id
      and rd.source_type in ('order_cancellation', 'order_return')
      and rd.disposition in ('internally_approved', 'approved')
      and (rd.ticket_id is null or rd.ticket_id = t.id)
    order by rd.decided_at desc, rd.id desc
    limit 1
    for update;

    if not found then
        return jsonb_build_object('error', 'refund_decision_not_found');
    end if;

    select * into v_settle
    from public.settle_refund_decision(t.customer_id, v_rd.id);

    return jsonb_strip_nulls(jsonb_build_object(
        'ok', true,
        'action', 'settle_refund',
        'order_id', t.order_id,
        'order_status', v_settle.order_status::text,
        'refund_decision_id', v_settle.refund_decision_id,
        'disposition', v_settle.disposition,
        'settlement', v_settle.settlement,
        'settlement_ref', v_settle.settlement_ref,
        'escalation_id', v_settle.escalation_id,
        'amount', v_settle.reserved_amount::text,
        'currency', v_settle.currency,
        'replayed', v_settle.replayed
    ));
end;
$$;

revoke all on function shoppilot_ticket.execute_business_action(uuid, uuid, text, uuid, text)
    from public, anon, authenticated, service_role, shoppilot_api;
grant execute on function shoppilot_ticket.execute_business_action(uuid, uuid, text, uuid, text)
    to shoppilot_ticket_worker;

-- 3. Update receipt_refund_id to include settled ticket-linked commerce refunds.
create or replace function shoppilot_ticket.receipt_refund_id(job uuid) returns text
language sql security definer set search_path = '' as $$
    select d.id::text from shoppilot_ticket.refund_decisions d
      left join public.escalations e on e.ticket_job_id = d.job_id and e.ticket_id = d.ticket_id
      where d.job_id = $1
        and (
            d.disposition = 'rejected'
            or e.refund_decision_id = d.id
            or (d.source_type in ('order_cancellation', 'order_return') and d.settlement = 'settled')
        )
      limit 1;
$$;

-- 4. Evidence-gated shoppilot_ticket.complete_fenced & complete (T-27.3).
create or replace function shoppilot_ticket.complete_fenced(job uuid, token uuid, candidate jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
    t public.tickets%rowtype;
    j shoppilot_ticket.jobs%rowtype;
    a record;
    item record;
    o public.orders%rowtype;
    rd shoppilot_ticket.refund_decisions%rowtype;
    ret public.returns%rowtype;
    existing_esc public.escalations%rowtype;
    has_payment boolean := false;
    has_rd boolean := false;
    has_ret boolean := false;
    has_esc boolean := false;
    order_status text;
    route text;
    evidence jsonb;
    normalized_question text;
    title text;
    term text;
    outcome jsonb;
    reply_id uuid;
    escalation_id uuid;
    disposition public.ticket_status;
    digest bytea;
    result jsonb;
    audit_metadata jsonb;
    clarified text;
    financial_denied boolean;
begin
    if candidate is null or jsonb_typeof(candidate) <> 'object' or octet_length(candidate::text) > 4096
       or candidate - 'route' - 'evidence' <> '{}'::jsonb then
        return jsonb_build_object('error', 'invalid');
    end if;
    route := candidate->>'route';
    evidence := candidate->'evidence';
    if route is null or route not in (
        'knowledge', 'product', 'order', 'return_inquiry', 'refund_inquiry',
        'refund_request', 'damaged', 'missing', 'ambiguous', 'mixed', 'unsupported',
        'cancellation', 'return_refund', 'damaged_item', 'order_inquiry', 'policy_question'
    ) then
        return jsonb_build_object('error', 'invalid');
    end if;

    t := shoppilot_ticket.lock_scope(
        job, token,
        route in ('order', 'order_inquiry', 'return_inquiry', 'refund_inquiry', 'refund_request', 'cancellation', 'return_refund')
    );
    if t.id is null or t.status <> 'in_progress' then
        return null;
    end if;
    select * into strict j from shoppilot_ticket.jobs where id = job;
    financial_denied := j.work_scope = 'nonfinancial'
        and route in ('return_inquiry', 'refund_inquiry', 'refund_request', 'cancellation', 'return_refund');

    if j.source = 'return_to_ai' then
        select m.content into clarified from public.ticket_messages m
        where m.id = j.return_input_id and m.ticket_id = t.id and m.sender_type = 'customer'
          and m.sender_id = t.customer_id and not m.is_internal for share;
        if not found then return jsonb_build_object('error', 'evidence_changed'); end if;
    end if;

    normalized_question := shoppilot_ticket.ticket_question(coalesce(t.description, t.subject));
    title := shoppilot_ticket.ticket_question(t.subject);
    if j.source = 'return_to_ai' and route in ('order', 'product', 'knowledge') then
        normalized_question := shoppilot_ticket.ticket_question(clarified);
        title := normalized_question;
    end if;
    if j.source = 'reply' and route in ('order', 'product', 'knowledge') then
        select r.content into clarified from public.ticket_messages r
        join public.ticket_messages m on m.id = r.in_reply_to_message_id and m.ticket_id = r.ticket_id
        where m.ai_job_id = j.predecessor_id and m.clarification_kind = 'details'
          and r.sender_id = t.customer_id and r.sender_type = 'customer' and not r.is_internal
          and not m.is_internal for share of r, m;
        if found then
            normalized_question := shoppilot_ticket.ticket_question(clarified);
            title := normalized_question;
        end if;
    end if;

    -- Phase 27 autonomous routes (evidence-gated against committed DB records)
    if route = 'cancellation' and not financial_denied then
        if t.order_id is null then
            outcome := jsonb_build_object('state', 'waiting_customer', 'kind', 'order', 'text',
                'Please select the order you would like to cancel.');
        else
            select * into o from public.orders where id = t.order_id;
            select exists (
                select 1 from public.payments p where p.order_id = t.order_id and p.status = 'succeeded'
            ) into has_payment;
            select * into rd from shoppilot_ticket.refund_decisions d
            where d.order_id = t.order_id and d.source_type = 'order_cancellation'
            order by d.decided_at desc, d.id desc limit 1;
            has_rd := found;
            if has_rd then
                select * into existing_esc from public.escalations e
                where e.refund_decision_id = rd.id order by e.created_at desc, e.id desc limit 1;
                has_esc := found;
            end if;

            if o.status = 'cancelled' and not has_payment then
                outcome := jsonb_build_object(
                    'state', 'resolved',
                    'text', 'Your order has been cancelled and reserved stock has been restored. No payment was charged.'
                );
            elsif o.status in ('cancelled', 'refunded') and has_rd and rd.settlement = 'settled' then
                outcome := jsonb_build_object(
                    'state', 'resolved',
                    'decision_id', rd.id,
                    'settlement_ref', rd.settlement_ref,
                    'text', 'Your order has been cancelled and your refund of ' || rd.currency || ' ' ||
                        rd.reserved_amount::numeric(12, 2)::text || ' has been settled (ref: ' ||
                        coalesce(rd.settlement_ref, 'confirmed') || ').'
                );
            elsif o.status = 'cancelled' and has_rd and rd.disposition = 'pending_review' and has_esc then
                outcome := jsonb_build_object(
                    'state', 'escalated',
                    'review', 'refund_decision',
                    'reason', coalesce(rd.reason, 'above_limit'),
                    'decision_id', rd.id,
                    'existing_escalation_id', existing_esc.id,
                    'text', 'Your order has been cancelled and your refund of ' || rd.currency || ' ' ||
                        rd.calculated_amount::numeric(12, 2)::text || ' has been submitted for administrator approval.'
                );
            else
                outcome := jsonb_build_object(
                    'state', 'escalated',
                    'review', 'verify_facts',
                    'reason', 'ineligible',
                    'text', 'This order cannot be cancelled automatically in its current status (' ||
                        o.status::text || '). A team member will review your request.'
                );
            end if;
        end if;
    elsif route = 'return_refund' and not financial_denied then
        if t.order_id is null then
            outcome := jsonb_build_object('state', 'waiting_customer', 'kind', 'order', 'text',
                'Please select the order for your return or refund request.');
        else
            select * into o from public.orders where id = t.order_id;
            select * into ret from public.returns r
            where r.order_id = t.order_id and r.status in ('requested', 'approved', 'completed')
            order by r.created_at desc, r.id desc limit 1;
            has_ret := found;
            select * into rd from shoppilot_ticket.refund_decisions d
            where d.order_id = t.order_id and d.source_type = 'order_return'
            order by d.decided_at desc, d.id desc limit 1;
            has_rd := found;
            if has_rd then
                select * into existing_esc from public.escalations e
                where e.refund_decision_id = rd.id order by e.created_at desc, e.id desc limit 1;
                has_esc := found;
            end if;

            if has_ret and has_rd and rd.settlement = 'settled' and o.status = 'refunded' then
                outcome := jsonb_build_object(
                    'state', 'resolved',
                    'decision_id', rd.id,
                    'settlement_ref', rd.settlement_ref,
                    'text', 'Your return has been recorded and your refund of ' || rd.currency || ' ' ||
                        rd.reserved_amount::numeric(12, 2)::text || ' has been settled (ref: ' ||
                        coalesce(rd.settlement_ref, 'confirmed') || ').'
                );
            elsif has_ret and has_rd and rd.disposition = 'pending_review' and has_esc then
                outcome := jsonb_build_object(
                    'state', 'escalated',
                    'review', 'refund_decision',
                    'reason', coalesce(rd.reason, 'above_limit'),
                    'decision_id', rd.id,
                    'existing_escalation_id', existing_esc.id,
                    'text', 'Your return request has been recorded and your refund of ' || rd.currency || ' ' ||
                        rd.calculated_amount::numeric(12, 2)::text || ' has been submitted for administrator approval.'
                );
            else
                outcome := jsonb_build_object(
                    'state', 'escalated',
                    'review', 'verify_facts',
                    'reason', 'ineligible',
                    'text', 'This return or refund request could not be completed automatically in its current state (' ||
                        o.status::text || '). A team member will review your request.'
                );
            end if;
        end if;
    elsif route = 'order_inquiry' then
        if t.order_id is null then
            outcome := jsonb_build_object('state', 'waiting_customer', 'kind', 'order', 'text',
                'Please select the order you want me to check.');
        else
            select status::text into order_status from public.orders where id = t.order_id;
            if evidence is distinct from jsonb_build_object('id', t.order_id, 'status', order_status) then
                return jsonb_build_object('error', 'evidence_changed');
            end if;
            outcome := jsonb_build_object('state', 'resolved', 'text', 'Your linked order status is: ' || order_status || '.');
        end if;
    elsif route = 'policy_question' then
        select k.answer, k.id, d.id as document_id, c.id as chunk_id, left(d.title, 200) as document_title
            into a from shoppilot_ticket.knowledge_answers k
            join public.documents d on d.id = k.document_id and d.version = k.document_version
            join public.document_chunks c on c.id = k.chunk_id and c.document_id = d.id
            where k.question = normalized_question and d.status = 'ready' and d.visibility = 'public'
              and k.id::text = evidence->>'id'
              and sha256(convert_to(c.content, 'UTF8')) = k.chunk_digest and strpos(c.content, k.quote) > 0
              and (select count(*) from shoppilot_ticket.knowledge_answers k2 where k2.question = normalized_question) = 1
            for share of k, d, c;
        if found then
            outcome := jsonb_build_object('state', 'resolved', 'text', a.answer, 'citations',
                jsonb_build_array(jsonb_build_object('document_id', a.document_id, 'chunk_id', a.chunk_id,
                    'document_title', a.document_title)));
        end if;
    elsif route = 'damaged_item' then
        outcome := jsonb_build_object('state', 'escalated', 'review', 'support_remedy',
            'reason', 'unsupported_or_incomplete',
            'text', 'This issue needs further review. It has not been resolved.');
    elsif t.description is null or title in (normalized_question, 'question', 'support question') or (case route
        when 'order' then title = 'order status'
        when 'product' then title = 'product question'
        when 'knowledge' then title = 'policy question'
        when 'return_inquiry' then title in ('return inquiry', 'return eligibility')
        when 'refund_inquiry' then title = 'refund inquiry'
        when 'refund_request' then title in ('refund request', 'full refund')
        else false end) then
        if route = 'order' and normalized_question ~ '^(order status|what is (the )?status of (my|the|this) (linked )?order|where is my order|has my order been (shipped|delivered))$' then
            if t.order_id is null then
                outcome := jsonb_build_object('state', 'waiting_customer', 'kind', 'order', 'text',
                    'Please select the order you want me to check.');
            else
                select status::text into order_status from public.orders where id = t.order_id;
                if evidence is distinct from jsonb_build_object('id', t.order_id, 'status', order_status) then
                    return jsonb_build_object('error', 'evidence_changed');
                end if;
                outcome := jsonb_build_object('state', 'resolved', 'text', 'Your linked order status is: ' || order_status || '.');
            end if;
        elsif route = 'product' and normalized_question ~ '^is (.+) in stock$' then
            term := substring(normalized_question from '^is (.+) in stock$');
            lock table public.products in share mode;
            select p.id, p.name, p.stock into item from public.products p
                where lower(p.sku) = term or lower(p.name) = term order by p.id limit 1 for share;
            if found and (select count(*) from public.products p where lower(p.sku) = term or lower(p.name) = term) = 1 then
                if evidence->>'id' is distinct from item.id::text
                   or evidence->'stock' is distinct from to_jsonb(item.stock) then
                    return jsonb_build_object('error', 'evidence_changed');
                end if;
                outcome := jsonb_build_object('state', 'resolved', 'text',
                    left(item.name, 200) || case when item.stock > 0 then ' is currently in stock.' else ' is currently out of stock.' end);
            end if;
        elsif route = 'knowledge' then
            select k.answer, k.id, d.id as document_id, c.id as chunk_id, left(d.title, 200) as document_title
                into a from shoppilot_ticket.knowledge_answers k
                join public.documents d on d.id = k.document_id and d.version = k.document_version
                join public.document_chunks c on c.id = k.chunk_id and c.document_id = d.id
                where k.question = normalized_question and d.status = 'ready' and d.visibility = 'public'
                  and k.id::text = evidence->>'id'
                  and sha256(convert_to(c.content, 'UTF8')) = k.chunk_digest and strpos(c.content, k.quote) > 0
                  and (select count(*) from shoppilot_ticket.knowledge_answers k2 where k2.question = normalized_question) = 1
                for share of k, d, c;
            if found then
                outcome := jsonb_build_object('state', 'resolved', 'text', a.answer, 'citations',
                    jsonb_build_array(jsonb_build_object('document_id', a.document_id, 'chunk_id', a.chunk_id,
                        'document_title', a.document_title)));
            end if;
        elsif not financial_denied and route in ('return_inquiry', 'refund_inquiry', 'refund_request') then
            outcome := shoppilot_ticket.financial_outcome(t, j, route, evidence);
        end if;
    end if;

    if outcome ? 'error' then return outcome; end if;
    if outcome is null then
        outcome := case when route in ('ambiguous', 'mixed') and j.clarification_round < 2 then
            jsonb_build_object('state', 'waiting_customer', 'kind', 'details', 'text',
                'Please clarify the single question or action you need help with.')
        else jsonb_build_object('state', 'escalated', 'review',
            case when route in ('damaged', 'damaged_item', 'missing', 'unsupported') then 'support_remedy' else 'verify_facts' end,
            'reason', 'unsupported_or_incomplete', 'text', 'This issue needs further review. It has not been resolved.') end;
    end if;
    if financial_denied then
        outcome := jsonb_build_object('state', 'escalated', 'review', 'verify_facts',
            'reason', 'nonfinancial_scope', 'text', 'This request needs human review. No refund was issued.');
    end if;
    if outcome->>'state' = 'waiting_customer' and j.clarification_round >= 2 then
        outcome := jsonb_build_object('state', 'escalated', 'review', 'verify_facts', 'reason', 'clarification_limit',
            'text', 'This issue needs further review. It has not been resolved.');
    end if;

    if not exists(select 1 from shoppilot_ticket.jobs where id = job and claim_token = token and status = 'running'
                  and lease_expires_at > clock_timestamp()) then
        raise exception 'Ticket claim expired' using errcode = '40001';
    end if;

    disposition := (outcome->>'state')::public.ticket_status;
    insert into public.ticket_messages(ticket_id, sender_type, content, ai_job_id, clarification_kind, citations)
        values(t.id, 'ai', outcome->>'text', job, outcome->>'kind', outcome->'citations') returning id into reply_id;

    if disposition = 'escalated' then
        if outcome ? 'existing_escalation_id' and (outcome->>'existing_escalation_id') is not null then
            escalation_id := (outcome->>'existing_escalation_id')::uuid;
            update public.escalations
            set ticket_id = t.id,
                ticket_job_id = job
            where id = escalation_id;
        else
            insert into public.escalations(ticket_id, ticket_job_id, type, proposed_action)
                values(t.id, job, outcome->>'review',
                    jsonb_strip_nulls(jsonb_build_object('reason', outcome->>'reason', 'order_id', t.order_id,
                        'required_decision', outcome->>'review'))) returning id into escalation_id;
            insert into public.audit_logs(actor_type, action, resource, metadata)
                values('ai', 'ticket.escalated', 'public.escalations', jsonb_build_object('ticket_id', t.id, 'job_id', job,
                    'escalation_id', escalation_id, 'reason', outcome->>'reason'));
        end if;
    end if;

    result := jsonb_build_object('job_id', job, 'attempt', j.attempt_count, 'status', disposition,
        'message_id', reply_id, 'escalation_id', escalation_id, 'refund_decision_id', outcome->>'decision_id');
    digest := sha256(convert_to((result || jsonb_build_object('text', outcome->>'text', 'citations', outcome->'citations'))::text, 'UTF8'));
    update shoppilot_ticket.jobs set status = 'succeeded', outcome = disposition::text, outcome_digest = digest,
        completed_at = clock_timestamp(), updated_at = clock_timestamp(), failure_code = null, claim_token = null,
        claimed_by = null, lease_expires_at = null, attempt_started_at = null where id = job;
    update public.tickets set status = disposition where id = t.id;
    audit_metadata := jsonb_strip_nulls(jsonb_build_object(
        'ticket_id', t.id,
        'job_id', job,
        'message_id', reply_id,
        'previous_status', 'in_progress',
        'new_status', disposition,
        'route', route,
        'order_id', t.order_id,
        'refund_decision_id', outcome->>'decision_id',
        'settlement_ref', outcome->>'settlement_ref'
    ));
    insert into public.audit_logs(actor_type, action, resource, metadata)
        values('ai', 'ticket.ai_outcome', 'public.tickets', audit_metadata);
    return result || jsonb_build_object('digest', encode(digest, 'hex'));
end;
$$;

-- 5. Update check_escalation_receipt & decide_escalation to support ticket-linked
--    order_cancellation / order_return escalations (T-27.4) while preserving
--    100% of legacy Phase 13 synthetic ticket behavior.
create or replace function shoppilot_ticket.check_escalation_receipt() returns trigger
language plpgsql set search_path = '' as $$
declare
    v_is_ticket_commerce boolean := false;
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

    if new.refund_decision_id is not null then
        select exists (
            select 1 from shoppilot_ticket.refund_decisions d
            where d.id = new.refund_decision_id
              and d.source_type in ('order_cancellation', 'order_return')
        ) into v_is_ticket_commerce;
    end if;

    if v_is_ticket_commerce then
        if new.message_id is not null then
            raise exception 'Ticket-commerce escalation receipt must not reference admin message'
                using errcode = '23514';
        end if;
        if not exists (
            select 1
            from public.escalations e
            where e.id = new.escalation_id
              and e.ticket_id = new.ticket_id
              and e.ticket_job_id = new.job_id
              and e.refund_decision_id = new.refund_decision_id
              and e.status::text = new.outcome
              and e.resolved_by = new.actor_id
              and e.resolved_at = new.decided_at
        ) or not exists (
            select 1
            from shoppilot_ticket.refund_decisions d
            where d.id = new.refund_decision_id
              and d.ticket_id = new.ticket_id
              and d.job_id = new.job_id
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
        select 1 from public.escalations e join public.ticket_messages m on m.id = new.message_id
        where e.id = new.escalation_id and e.ticket_id = new.ticket_id and m.ticket_id = new.ticket_id
          and e.refund_decision_id is not distinct from new.refund_decision_id
          and e.status::text = new.outcome and e.resolved_by = new.actor_id and e.resolved_at = new.decided_at
          and m.sender_type = 'admin' and m.sender_id = new.actor_id and not m.is_internal
    ) or (new.refund_decision_id is not null and not exists (
        select 1 from shoppilot_ticket.refund_decisions d
        join shoppilot_ticket.return_policies p on p.id = d.policy_id and p.origin = d.origin
        where d.id = new.refund_decision_id and d.ticket_id = new.ticket_id and d.job_id = new.job_id
          and (d.order_id, d.currency, d.calculated_amount, d.settlement, d.facts_revision, d.policy_id, p.version,
               d.disposition, d.reason, d.reserved_amount)
              is not distinct from
              (new.order_id, new.currency, new.calculated_amount, new.settlement, new.facts_revision, new.policy_id,
               new.policy_version, new.disposition, new.reason, new.reserved_amount)
    )) or new.outcome_digest is distinct from shoppilot_ticket.review_outcome_digest(new) then
        raise exception 'Escalation receipt does not match committed outcome' using errcode = '23514';
    end if;
    return new;
end;
$$;

create or replace function shoppilot_ticket.decide_escalation(
    actor uuid, target uuid, requested_action text, fingerprint text, request_key uuid, internal_reason text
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
    is_ticket_commerce boolean := false;
begin
    normalized_reason := shoppilot_ticket.normalize_review_reason(internal_reason);
    if actor is null or target is null or fingerprint is null or char_length(fingerprint) <> 64
       or fingerprint !~ '^[0-9a-f]{64}$'
       or request_key is null or requested_action is null or requested_action not in ('approve', 'reject', 'acknowledge')
       or (internal_reason is not null and char_length(normalized_reason) not between 3 and 500)
       or (requested_action = 'reject' and normalized_reason is null) then
        return jsonb_build_object('error', 'invalid');
    end if;
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'Escalation decisions require READ COMMITTED' using errcode = '40001';
    end if;
    perform pg_advisory_xact_lock(hashtextextended('phase13.decision:' || actor::text || ':' || request_key::text, 0));
    select e0.ticket_id, e0.ticket_job_id, e0.refund_decision_id,
           coalesce(t0.customer_id, o0.customer_id),
           coalesce(t0.order_id, d0.order_id)
    into parent_ticket, parent_job, linked_refund, owner_id, linked_order
    from public.escalations e0
    left join public.tickets t0 on t0.id = e0.ticket_id
    left join shoppilot_ticket.refund_decisions d0 on d0.id = e0.refund_decision_id
    left join public.orders o0 on o0.id = d0.order_id
    where e0.id = target;

    locked_identities := shoppilot_ticket.lock_review_identities(actor, owner_id);
    if not actor = any(locked_identities) or not shoppilot_ticket.review_identity_allowed(actor, 'admin') then
        return jsonb_build_object('error', 'forbidden');
    end if;
    select * into r from shoppilot_ticket.escalation_decisions
    where actor_id = actor and client_request_id = request_key;
    if found then
        if r.request_digest is distinct from
           shoppilot_ticket.review_request_digest(actor, target, requested_action, fingerprint, normalized_reason) then
            return jsonb_build_object('error', 'idempotency_conflict');
        end if;
        return shoppilot_ticket.review_receipt(r, true);
    end if;
    if parent_ticket is null and linked_refund is null then
        return jsonb_build_object('error', 'not_found');
    end if;

    -- Direct-commerce escalation path (ticket_id IS NULL, refund_decision_id IS NOT NULL)
    if parent_ticket is null then
        perform shoppilot_ticket.lock_synthetic_activation();
        if linked_order is not null then
            select * into o from public.orders where id = linked_order for update;
        end if;
        select * into e from public.escalations where id = target for update;
        if e.id is null then return jsonb_build_object('error', 'not_found'); end if;
        if e.status <> 'pending' then return jsonb_build_object('error', 'terminal'); end if;
        if e.ticket_id is not null or e.ticket_job_id is not null or e.refund_decision_id is distinct from linked_refund
           or e.type <> 'refund_decision'
           or not owner_id = any(locked_identities) or not shoppilot_ticket.review_identity_allowed(owner_id, 'customer')
           or o.id is null or o.customer_id is distinct from owner_id
        then return jsonb_build_object('error', 'incompatible_state'); end if;

        select * into d from shoppilot_ticket.refund_decisions where id = linked_refund for update;
        if d.id is null or d.ticket_id is not null or d.job_id is not null
           or d.source_type not in ('order_cancellation', 'order_return')
           or d.order_id is distinct from o.id
           or d.currency not in ('USD', 'INR') or d.currency is distinct from o.currency
           or d.requested_scope is distinct from 'whole_order'
           or d.disposition <> 'pending_review' or d.reserved_amount <> 0 or d.settlement <> 'not_settled'
           or d.calculated_amount is null or d.calculated_amount <= 0
        then return jsonb_build_object('error', 'incompatible_state'); end if;

        if requested_action not in ('approve', 'reject') then
            return jsonb_build_object('error', 'incompatible_action');
        end if;
        if d.source_type = 'order_cancellation' and requested_action = 'reject' then
            return jsonb_build_object('error', 'incompatible_action');
        end if;

        if jsonb_typeof(e.proposed_action) is distinct from 'object' or octet_length(e.proposed_action::text) > 8192
           or e.proposed_action->>'required_decision' is distinct from 'refund_decision'
           or e.proposed_action->>'order_id' is null
           or not pg_input_is_valid(e.proposed_action->>'order_id', 'uuid')
           or (e.proposed_action->>'order_id')::uuid is distinct from o.id
        then return jsonb_build_object('error', 'incompatible_state'); end if;

        if d.source_type = 'order_cancellation' and o.status is distinct from 'cancelled' then
            return jsonb_build_object('error', 'incompatible_state');
        end if;

        if d.source_type = 'order_return' then
            if o.status is distinct from 'delivered' then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
            select * into ret from public.returns
            where order_id = o.id and status in ('requested', 'approved')
            order by created_at desc, id desc limit 1
            for update;
            if not found or ret.status is distinct from 'requested' then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
        end if;

        snapshot := shoppilot_ticket.escalation_review_facts(e.id);
        if snapshot->>'fingerprint' is distinct from fingerprint then
            return jsonb_build_object('error', 'stale_fingerprint');
        end if;

        if requested_action = 'approve' then
            select count(*)::integer into succeeded_count
            from public.payments p where p.order_id = o.id and p.status = 'succeeded';
            if succeeded_count <> 1 or d.payment_id is null then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
            select * into p_row from public.payments p
            where p.id = d.payment_id and p.order_id = o.id and p.status = 'succeeded' for share;
            if not found or p_row.customer_id is distinct from o.customer_id
               or p_row.currency is distinct from o.currency
               or p_row.amount is distinct from o.total or p_row.amount <= 0 then
                return jsonb_build_object('error', 'incompatible_state');
            end if;

            select * into f_row from shoppilot_ticket.order_facts f
            where f.order_id = o.id order by f.revision desc limit 1;
            has_facts := found;
            if has_facts then
                if f_row.conflicting
                   or (f_row.currency is not null and f_row.currency is distinct from o.currency)
                   or (f_row.settled_amount is not null and f_row.settled_amount is distinct from p_row.amount)
                   or coalesce(f_row.completed_external_refunds, 0) < 0
                   or coalesce(f_row.external_reservations, 0) < 0 then
                    return jsonb_build_object('error', 'incompatible_state');
                end if;
            end if;

            select coalesce(sum(rd.reserved_amount), 0) into prior_obligations
            from shoppilot_ticket.refund_decisions rd
            where rd.order_id = o.id and rd.id <> d.id
              and (rd.disposition in ('internally_approved', 'approved') or rd.settlement in ('pending_settlement', 'settled'));

            prior_obligations := prior_obligations
                + coalesce(case when has_facts then f_row.completed_external_refunds else 0 end, 0)
                + coalesce(case when has_facts then f_row.external_reservations else 0 end, 0);

            if prior_obligations + d.calculated_amount > p_row.amount then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
        end if;

        r.id := gen_random_uuid();
        r.escalation_id := e.id; r.ticket_id := null; r.job_id := null; r.escalation_type := e.type;
        r.actor_id := actor; r.actor_role := 'admin'; r.action := requested_action;
        r.client_request_id := request_key; r.decision_reason := normalized_reason;
        r.expected_fingerprint := fingerprint; r.applied_fingerprint := snapshot->>'fingerprint';
        r.request_digest := shoppilot_ticket.review_request_digest(actor, target, requested_action, fingerprint, normalized_reason);
        r.decided_at := clock_timestamp();
        r.prior_disposition := d.disposition; r.prior_reason := d.reason; r.prior_reserved_amount := d.reserved_amount;

        if requested_action = 'approve' then
            update shoppilot_ticket.refund_decisions set disposition = 'internally_approved',
                reason = 'human_approved', reserved_amount = calculated_amount
            where id = d.id and disposition = 'pending_review' returning * into strict d;
            if d.source_type = 'order_return' then
                update public.returns set status = 'approved', updated_at = r.decided_at
                where id = ret.id and status = 'requested';
            end if;
            r.outcome := 'approved'; audit_action := 'escalation.approved';
        else
            update shoppilot_ticket.refund_decisions set disposition = 'rejected', reason = 'human_rejected'
            where id = d.id and disposition = 'pending_review' returning * into strict d;
            if d.source_type = 'order_return' then
                update public.returns set status = 'rejected', updated_at = r.decided_at
                where id = ret.id and status = 'requested';
            end if;
            r.outcome := 'rejected'; audit_action := 'escalation.rejected';
        end if;

        r.refund_decision_id := d.id; r.order_id := d.order_id; r.currency := d.currency;
        r.calculated_amount := d.calculated_amount; r.settlement := d.settlement;
        r.facts_revision := d.facts_revision; r.policy_id := d.policy_id;
        r.policy_version := (snapshot->>'policy_version')::integer;
        r.disposition := d.disposition; r.reason := d.reason; r.reserved_amount := d.reserved_amount;
        r.message_id := null;

        update public.escalations set status = r.outcome::public.escalation_status, resolved_at = r.decided_at, resolved_by = actor
        where id = e.id and status = 'pending';
        if not found then raise exception 'Escalation decision state changed'; end if;

        r.outcome_digest := shoppilot_ticket.review_outcome_digest(r);
        insert into shoppilot_ticket.escalation_decisions select (r).*;

        insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
        values(actor, 'admin', audit_action, 'public.escalations', jsonb_strip_nulls(jsonb_build_object(
            'escalation_id', e.id, 'order_id', o.id, 'source_type', d.source_type, 'return_id', ret.id,
            'receipt_id', r.id, 'refund_decision_id', d.id, 'from_status', 'pending', 'to_status', r.outcome,
            'action', r.action, 'has_reason', normalized_reason is not null, 'fingerprint', fingerprint,
            'client_request_id', request_key)));

        if requested_action = 'approve' then
            insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
            values(actor, 'admin', 'refund.reserved', 'shoppilot_ticket.refund_decisions', jsonb_build_object(
                'decision_id', d.id, 'receipt_id', r.id, 'order_id', o.id, 'source_type', d.source_type,
                'amount', d.reserved_amount, 'currency', d.currency, 'settlement', d.settlement,
                'disposition', d.disposition));
        end if;

        return shoppilot_ticket.review_receipt(r, false);
    end if;

    -- Ticket-scoped escalation path (both legacy synthetic and Phase 27 ticket commerce)
    perform shoppilot_ticket.lock_synthetic_activation();
    if linked_order is not null then
        select * into o from public.orders where id = linked_order for update;
    end if;
    select * into t from public.tickets where id = parent_ticket for update;
    select * into j from shoppilot_ticket.jobs where id = parent_job for update;
    select * into e from public.escalations where id = target for update;
    if e.id is null then return jsonb_build_object('error', 'not_found'); end if;
    if e.status <> 'pending' then return jsonb_build_object('error', 'terminal'); end if;
    if (e.ticket_id, e.ticket_job_id, e.refund_decision_id) is distinct from (parent_ticket, parent_job, linked_refund)
       or t.id is null or (t.customer_id, t.order_id) is distinct from (owner_id, linked_order)
       or j.ticket_id is distinct from parent_ticket
       or not owner_id = any(locked_identities) or not shoppilot_ticket.review_identity_allowed(owner_id, 'customer')
       or (linked_order is not null and o.customer_id is distinct from owner_id)
       or t.assigned_to_type <> 'ai' or t.assigned_admin_id is not null or t.status <> 'escalated'
       or j.status <> 'succeeded' or j.outcome is distinct from 'escalated'
       or exists (select 1 from shoppilot_ticket.jobs q where q.ticket_id = t.id and q.generation > j.generation)
    then return jsonb_build_object('error', 'incompatible_state'); end if;

    if not (
        (e.type = 'refund_decision' and requested_action in ('approve', 'reject'))
        or (e.type = 'fulfillment_review' and requested_action = 'acknowledge')
        or (e.type in ('verify_facts', 'support_remedy') and requested_action = 'reject')
    ) then return jsonb_build_object('error', 'incompatible_action'); end if;

    if jsonb_typeof(e.proposed_action) is distinct from 'object' or octet_length(e.proposed_action::text) > 8192
       or e.proposed_action->>'required_decision' is distinct from e.type
       or (e.proposed_action->>'order_id' is not null and (
           not pg_input_is_valid(e.proposed_action->>'order_id', 'uuid')
           or case when pg_input_is_valid(e.proposed_action->>'order_id', 'uuid')
                   then (e.proposed_action->>'order_id')::uuid is distinct from t.order_id end
       )) then return jsonb_build_object('error', 'incompatible_state'); end if;

    if e.type in ('refund_decision', 'fulfillment_review') then
        select * into d from shoppilot_ticket.refund_decisions where id = linked_refund for update;
        if d.id is null then return jsonb_build_object('error', 'incompatible_state'); end if;
        is_ticket_commerce := d.source_type in ('order_cancellation', 'order_return');

        if is_ticket_commerce then
            if e.type <> 'refund_decision'
               or d.order_id is distinct from t.order_id
               or (d.ticket_id, d.job_id) is distinct from (t.id, j.id)
               or d.currency not in ('USD', 'INR') or d.currency is distinct from o.currency
               or d.requested_scope is distinct from 'whole_order'
               or d.disposition <> 'pending_review' or d.reserved_amount <> 0 or d.settlement <> 'not_settled'
               or d.calculated_amount is null or d.calculated_amount <= 0
            then return jsonb_build_object('error', 'incompatible_state'); end if;

            if d.source_type = 'order_cancellation' and requested_action = 'reject' then
                return jsonb_build_object('error', 'incompatible_action');
            end if;
            if d.source_type = 'order_cancellation' and o.status is distinct from 'cancelled' then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
            if d.source_type = 'order_return' then
                if o.status is distinct from 'delivered' then
                    return jsonb_build_object('error', 'incompatible_state');
                end if;
                select * into ret from public.returns
                where order_id = o.id and status in ('requested', 'approved')
                order by created_at desc, id desc limit 1 for update;
                if not found or ret.status is distinct from 'requested' then
                    return jsonb_build_object('error', 'incompatible_state');
                end if;
            end if;
        else
            if d.order_id is distinct from t.order_id or (d.ticket_id, d.job_id) is distinct from (t.id, j.id)
               or d.origin <> 'synthetic' or d.currency <> 'USD' or d.currency is distinct from o.currency
               or d.settlement <> 'not_settled'
               or d.calculated_amount is null or d.calculated_amount <= 0
               or (e.type = 'refund_decision' and (d.disposition <> 'pending_review' or d.reserved_amount <> 0))
               or (e.type = 'fulfillment_review' and (d.disposition <> 'internally_approved'
                   or d.reason <> 'within_limit' or d.reserved_amount <> d.calculated_amount))
            then return jsonb_build_object('error', 'incompatible_state'); end if;
            perform 1 from public.ticket_messages m where m.id in (
                d.confirmation_message_id,
                (select in_reply_to_message_id from public.ticket_messages where id = d.confirmation_message_id)
            ) order by m.id for share;
        end if;
    elsif linked_refund is not null then
        return jsonb_build_object('error', 'incompatible_state');
    end if;

    snapshot := shoppilot_ticket.escalation_review_facts(e.id);
    if snapshot->>'fingerprint' is distinct from fingerprint then
        return jsonb_build_object('error', 'stale_fingerprint');
    end if;

    if requested_action = 'approve' then
        if is_ticket_commerce then
            select count(*)::integer into succeeded_count
            from public.payments p where p.order_id = o.id and p.status = 'succeeded';
            if succeeded_count <> 1 or d.payment_id is null then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
            select * into p_row from public.payments p
            where p.id = d.payment_id and p.order_id = o.id and p.status = 'succeeded' for share;
            if not found or p_row.customer_id is distinct from o.customer_id
               or p_row.currency is distinct from o.currency
               or p_row.amount is distinct from o.total or p_row.amount <= 0 then
                return jsonb_build_object('error', 'incompatible_state');
            end if;

            select * into f_row from shoppilot_ticket.order_facts f
            where f.order_id = o.id order by f.revision desc limit 1;
            has_facts := found;
            if has_facts then
                if f_row.conflicting
                   or (f_row.currency is not null and f_row.currency is distinct from o.currency)
                   or (f_row.settled_amount is not null and f_row.settled_amount is distinct from p_row.amount)
                   or coalesce(f_row.completed_external_refunds, 0) < 0
                   or coalesce(f_row.external_reservations, 0) < 0 then
                    return jsonb_build_object('error', 'incompatible_state');
                end if;
            end if;

            select coalesce(sum(rd.reserved_amount), 0) into prior_obligations
            from shoppilot_ticket.refund_decisions rd
            where rd.order_id = o.id and rd.id <> d.id
              and (rd.disposition in ('internally_approved', 'approved') or rd.settlement in ('pending_settlement', 'settled'));

            prior_obligations := prior_obligations
                + coalesce(case when has_facts then f_row.completed_external_refunds else 0 end, 0)
                + coalesce(case when has_facts then f_row.external_reservations else 0 end, 0);

            if prior_obligations + d.calculated_amount > p_row.amount then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
        else
            if j.source <> 'reply' or d.requested_scope <> 'whole_order'
               or e.proposed_action->>'order_id' is null or e.proposed_action->>'reason' is distinct from d.reason
               or shoppilot_ticket.ticket_question(coalesce(t.description, t.subject))
                  !~ '^(full refund|i (request|want|would like) a (full|whole-order) refund for (my|the|this) (linked )?order)$'
               or (t.description is not null and shoppilot_ticket.ticket_question(t.subject) not in
                   ('question', 'support question', 'refund request', 'full refund',
                    shoppilot_ticket.ticket_question(t.description))) then
                return jsonb_build_object('error', 'incompatible_state');
            end if;
            perform 1 from public.ticket_messages reply
            join public.ticket_messages prompt on prompt.id = reply.in_reply_to_message_id and prompt.ticket_id = reply.ticket_id
            where reply.id = d.confirmation_message_id and reply.ticket_id = t.id
              and reply.sender_type = 'customer' and reply.sender_id = t.customer_id and not reply.is_internal
              and reply.confirms_whole_refund and reply.confirmed_order_id = t.order_id
              and shoppilot_ticket.ticket_question(reply.content) = 'i confirm the full-order refund request'
              and prompt.ai_job_id = j.predecessor_id and prompt.sender_type = 'ai' and not prompt.is_internal
              and prompt.clarification_kind = 'refund_confirmation'
            for share of reply, prompt;
            if not found then return jsonb_build_object('error', 'incompatible_state'); end if;
            facts := shoppilot_ticket.evaluate_return_refund(t.order_id, clock_timestamp());
            if facts->>'eligibility' is distinct from 'eligible' or facts->>'finance_reason' is not null
               or facts->>'currency' is distinct from 'USD'
               or (facts->>'policy_id')::uuid is distinct from d.policy_id
               or (facts->>'facts_revision')::integer is distinct from d.facts_revision
               or (facts->>'amount')::numeric is distinct from d.calculated_amount
               or (d.reason = 'above_limit' and ((facts->>'approval_limit') is null
                   or d.calculated_amount <= (facts->>'approval_limit')::numeric))
               or (d.reason = 'auto_approval_disabled' and facts->>'approval_limit' is not null)
               or not shoppilot_ticket.synthetic_enabled()
            then return jsonb_build_object('error', 'incompatible_state'); end if;
        end if;
    end if;

    r.id := gen_random_uuid();
    r.escalation_id := e.id; r.ticket_id := t.id; r.job_id := j.id; r.escalation_type := e.type;
    r.actor_id := actor; r.actor_role := 'admin'; r.action := requested_action;
    r.client_request_id := request_key; r.decision_reason := normalized_reason;
    r.expected_fingerprint := fingerprint; r.applied_fingerprint := snapshot->>'fingerprint';
    r.request_digest := shoppilot_ticket.review_request_digest(actor, target, requested_action, fingerprint, normalized_reason);
    r.decided_at := clock_timestamp();
    if d.id is not null then
        r.prior_disposition := d.disposition; r.prior_reason := d.reason; r.prior_reserved_amount := d.reserved_amount;
    end if;

    case requested_action
        when 'approve' then
            update shoppilot_ticket.refund_decisions set disposition = 'internally_approved',
                reason = 'human_approved', reserved_amount = calculated_amount
            where id = d.id and disposition = 'pending_review' returning * into strict d;
            if is_ticket_commerce and d.source_type = 'order_return' then
                update public.returns set status = 'approved', updated_at = r.decided_at
                where id = ret.id and status = 'requested';
            end if;
            r.outcome := 'approved'; audit_action := 'escalation.approved';
            if not is_ticket_commerce then
                template := 'A team member approved the calculated refund of USD ' || d.calculated_amount::numeric(12, 2)::text ||
                    ' for internal processing. No refund has been settled and no money has been transferred.';
            end if;
        when 'reject' then
            r.outcome := 'rejected'; audit_action := 'escalation.rejected';
            if d.id is not null then
                update shoppilot_ticket.refund_decisions set disposition = 'rejected', reason = 'human_rejected'
                where id = d.id and disposition = 'pending_review' returning * into strict d;
                if is_ticket_commerce and d.source_type = 'order_return' then
                    update public.returns set status = 'rejected', updated_at = r.decided_at
                    where id = ret.id and status = 'requested';
                end if;
                if not is_ticket_commerce then
                    template := 'A team member reviewed the calculated refund and did not approve it. No refund has been issued.';
                end if;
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
    update public.escalations set status = r.outcome::public.escalation_status, resolved_at = r.decided_at, resolved_by = actor
    where id = e.id and status = 'pending';
    if not found then raise exception 'Escalation decision state changed'; end if;

    if is_ticket_commerce then
        -- Transition ticket escalated -> open so resumption can settle, notify once, and resolve.
        update public.tickets set status = 'open' where id = t.id and status = 'escalated';
        r.message_id := null;
    else
        insert into public.ticket_messages(ticket_id, sender_type, sender_id, is_internal, content, created_at)
        values(t.id, 'admin', actor, false, template, r.decided_at) returning id into r.message_id;
    end if;

    r.outcome_digest := shoppilot_ticket.review_outcome_digest(r);
    insert into shoppilot_ticket.escalation_decisions select (r).*;
    insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
    values(actor, 'admin', audit_action, 'public.escalations', jsonb_strip_nulls(jsonb_build_object(
        'escalation_id', e.id, 'ticket_id', t.id, 'job_id', j.id, 'receipt_id', r.id, 'refund_decision_id', d.id,
        'message_id', r.message_id, 'from_status', 'pending', 'to_status', r.outcome, 'action', r.action,
        'has_reason', normalized_reason is not null, 'fingerprint', fingerprint, 'client_request_id', request_key)));
    if requested_action = 'approve' then
        insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
        values(actor, 'admin', 'refund.reserved', 'shoppilot_ticket.refund_decisions', jsonb_build_object(
            'decision_id', d.id, 'receipt_id', r.id, 'amount', d.reserved_amount, 'currency', d.currency,
            'settlement', d.settlement, 'disposition', d.disposition));
    end if;
    return shoppilot_ticket.review_receipt(r, false);
end;
$$;

-- 6. Post-approval/rejection ticket resumption & deduplicated customer notification (T-27.4).
create or replace function public.complete_ticket_escalation_resumption(
    p_actor uuid,
    p_escalation_id uuid
) returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.clock_timestamp();
    v_actor_role text;
    e public.escalations%rowtype;
    t public.tickets%rowtype;
    d shoppilot_ticket.refund_decisions%rowtype;
    v_settle record;
    v_msg_id uuid;
    v_notif_text text;
begin
    if p_actor is not null then
        select p.role::text into v_actor_role
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'admin'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now);
    end if;
    if v_actor_role is null then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    select * into e from public.escalations where id = p_escalation_id for update;
    if not found or e.ticket_id is null or e.refund_decision_id is null then
        return jsonb_build_object('skipped', true);
    end if;

    select * into t from public.tickets where id = e.ticket_id for update;
    if not found then
        return jsonb_build_object('skipped', true);
    end if;

    select * into d from shoppilot_ticket.refund_decisions where id = e.refund_decision_id for update;
    if not found or d.source_type not in ('order_cancellation', 'order_return') then
        return jsonb_build_object('skipped', true);
    end if;

    if e.status = 'approved' and d.disposition in ('internally_approved', 'approved') then
        if d.settlement in ('not_settled', 'pending_settlement', 'failed') then
            select * into v_settle from public.settle_refund_decision(p_actor, d.id);
            select * into d from shoppilot_ticket.refund_decisions where id = d.id;
        end if;
        if d.settlement <> 'settled' then
            return jsonb_build_object('error', 'settlement_incomplete', 'settlement', d.settlement);
        end if;

        -- Deduplicate customer notification per escalation_id.
        if not exists (
            select 1 from public.audit_logs al
            where al.action = 'ticket.customer_notified'
              and al.metadata->>'escalation_id' = e.id::text
        ) then
            v_notif_text := 'Your refund of ' || d.currency || ' ' || d.reserved_amount::numeric(12, 2)::text ||
                ' has been approved and settled (ref: ' || coalesce(d.settlement_ref, 'confirmed') || ').';
            insert into public.ticket_messages(ticket_id, sender_type, is_internal, content, created_at)
            values (t.id, 'ai', false, v_notif_text, v_now)
            returning id into v_msg_id;

            insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
            values (p_actor, 'admin', 'ticket.customer_notified', 'public.ticket_messages', jsonb_build_object(
                'escalation_id', e.id, 'ticket_id', t.id, 'message_id', v_msg_id,
                'refund_decision_id', d.id, 'settlement_ref', d.settlement_ref
            ));
        end if;

        if t.status = 'escalated' then
            update public.tickets set status = 'open' where id = t.id;
            t.status := 'open';
        end if;
        if t.status = 'open' then
            update public.tickets set status = 'in_progress' where id = t.id;
            t.status := 'in_progress';
        end if;
        if t.status = 'in_progress' then
            update public.tickets set status = 'resolved' where id = t.id;
            insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
            values (p_actor, 'admin', 'ticket.resolved_after_approval', 'public.tickets', jsonb_build_object(
                'ticket_id', t.id, 'escalation_id', e.id, 'refund_decision_id', d.id,
                'settlement_ref', d.settlement_ref
            ));
        end if;

        return jsonb_build_object(
            'status', 'resolved',
            'settlement', d.settlement,
            'settled_at', d.settled_at,
            'settlement_ref', d.settlement_ref,
            'ticket_id', t.id
        );
    elsif e.status = 'rejected' and d.disposition = 'rejected' then
        if not exists (
            select 1 from public.audit_logs al
            where al.action = 'ticket.customer_notified'
              and al.metadata->>'escalation_id' = e.id::text
        ) then
            v_notif_text := 'Your return and refund request was reviewed and was not approved. No refund has been issued.';
            insert into public.ticket_messages(ticket_id, sender_type, is_internal, content, created_at)
            values (t.id, 'ai', false, v_notif_text, v_now)
            returning id into v_msg_id;

            insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
            values (p_actor, 'admin', 'ticket.customer_notified', 'public.ticket_messages', jsonb_build_object(
                'escalation_id', e.id, 'ticket_id', t.id, 'message_id', v_msg_id,
                'refund_decision_id', d.id
            ));
        end if;

        if t.status = 'escalated' then
            update public.tickets set status = 'open' where id = t.id;
            t.status := 'open';
        end if;
        if t.status = 'open' then
            update public.tickets set status = 'in_progress' where id = t.id;
            t.status := 'in_progress';
        end if;
        if t.status = 'in_progress' then
            update public.tickets set status = 'resolved' where id = t.id;
            t.status := 'resolved';
        end if;
        if t.status = 'resolved' then
            update public.tickets set status = 'closed' where id = t.id;
            insert into public.audit_logs(actor_id, actor_type, action, resource, metadata)
            values (p_actor, 'admin', 'ticket.closed_after_rejection', 'public.tickets', jsonb_build_object(
                'ticket_id', t.id, 'escalation_id', e.id, 'refund_decision_id', d.id
            ));
        end if;

        return jsonb_build_object('status', 'closed', 'ticket_id', t.id);
    end if;

    return jsonb_build_object('skipped', true);
end;
$$;

revoke all on function public.complete_ticket_escalation_resumption(uuid, uuid)
    from public, anon, authenticated, service_role, shoppilot_ticket_worker;
grant execute on function public.complete_ticket_escalation_resumption(uuid, uuid)
    to shoppilot_api;

-- 7. Worker-driven recovery for approved-but-unsettled ticket refunds (T-27.4 / T-27.5).
create or replace function shoppilot_ticket.recover_approved_resumptions(batch smallint default 10)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare
    rec record;
    v_res jsonb;
    v_count integer := 0;
begin
    if batch is null or batch not between 1 and 50 then
        return 0;
    end if;

    for rec in
        select e.id as escalation_id, e.resolved_by as actor_id
        from public.escalations e
        join public.tickets t on t.id = e.ticket_id
        join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id
        where e.status = 'approved'
          and e.resolved_by is not null
          and d.source_type in ('order_cancellation', 'order_return')
          and (d.settlement <> 'settled' or t.status not in ('resolved', 'closed'))
        order by e.resolved_at asc nulls last, e.id asc
        limit batch
    loop
        begin
            v_res := public.complete_ticket_escalation_resumption(rec.actor_id, rec.escalation_id);
            if coalesce(v_res->>'status', '') in ('resolved', 'closed') then
                v_count := v_count + 1;
            end if;
        exception when others then
            -- Continue recovering other items safely.
            null;
        end;
    end loop;

    return v_count;
end;
$$;

revoke all on function shoppilot_ticket.recover_approved_resumptions(smallint)
    from public, anon, authenticated, service_role, shoppilot_api;
grant execute on function shoppilot_ticket.recover_approved_resumptions(smallint)
    to shoppilot_ticket_worker;

commit;
