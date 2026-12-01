begin;

create domain shoppilot_ticket.usd_amount as numeric
    check (value between 0 and 9999999999.99 and scale(value)<=2);

-- The table is empty on migration. Only the deployment owner can designate
-- an isolated synthetic database and enable it; there is no verified mode.
create table shoppilot_ticket.synthetic_activation (
    singleton boolean primary key default true check (singleton),
    environment_marker text not null check (environment_marker ~ '^shoppilot_(phase610|synthetic)_[a-f0-9]{12}$'),
    approval_ref text not null check (octet_length(approval_ref) between 1 and 200)
);
alter table shoppilot_ticket.synthetic_activation enable row level security;

create function shoppilot_ticket.synthetic_enabled() returns boolean
language sql stable security definer set search_path = '' as $$
    select exists (
        select 1 from shoppilot_ticket.synthetic_activation a join pg_catalog.pg_database d
          on d.datname=current_database()
        where shobj_description(d.oid,'pg_database')=a.environment_marker
    );
$$;

create function shoppilot_ticket.enable_synthetic(marker text, approval text)
returns void language plpgsql security definer set search_path = '' as $$
begin
    if marker is distinct from (
        select shobj_description(oid,'pg_database') from pg_catalog.pg_database where datname=current_database()
    ) then raise exception 'Synthetic deployment marker mismatch' using errcode='23514'; end if;
    insert into shoppilot_ticket.synthetic_activation(environment_marker,approval_ref) values(marker,approval);
    insert into public.audit_logs(actor_type,action,resource,metadata)
        values('system','ticket_finance.synthetic_enabled','shoppilot_ticket.synthetic_activation',
            jsonb_build_object('environment_marker',marker,'approval_ref',approval));
end;
$$;

create table shoppilot_ticket.return_policies (
    id uuid primary key default gen_random_uuid(),
    origin text not null check (origin in ('synthetic','verified')),
    version integer not null check (version > 0),
    currency text not null check (currency='USD'),
    effective_from timestamptz not null,
    effective_until timestamptz not null,
    timezone_name text not null check (octet_length(timezone_name) between 1 and 80),
    window_days integer not null check (window_days between 0 and 365),
    eligible_status public.order_status not null check (eligible_status='delivered'),
    scope text not null check (scope='whole_order'),
    exclude_final_sale boolean not null check (exclude_final_sale),
    require_condition boolean not null,
    require_packaging boolean not null,
    include_tax boolean not null,
    include_shipping boolean not null,
    auto_approval_limit shoppilot_ticket.usd_amount,
    approval_ref text not null check (octet_length(approval_ref) between 1 and 200),
    approval_digest bytea not null check (octet_length(approval_digest)=32),
    published_at timestamptz not null default clock_timestamp(),
    unique(origin,currency,version),
    unique(id,origin),
    check (isfinite(effective_from) and isfinite(effective_until) and effective_from<effective_until),
    check (auto_approval_limit is null or (origin='synthetic' and auto_approval_limit>0))
);
alter table shoppilot_ticket.return_policies enable row level security;

create table shoppilot_ticket.order_facts (
    order_id uuid not null references public.orders(id) on delete restrict,
    revision integer not null check (revision>0),
    origin text not null check (origin in ('synthetic','verified')),
    source_ref text not null check (octet_length(source_ref) between 1 and 200),
    policy_id uuid,
    purchased_at timestamptz,
    delivered_at timestamptz,
    delivery_source text check (delivery_source in ('carrier','fulfillment','synthetic')),
    delivery_event_ref text check (octet_length(delivery_event_ref) between 1 and 200),
    item_count smallint check (item_count between 1 and 20),
    item_digest bytea check (octet_length(item_digest)=32),
    any_final_sale boolean,
    condition_ok boolean,
    packaging_ok boolean,
    inspection_ref text check (octet_length(inspection_ref) between 1 and 200),
    prior_return_count integer check (prior_return_count>=0),
    return_history_ref text check (octet_length(return_history_ref) between 1 and 200),
    currency text check (currency ~ '^[A-Z]{3}$'),
    payment_state text check (payment_state in ('unpaid','captured','settled')),
    payment_ref text check (octet_length(payment_ref) between 1 and 200),
    settled_amount shoppilot_ticket.usd_amount,
    gross_merchandise shoppilot_ticket.usd_amount,
    discount shoppilot_ticket.usd_amount,
    tax shoppilot_ticket.usd_amount,
    shipping shoppilot_ticket.usd_amount,
    completed_external_refunds shoppilot_ticket.usd_amount,
    external_reservations shoppilot_ticket.usd_amount,
    ledger_complete_at timestamptz,
    ledger_ref text check (octet_length(ledger_ref) between 1 and 200),
    conflicting boolean not null default false,
    verified_at timestamptz not null default clock_timestamp(),
    primary key(order_id,revision),
    unique(order_id,source_ref),
    unique(order_id,revision,policy_id,origin),
    foreign key(policy_id,origin) references shoppilot_ticket.return_policies(id,origin),
    check ((purchased_at is null)=(policy_id is null)),
    check (purchased_at is null or isfinite(purchased_at)),
    check (isfinite(verified_at)),
    check (
        (delivered_at is null and delivery_source is null and delivery_event_ref is null)
        or (delivered_at is not null and isfinite(delivered_at) and delivery_source is not null
            and delivery_event_ref is not null and (delivery_source='synthetic')=(origin='synthetic'))
    ),
    check ((item_count is null)=(item_digest is null)),
    check (inspection_ref is not null or (condition_ok is null and packaging_ok is null)),
    check ((prior_return_count is null)=(return_history_ref is null)),
    check (
        (settled_amount is null and gross_merchandise is null and discount is null and tax is null
         and shipping is null and completed_external_refunds is null and external_reservations is null)
        or currency is not distinct from 'USD'
    ),
    check ((payment_state is not distinct from 'settled')=(settled_amount is not null)),
    check (payment_state is null or payment_ref is not null),
    check (ledger_complete_at is null or (
        isfinite(ledger_complete_at) and ledger_ref is not null
        and payment_ref is not null and completed_external_refunds is not null and external_reservations is not null
    ))
);
create index ticket_order_facts_policy on shoppilot_ticket.order_facts(policy_id);
alter table shoppilot_ticket.order_facts enable row level security;

create table shoppilot_ticket.refund_decisions (
    id uuid primary key default gen_random_uuid(),
    ticket_id uuid not null,
    job_id uuid not null unique,
    order_id uuid not null,
    facts_revision integer not null,
    policy_id uuid not null,
    origin text not null default 'synthetic' check (origin='synthetic'),
    confirmation_message_id uuid not null,
    currency text not null default 'USD' check (currency='USD'),
    requested_scope text not null default 'whole_order' check (requested_scope='whole_order'),
    calculated_amount shoppilot_ticket.usd_amount,
    disposition text not null check (disposition in ('pending_review','internally_approved','rejected')),
    reason text not null check (reason in (
        'within_limit','above_limit','auto_approval_disabled','ineligible','zero_refundable','already_refunded','unpaid'
    )),
    reserved_amount shoppilot_ticket.usd_amount not null default 0,
    settlement text not null default 'not_settled' check (settlement='not_settled'),
    decided_at timestamptz not null default clock_timestamp(),
    unique(id,job_id),
    foreign key(job_id,ticket_id) references shoppilot_ticket.jobs(id,ticket_id) on delete restrict,
    foreign key(confirmation_message_id,ticket_id) references public.ticket_messages(id,ticket_id) on delete restrict,
    foreign key(order_id,facts_revision,policy_id,origin)
        references shoppilot_ticket.order_facts(order_id,revision,policy_id,origin) on delete restrict,
    check (
        (disposition='internally_approved' and reason='within_limit' and calculated_amount is not null
         and calculated_amount>0 and reserved_amount=calculated_amount)
        or (disposition='pending_review' and reason in ('above_limit','auto_approval_disabled')
            and calculated_amount is not null and calculated_amount>0 and reserved_amount=0)
        or (disposition='rejected' and reason in ('ineligible','zero_refundable','already_refunded','unpaid')
            and reserved_amount=0)
    )
);
create unique index ticket_refunds_one_reservation
    on shoppilot_ticket.refund_decisions(order_id) where disposition='internally_approved';
create index ticket_refunds_order on shoppilot_ticket.refund_decisions(order_id,decided_at);
alter table shoppilot_ticket.refund_decisions enable row level security;

alter table public.escalations add column refund_decision_id uuid,
    add constraint escalations_refund_scope check (
        refund_decision_id is null or (ticket_job_id is not null and type in ('refund_decision','fulfillment_review'))
    ),
    add constraint escalations_same_refund_job foreign key(refund_decision_id,ticket_job_id)
        references shoppilot_ticket.refund_decisions(id,job_id) on delete restrict;
create unique index escalations_refund_decision
    on public.escalations(refund_decision_id) where refund_decision_id is not null;

create function shoppilot_ticket.reject_financial_rewrite() returns trigger
language plpgsql set search_path = '' as $$
begin
    raise exception 'Published policy and order facts are immutable' using errcode='23514';
end;
$$;
create trigger return_policies_immutable before update or delete on shoppilot_ticket.return_policies
    for each row execute function shoppilot_ticket.reject_financial_rewrite();
create trigger order_facts_immutable before update or delete on shoppilot_ticket.order_facts
    for each row execute function shoppilot_ticket.reject_financial_rewrite();

create function shoppilot_ticket.publish_policy(payload jsonb) returns uuid
language plpgsql security definer set search_path = '' as $$
declare p shoppilot_ticket.return_policies%rowtype;
begin
    p := jsonb_populate_record(null::shoppilot_ticket.return_policies,payload);
    if p.origin is distinct from 'synthetic' or not shoppilot_ticket.synthetic_enabled()
       or not exists (select 1 from pg_catalog.pg_timezone_names where name=p.timezone_name
            and (name='UTC' or name ~ '^[A-Za-z_]+/[A-Za-z_+/-]+$')) then
        raise exception 'Policy publication denied' using errcode='23514';
    end if;
    lock table shoppilot_ticket.return_policies in share row exclusive mode;
    if exists (
        select 1 from shoppilot_ticket.return_policies prior
        where prior.origin=p.origin and prior.currency=p.currency
          and prior.effective_from<p.effective_until and p.effective_from<prior.effective_until
    ) then raise exception 'Policy interval overlaps existing publication' using errcode='23514'; end if;
    p.id := gen_random_uuid();
    p.published_at := clock_timestamp();
    insert into shoppilot_ticket.return_policies select (p).*;
    insert into public.audit_logs(actor_type,action,resource,metadata)
        values('system','return_policy.published','shoppilot_ticket.return_policies',
            jsonb_build_object('policy_id',p.id,'version',p.version,'origin',p.origin,'approval_ref',p.approval_ref));
    return p.id;
end;
$$;

-- The order lock serializes imports, final evaluation, and reservations.
-- Child rows are locked before computing their digest. The lookahead means a
-- larger or empty order cannot verify against a supported item set.
create function shoppilot_ticket.order_items_identity(target uuid) returns jsonb
language sql security definer set search_path = '' as $$
    select jsonb_build_object('count',count(*),'valid',coalesce(bool_and(i.price between 0 and 9999999999.99),false),
        'digest',encode(sha256(convert_to(
        coalesce(jsonb_agg(jsonb_build_array(i.id,i.product_id,i.quantity,i.price) order by i.id),'[]'::jsonb)::text,
        'UTF8')),'hex'))
    from (select id,product_id,quantity,price from public.order_items where order_id=$1
          order by id limit 21 for share) i;
$$;

create function shoppilot_ticket.append_order_facts(target uuid,payload jsonb) returns integer
language plpgsql security definer set search_path = '' as $$
declare f shoppilot_ticket.order_facts%rowtype; prior shoppilot_ticket.order_facts%rowtype; items jsonb;
    source_revision integer; source_key text;
begin
    if payload->>'origin' is distinct from 'synthetic' or not shoppilot_ticket.synthetic_enabled() then
        raise exception 'Fact import denied' using errcode='23514';
    end if;
    source_key := payload->>'source_ref';
    if source_key is null or octet_length(source_key) not between 1 and 200
       or payload->>'revision' is null or payload->>'revision' !~ '^[1-9][0-9]{0,8}$' then
        raise exception 'Invalid fact source identity' using errcode='23514';
    end if;
    source_revision := (payload->>'revision')::integer;
    perform 1 from public.orders where id=target for update;
    if not found then raise exception 'Fact import denied' using errcode='23514'; end if;
    select * into prior from shoppilot_ticket.order_facts where order_id=target order by revision desc limit 1;
    if source_revision <> coalesce(prior.revision,0)+1
       or (prior.revision is not null and prior.origin<>'synthetic')
       or exists(select 1 from shoppilot_ticket.order_facts where order_id=target and source_ref=source_key) then
        raise exception 'Out-of-sequence or replayed fact revision' using errcode='23514';
    end if;
    begin
        f := jsonb_populate_record(null::shoppilot_ticket.order_facts,payload);
        f.order_id := target;
        f.verified_at := clock_timestamp();
        f.conflicting := coalesce(f.conflicting,false);
        if (prior.policy_id is not null and (prior.policy_id,prior.purchased_at)
            is distinct from (f.policy_id,f.purchased_at))
           or (f.ledger_complete_at is not null and (
               f.ledger_complete_at>f.verified_at or f.ledger_complete_at<prior.ledger_complete_at
           )) then raise exception 'Invalid facts' using errcode='23514'; end if;
        if f.item_digest is not null then
            items := shoppilot_ticket.order_items_identity(target);
            if items->>'valid' is distinct from 'true' or items->>'digest' is distinct from encode(f.item_digest,'hex')
               or (items->>'count')::integer is distinct from f.item_count then
                f.conflicting := true;
            end if;
        end if;
        insert into shoppilot_ticket.order_facts select (f).*;
    exception when data_exception or integrity_constraint_violation then
        -- The trusted source announced a newer revision. Keep its invalidation
        -- visible without preserving malformed amounts or losing prior policy identity.
        insert into shoppilot_ticket.order_facts(order_id,revision,origin,source_ref,policy_id,purchased_at,conflicting)
            values(target,source_revision,'synthetic',source_key,prior.policy_id,prior.purchased_at,true)
            returning * into f;
    end;
    insert into public.audit_logs(actor_type,action,resource,metadata)
        values('system','return_facts.recorded','shoppilot_ticket.order_facts',
            jsonb_build_object('order_id',target,'revision',f.revision,'origin',f.origin,'conflicting',f.conflicting));
    return f.revision;
end;
$$;

-- Private evaluator. Callers lock the order before entering so the latest
-- revision, item set, and reservations are consistent. Exact SQL numeric is
-- used throughout; strings carry decimals losslessly over the JSON boundary.
create function shoppilot_ticket.evaluate_return_refund(target uuid, evaluated_at timestamptz)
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
        or f.purchased_at>=p.effective_until or (f.currency is not null and f.currency<>p.currency)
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

create function shoppilot_ticket.read_return_facts(job uuid,token uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype;
begin
    t := shoppilot_ticket.lock_scope(job,token,true);
    if t.id is null or t.order_id is null then return null; end if;
    return shoppilot_ticket.evaluate_return_refund(t.order_id,clock_timestamp());
end;
$$;

create or replace function shoppilot_ticket.financial_outcome(
    t public.tickets,j shoppilot_ticket.jobs,route text,evidence jsonb
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare question text; facts jsonb; confirmation uuid; decision uuid; amount numeric; limit_amount numeric;
    disposition text; reason text; answer text; review text;
begin
    question := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
    if (route='return_inquiry' and question !~ '^(return eligibility|can i return (my|the) (whole |linked )?order|is my order eligible for (a )?return)$')
       or (route='refund_inquiry' and question !~ '^(refund amount|how much could i get back for (my|the) (whole |linked )?order|what is (my|the) refundable amount)$')
       or (route='refund_request' and question !~ '^(full refund|i (request|want|would like) a (full|whole-order) refund for (my|the|this) (linked )?order)$')
       then return null;
    end if;
    if t.order_id is null then
        return jsonb_build_object('state','waiting_customer','kind','order','text','Please select the order for this request.');
    end if;
    facts := shoppilot_ticket.evaluate_return_refund(t.order_id,clock_timestamp());
    if evidence is distinct from facts then return jsonb_build_object('error','evidence_changed'); end if;
    if facts->>'eligibility'='undetermined' then
        return jsonb_build_object('state','escalated','review','verify_facts','reason',facts->>'reason',
            'text','I could not verify return eligibility or a refundable amount from the available order facts. This needs review.');
    end if;
    if route='return_inquiry' then
        return jsonb_build_object('state','resolved','text',
            case when facts->>'eligibility'='eligible' then 'The linked order is eligible under the synthetic return policy.'
                 else 'The linked order is ineligible under the synthetic return policy ('||(facts->>'reason')||').' end);
    end if;
    amount := (facts->>'amount')::numeric;
    if route='refund_inquiry' then
        if amount is not null then
            return jsonb_build_object('state','resolved','text',
                'The calculated synthetic refundable amount is USD '||to_char(amount,'FM9999999990.00')||'. No refund was issued.');
        end if;
        return jsonb_build_object('state','escalated','review','verify_facts',
            'reason',coalesce(facts->>'finance_reason',facts->>'reason'),
            'text','I could not confirm a supported refundable amount. No refund was issued.');
    end if;
    if facts->>'eligibility'='ineligible' then
        reason := 'ineligible';
    else
        reason := facts->>'finance_reason';
    end if;
    if reason is not null and reason not in ('ineligible','unpaid','already_refunded','zero_refundable') then
        return jsonb_build_object('state','escalated','review','verify_facts','reason',reason,
            'text','This refund request needs review. No refund was issued.');
    end if;
    -- The confirmation must be the committed customer input of this exact
    -- generation, answering the predecessor's specific whole-order prompt.
    if j.source='reply' then
        select r.id into confirmation from public.ticket_messages r
        join public.ticket_messages m on m.id=r.in_reply_to_message_id and m.ticket_id=r.ticket_id
        where r.ticket_id=t.id and r.sender_type='customer' and r.sender_id=t.customer_id
          and not r.is_internal and r.confirms_whole_refund and r.confirmed_order_id=t.order_id
          and m.ai_job_id=j.predecessor_id and m.clarification_kind='refund_confirmation'
          and m.sender_type='ai' and not m.is_internal
          and shoppilot_ticket.ticket_question(r.content)='i confirm the full-order refund request'
        for share of r,m;
    end if;
    if confirmation is null then
        return jsonb_build_object('state','waiting_customer','kind','refund_confirmation',
            'text','Please confirm whether you are requesting a full refund for the linked order.');
    end if;
    if not shoppilot_ticket.synthetic_enabled() or facts->>'currency' is distinct from 'USD' then return null; end if;
    limit_amount := (facts->>'approval_limit')::numeric;
    if reason is not null then
        disposition := 'rejected';
        review := 'verify_facts';
        answer := 'The synthetic full refund request did not qualify. No refund was issued.';
    elsif limit_amount is not null and amount<=limit_amount then
        disposition := 'internally_approved';
        reason := 'within_limit';
        review := 'fulfillment_review';
        answer := 'A synthetic internal approval was recorded for USD '||to_char(amount,'FM9999999990.00')||
            '. It needs fulfillment review. No refund was issued.';
    else
        disposition := 'pending_review';
        reason := case when limit_amount is null then 'auto_approval_disabled' else 'above_limit' end;
        review := 'refund_decision';
        answer := 'The synthetic calculated amount is USD '||to_char(amount,'FM9999999990.00')||
            ' and requires human review. No refund was issued.';
    end if;
    insert into shoppilot_ticket.refund_decisions(ticket_id,job_id,order_id,facts_revision,
        policy_id,confirmation_message_id,calculated_amount,disposition,reason,reserved_amount)
    values(t.id,j.id,t.order_id,(facts->>'facts_revision')::integer,(facts->>'policy_id')::uuid,
        confirmation,amount,disposition,reason,case when disposition='internally_approved' then amount else 0 end)
    returning id into decision;
    insert into public.audit_logs(actor_type,action,resource,metadata)
        values('ai','ticket.refund_decision','shoppilot_ticket.refund_decisions',
            jsonb_build_object('ticket_id',t.id,'job_id',j.id,'decision_id',decision,
                'disposition',disposition,'reason',reason,'settlement','not_settled'));
    return jsonb_build_object('state','escalated','review',review,'reason',reason,'text',answer,'decision_id',decision);
end;
$$;

create function shoppilot_ticket.link_refund_escalation() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
    select d.id into new.refund_decision_id from shoppilot_ticket.refund_decisions d
    where d.job_id=new.ticket_job_id and d.ticket_id=new.ticket_id
      and d.disposition in ('pending_review','internally_approved');
    return new;
end;
$$;
create trigger escalations_link_refund before insert on public.escalations for each row
    when (new.ticket_job_id is not null and new.type in ('refund_decision','fulfillment_review'))
    execute function shoppilot_ticket.link_refund_escalation();

create or replace function shoppilot_ticket.receipt_refund_id(job uuid) returns text
language sql security definer set search_path = '' as $$
    select d.id::text from shoppilot_ticket.refund_decisions d
      left join public.escalations e on e.ticket_job_id=d.job_id
      where d.job_id=$1 and (d.disposition='rejected' or e.refund_decision_id=d.id);
$$;

revoke all on domain shoppilot_ticket.usd_amount from public,anon,authenticated,service_role,
    shoppilot_api,shoppilot_ticket_worker;
revoke all on shoppilot_ticket.synthetic_activation,shoppilot_ticket.return_policies,
    shoppilot_ticket.order_facts,shoppilot_ticket.refund_decisions
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
revoke execute on function shoppilot_ticket.synthetic_enabled(),shoppilot_ticket.enable_synthetic(text,text),
    shoppilot_ticket.reject_financial_rewrite(),shoppilot_ticket.publish_policy(jsonb),
    shoppilot_ticket.order_items_identity(uuid),shoppilot_ticket.append_order_facts(uuid,jsonb),
    shoppilot_ticket.evaluate_return_refund(uuid,timestamptz),shoppilot_ticket.read_return_facts(uuid,uuid)
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
revoke execute on function shoppilot_ticket.link_refund_escalation(),
    shoppilot_ticket.financial_outcome(public.tickets,shoppilot_ticket.jobs,text,jsonb)
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
grant execute on function shoppilot_ticket.read_return_facts(uuid,uuid) to shoppilot_ticket_worker;

commit;
