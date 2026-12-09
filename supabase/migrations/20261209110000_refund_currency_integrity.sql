begin;

-- T-19.3: Enforce end-to-end currency consistency between the authoritative
-- order, financial facts, return policy, and refund decision:
--   orders.currency = order_facts.currency = return_policies.currency = refund_decisions.currency
-- Preserves existing function signatures, SECURITY DEFINER, search_path, and ACLs.

create or replace function shoppilot_ticket.evaluate_return_refund(target uuid, evaluated_at timestamptz)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare f shoppilot_ticket.order_facts%rowtype; p shoppilot_ticket.return_policies%rowtype;
    o public.orders%rowtype; items jsonb; eligibility text := 'undetermined'; reason text;
    finance_reason text; net numeric; policy_amount numeric; balance numeric; local_reservations numeric;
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
            select coalesce(sum(reserved_amount),0) into local_reservations
                from shoppilot_ticket.refund_decisions where order_id=target and disposition='internally_approved';
            net := f.gross_merchandise-f.discount;
            policy_amount := net + case when p.include_tax then f.tax else 0 end
                + case when p.include_shipping then f.shipping else 0 end;
            balance := f.settled_amount-f.completed_external_refunds-f.external_reservations-local_reservations;
            finance_reason := case
                when net<0 or net+f.tax+f.shipping<>f.settled_amount or balance<0
                    or policy_amount>f.settled_amount then 'financial_conflict'
                when f.external_reservations+local_reservations>0 then 'already_reserved'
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

create or replace function shoppilot_ticket.decide_escalation(
    actor uuid,target uuid,requested_action text,fingerprint text,request_key uuid,internal_reason text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    e public.escalations%rowtype; t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype;
    o public.orders%rowtype; d shoppilot_ticket.refund_decisions%rowtype;
    r shoppilot_ticket.escalation_decisions%rowtype;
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
    -- A waiter must be able to see a receipt or reservation committed while
    -- it waited, even when called directly by the trusted backend role.
    if current_setting('transaction_isolation')<>'read committed' then
        raise exception 'Escalation decisions require READ COMMITTED' using errcode='40001';
    end if;
    -- First lock: one writer per actor/key even when the tickets differ. Hash
    -- collisions only cause waiting, never alias durable request identities.
    perform pg_advisory_xact_lock(hashtextextended('phase13.decision:'||actor::text||':'||request_key::text,0));
    select e0.ticket_id,e0.ticket_job_id,e0.refund_decision_id,t0.customer_id,t0.order_id
    into parent_ticket,parent_job,linked_refund,owner_id,linked_order
    from public.escalations e0 left join public.tickets t0 on t0.id=e0.ticket_id where e0.id=target;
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
    if parent_ticket is null then return jsonb_build_object('error','not_found'); end if;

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
        -- Even rejection/acknowledgement binds this evidence in the review
        -- snapshot. Lock the existing rows before hashing their contents.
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
        -- The worker's same explicit request boundary: current request text
        -- and the committed customer answer to this job's predecessor prompt.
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
