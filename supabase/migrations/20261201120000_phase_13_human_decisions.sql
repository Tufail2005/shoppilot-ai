begin;

-- Only the function body uses the new enum value; it runs after commit.
alter type public.escalation_status add value 'acknowledged';

alter table public.escalations
    add constraint escalation_receipt_scope unique (id,ticket_id,ticket_job_id,type),
    add constraint escalations_decision_shape check (
        ticket_id is null or status='resolved'
        or (status='pending' and resolved_at is null and resolved_by is null)
        or (status<>'pending' and resolved_at is not null
            and (status<>'superseded' or resolved_by is null))
    ) not valid;

-- Assert the Phase 12 CHECK inventory before changing either predicate.
do $$
declare reason_check text; state_check text;
begin
    select pg_catalog.pg_get_constraintdef(c.oid) into strict reason_check
    from pg_catalog.pg_constraint c where c.conrelid='shoppilot_ticket.refund_decisions'::regclass
      and c.conname='refund_decisions_reason_check' and c.contype='c';
    select c.conname into strict state_check
    from pg_catalog.pg_constraint c where c.conrelid='shoppilot_ticket.refund_decisions'::regclass
      and c.contype='c' and pg_catalog.pg_get_constraintdef(c.oid) like '%pending_review%above_limit%reserved_amount%';
    if reason_check <> 'CHECK ((reason = ANY (ARRAY[''within_limit''::text, ''above_limit''::text, ''auto_approval_disabled''::text, ''ineligible''::text, ''zero_refundable''::text, ''already_refunded''::text, ''unpaid''::text])))'
    then raise exception 'Unexpected Phase 12 refund reason constraint'; end if;
    execute pg_catalog.format('alter table shoppilot_ticket.refund_decisions drop constraint %I',state_check);
end;
$$;

alter table shoppilot_ticket.refund_decisions drop constraint refund_decisions_reason_check,
    add constraint refund_decisions_disposition_shape check (
        (disposition='internally_approved' and reason in ('within_limit','human_approved')
         and calculated_amount is not null and calculated_amount>0 and reserved_amount=calculated_amount)
        or (disposition='pending_review' and reason in ('above_limit','auto_approval_disabled')
         and calculated_amount is not null and calculated_amount>0 and reserved_amount=0)
        or (disposition='rejected'
         and reason in ('ineligible','zero_refundable','already_refunded','unpaid','human_rejected')
         and reserved_amount=0
         and (reason<>'human_rejected' or (calculated_amount is not null and calculated_amount>0)))
    );

-- ASCII whitespace normalization is identical in the API and SQL. The bound
-- counts Unicode code points after normalization; internal notes are private.
create function shoppilot_ticket.normalize_review_reason(value text) returns text
language sql immutable set search_path = '' as $$
    select pg_catalog.btrim(pg_catalog.regexp_replace($1,E'[ \\t\\n\\r\\f\\v]+',' ','g'));
$$;

create table shoppilot_ticket.escalation_decisions (
    id uuid primary key default pg_catalog.gen_random_uuid(),
    escalation_id uuid not null unique,
    ticket_id uuid not null,
    job_id uuid not null,
    escalation_type text not null,
    action text not null,
    outcome text not null,
    -- Historical subject, deliberately not a nullable live-profile reference.
    actor_id uuid not null,
    actor_role public.user_role not null check (actor_role='admin'),
    client_request_id uuid not null,
    expected_fingerprint text not null check (expected_fingerprint ~ '^[0-9a-f]{64}$'),
    applied_fingerprint text not null check (applied_fingerprint=expected_fingerprint),
    request_digest bytea not null check (pg_catalog.octet_length(request_digest)=32),
    outcome_digest bytea not null check (pg_catalog.octet_length(outcome_digest)=32),
    decision_reason text check (pg_catalog.char_length(decision_reason) between 3 and 500
        and decision_reason=shoppilot_ticket.normalize_review_reason(decision_reason)),
    refund_decision_id uuid,
    order_id uuid,
    currency text,
    calculated_amount shoppilot_ticket.usd_amount,
    settlement text,
    facts_revision integer,
    policy_id uuid,
    policy_version integer,
    prior_disposition text,
    prior_reason text,
    prior_reserved_amount shoppilot_ticket.usd_amount,
    disposition text,
    reason text,
    reserved_amount shoppilot_ticket.usd_amount,
    message_id uuid not null unique,
    decided_at timestamptz not null check (pg_catalog.isfinite(decided_at)),
    unique (actor_id,client_request_id),
    foreign key (escalation_id,ticket_id,job_id,escalation_type)
        references public.escalations(id,ticket_id,ticket_job_id,type) on delete restrict,
    foreign key (refund_decision_id,job_id)
        references shoppilot_ticket.refund_decisions(id,job_id) on delete restrict,
    foreign key (message_id,ticket_id) references public.ticket_messages(id,ticket_id) on delete restrict,
    check (
        (action='approve' and outcome='approved' and escalation_type='refund_decision')
        or (action='reject' and outcome='rejected' and decision_reason is not null
            and escalation_type in ('refund_decision','verify_facts','support_remedy'))
        or (action='acknowledge' and outcome='acknowledged' and escalation_type='fulfillment_review')
    ),
    check ((
        (escalation_type in ('verify_facts','support_remedy') and num_nonnulls(refund_decision_id,order_id,
            currency,calculated_amount,settlement,facts_revision,policy_id,policy_version,prior_disposition,
            prior_reason,prior_reserved_amount,disposition,reason,reserved_amount)=0)
        or (refund_decision_id is not null and order_id is not null and currency='USD'
            and calculated_amount>0 and settlement='not_settled' and facts_revision>0 and policy_version>0
            and policy_id is not null and (
                (escalation_type='refund_decision' and prior_disposition='pending_review'
                 and prior_reason in ('above_limit','auto_approval_disabled') and prior_reserved_amount=0
                 and ((action='approve' and disposition='internally_approved' and reason='human_approved'
                       and reserved_amount=calculated_amount)
                      or (action='reject' and disposition='rejected' and reason='human_rejected'
                          and reserved_amount=0)))
                or (escalation_type='fulfillment_review' and prior_disposition='internally_approved'
                    and prior_reason='within_limit' and prior_reserved_amount=calculated_amount
                    and disposition=prior_disposition and reason=prior_reason and reserved_amount=prior_reserved_amount)
            ))
    ) is true)
);
alter table shoppilot_ticket.escalation_decisions enable row level security;

-- The one-row table lock also covers the absent-row case and conflicts with
-- owner INSERT, UPDATE, DELETE and TRUNCATE. The row lock fails closed for
-- transactions holding a stale repeatable-read snapshot.
create function shoppilot_ticket.lock_synthetic_activation() returns void
language plpgsql security definer set search_path = '' as $$
begin
    lock table shoppilot_ticket.synthetic_activation in share mode;
    perform 1 from shoppilot_ticket.synthetic_activation where singleton for share;
end;
$$;

-- Same Phase 12 fence, with activation synchronized before any order lock.
create or replace function shoppilot_ticket.lock_scope(job uuid, token uuid, lock_order boolean default false)
returns public.tickets language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; owner_id uuid; linked uuid; target uuid; j shoppilot_ticket.jobs%rowtype;
begin
    select tk.id,tk.customer_id,tk.order_id into target,owner_id,linked
    from shoppilot_ticket.jobs q join public.tickets tk on tk.id=q.ticket_id
    where q.id=job and q.claim_token=token and q.status='running' and q.lease_expires_at>clock_timestamp();
    if not found then return null; end if;
    if not shoppilot_ticket.lock_customer(owner_id) then
        perform 1 from public.tickets where id=target and customer_id=owner_id for update;
        if found then
            update shoppilot_ticket.jobs set status='cancelled',failure_code='authorization_revoked',
                completed_at=clock_timestamp(),updated_at=clock_timestamp(),claimed_by=null,
                claim_token=null,lease_expires_at=null,attempt_started_at=null
                where id=job and ticket_id=target and status='running'
                  and claim_token=token and lease_expires_at>clock_timestamp();
            if found then
                perform shoppilot_ticket.job_audit('ticket_job.cancelled',job,target,'authorization_revoked');
            end if;
        end if;
        return null;
    end if;
    if lock_order and linked is not null then
        perform shoppilot_ticket.lock_synthetic_activation();
        perform 1 from public.orders o where o.id=linked and o.customer_id=owner_id for update;
        if not found then return null; end if;
    end if;
    select * into t from public.tickets where id=target and customer_id=owner_id
        and assigned_to_type='ai' and status in ('open','in_progress')
        and order_id is not distinct from linked for update;
    if not found then return null; end if;
    select * into j from shoppilot_ticket.jobs where id=job for update;
    if j.ticket_id is distinct from t.id or j.status is distinct from 'running'
       or j.claim_token is distinct from token or j.lease_expires_at <= clock_timestamp() then return null; end if;
    return t;
end;
$$;

alter function shoppilot_ticket.append_order_facts(uuid,jsonb) rename to append_order_facts_under_gate;
alter function shoppilot_ticket.publish_policy(jsonb) rename to publish_policy_under_gate;

create function shoppilot_ticket.append_order_facts(target uuid,payload jsonb) returns integer
language plpgsql security definer set search_path = '' as $$
begin
    perform shoppilot_ticket.lock_synthetic_activation();
    return shoppilot_ticket.append_order_facts_under_gate(target,payload);
end;
$$;

create function shoppilot_ticket.publish_policy(payload jsonb) returns uuid
language plpgsql security definer set search_path = '' as $$
begin
    perform shoppilot_ticket.lock_synthetic_activation();
    return shoppilot_ticket.publish_policy_under_gate(payload);
end;
$$;

alter function shoppilot_ticket.escalation_review_facts(uuid) rename to escalation_review_projection;

-- The digest input is private. PostgreSQL owns serialization (fixed array
-- positions, explicit nulls, and numeric(12,2) strings for reviewed money).
create function shoppilot_ticket.escalation_review_facts(target uuid) returns jsonb
language sql stable security definer set search_path = '' as $$
    select f.facts || pg_catalog.jsonb_build_object('fingerprint',
        pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(pg_catalog.jsonb_build_array(
            'phase13.v2',e.id,f.facts->'scope',e.type,e.status,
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
    left join public.orders o on o.id=t.order_id
    left join shoppilot_ticket.jobs j on j.id=e.ticket_job_id
    left join shoppilot_ticket.refund_decisions d on d.id=e.refund_decision_id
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
    where e.ticket_id is not null and e.status=p_status::public.escalation_status and (p_type is null or e.type=p_type);
    select coalesce(jsonb_agg(shoppilot_ticket.escalation_review_projection(page.id)
            - 'message' - 'ticket_subject' order by page.created_at desc,page.id),'[]'::jsonb)
    into items from (
        select id,created_at from public.escalations e
        where e.ticket_id is not null and e.status=p_status::public.escalation_status and (p_type is null or e.type=p_type)
        order by e.created_at desc,e.id limit p_limit offset p_offset
    ) page;
    return jsonb_build_object('total',total,'items',items);
end;
$$;

-- Actors are authenticated at the HTTP boundary. SQL checks their current
-- account and role; it does not establish JWT ownership of these UUIDs.
create function shoppilot_ticket.lock_review_identities(first_id uuid,second_id uuid) returns uuid[]
language plpgsql security definer set search_path = '' as $$
declare locked_accounts uuid[]; locked_profiles uuid[];
begin
    select array_agg(u.id) into locked_accounts from (
        select id from auth.users where id in (first_id,second_id) order by id for share
    ) u;
    select array_agg(p.id) into locked_profiles from (
        select id from public.profiles where id in (first_id,second_id) order by id for share
    ) p where p.id=any(locked_accounts);
    return coalesce(locked_profiles,array[]::uuid[]);
end;
$$;

create function shoppilot_ticket.review_identity_allowed(subject uuid,required_role public.user_role) returns boolean
language sql volatile set search_path = '' as $$
    select exists (
        select 1 from auth.users u join public.profiles p on p.id=u.id
        where u.id=$1 and u.deleted_at is null and (u.banned_until is null or u.banned_until<=clock_timestamp())
          and p.role=$2
    );
$$;

create function shoppilot_ticket.review_request_digest(
    actor uuid,target uuid,action text,fingerprint text,reason text
) returns bytea language sql immutable set search_path = '' as $$
    select sha256(convert_to(jsonb_build_array('phase13.request.v1',$1,$2,$3,$4,
        shoppilot_ticket.normalize_review_reason($5))::text,'UTF8'));
$$;

create function shoppilot_ticket.review_outcome_digest(r shoppilot_ticket.escalation_decisions)
returns bytea language sql stable set search_path = '' as $$
    select sha256(convert_to(((to_jsonb($1)-'decided_at'-'outcome_digest'-'request_digest')
        || jsonb_build_object('decided_at_epoch',extract(epoch from ($1).decided_at),
                              'request_digest',encode(($1).request_digest,'hex')))::text,'UTF8'));
$$;

create function shoppilot_ticket.check_escalation_receipt() returns trigger
language plpgsql set search_path = '' as $$
begin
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
create trigger escalation_receipt_insert before insert on shoppilot_ticket.escalation_decisions
    for each row execute function shoppilot_ticket.check_escalation_receipt();

create function shoppilot_ticket.review_receipt(r shoppilot_ticket.escalation_decisions,replayed boolean)
returns jsonb language plpgsql stable set search_path = '' as $$
begin
    if r.outcome_digest is distinct from shoppilot_ticket.review_outcome_digest(r) then
        raise exception 'Invalid escalation decision receipt';
    end if;
    return jsonb_build_object(
        'decision_id',r.id,'escalation_id',r.escalation_id,'action',r.action,
        'outcome',r.outcome,'status',r.outcome,'client_request_id',r.client_request_id,
        'fingerprint',r.applied_fingerprint,'replayed',replayed,'reason_present',r.decision_reason is not null,
        'decided_at',r.decided_at,'message',jsonb_build_object('id',r.message_id),
        'refund',case when r.refund_decision_id is not null then jsonb_build_object(
            'decision_id',r.refund_decision_id,'disposition',r.disposition,'reason',r.reason,
            'currency',r.currency,'calculated_amount',(r.calculated_amount::numeric(12,2))::text,
            'reserved_amount',(r.reserved_amount::numeric(12,2))::text,'settlement',r.settlement)
        end
    );
end;
$$;

create function shoppilot_ticket.admin_escalation_decision(
    actor uuid,target uuid,action text,fingerprint text,request_key uuid,reason text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare r shoppilot_ticket.escalation_decisions%rowtype;
begin
    if (actor=any(shoppilot_ticket.lock_review_identities(actor,null))) is not true
       or not shoppilot_ticket.review_identity_allowed(actor,'admin') then
        return jsonb_build_object('error','forbidden');
    end if;
    select * into r from shoppilot_ticket.escalation_decisions
    where actor_id=actor and client_request_id=request_key;
    if not found then return null; end if;
    if r.request_digest is distinct from shoppilot_ticket.review_request_digest(actor,target,action,fingerprint,reason) then
        return jsonb_build_object('error','idempotency_conflict');
    end if;
    return shoppilot_ticket.review_receipt(r,true);
end;
$$;

create function shoppilot_ticket.decide_escalation(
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
           or d.origin<>'synthetic' or d.currency<>'USD' or d.settlement<>'not_settled'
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

-- Owner-only groundwork. Permanent scope/generation changes can invalidate a
-- proposal; gate state, account availability and browser tokens cannot.
create function shoppilot_ticket.supersede_stale_escalation(target uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
    e public.escalations%rowtype; t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype;
    parent_ticket uuid; parent_job uuid; owner_id uuid; linked_order uuid;
begin
    select e0.ticket_id,e0.ticket_job_id,t0.customer_id,t0.order_id into parent_ticket,parent_job,owner_id,linked_order
    from public.escalations e0 join public.tickets t0 on t0.id=e0.ticket_id where e0.id=target;
    if not found then return jsonb_build_object('error','not_found'); end if;
    perform shoppilot_ticket.lock_review_identities(owner_id,null);
    if linked_order is not null then perform 1 from public.orders where id=linked_order for update; end if;
    select * into t from public.tickets where id=parent_ticket for update;
    select * into j from shoppilot_ticket.jobs where id=parent_job for update;
    select * into e from public.escalations where id=target for update;
    if e.id is null then return jsonb_build_object('error','not_found'); end if;
    if e.status<>'pending' then return jsonb_build_object('error','terminal'); end if;
    if (e.ticket_id,e.ticket_job_id) is distinct from (parent_ticket,parent_job)
       or t.id is null or (t.customer_id,t.order_id) is distinct from (owner_id,linked_order)
       or j.ticket_id is distinct from parent_ticket then return jsonb_build_object('error','scope_changed'); end if;
    if not (
        t.status<>'escalated' or t.assigned_to_type<>'ai'
        or j.status<>'succeeded' or j.outcome is distinct from 'escalated'
        or exists(select 1 from shoppilot_ticket.jobs q where q.ticket_id=t.id and q.generation>j.generation)
        or case when pg_input_is_valid(e.proposed_action->>'order_id','uuid') is true
            then (e.proposed_action->>'order_id')::uuid is distinct from t.order_id else false end
    ) then return jsonb_build_object('error','not_stale'); end if;
    update public.escalations set status='superseded',resolved_by=null,resolved_at=clock_timestamp()
    where id=e.id and status='pending';
    if not found then raise exception 'Escalation supersession state changed'; end if;
    insert into public.audit_logs(actor_type,action,resource,metadata)
    values('system','escalation.superseded','public.escalations',jsonb_build_object(
        'escalation_id',e.id,'ticket_id',t.id,'job_id',j.id,'reason','proposal_stale',
        'from_status','pending','to_status','superseded'));
    return jsonb_build_object('status','superseded');
end;
$$;

revoke all on shoppilot_ticket.escalation_decisions
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
revoke execute on function shoppilot_ticket.normalize_review_reason(text),
    shoppilot_ticket.lock_synthetic_activation(),
    shoppilot_ticket.append_order_facts(uuid,jsonb),shoppilot_ticket.publish_policy(jsonb),
    shoppilot_ticket.escalation_review_projection(uuid),shoppilot_ticket.escalation_review_facts(uuid),
    shoppilot_ticket.lock_review_identities(uuid,uuid),
    shoppilot_ticket.review_identity_allowed(uuid,public.user_role),
    shoppilot_ticket.review_request_digest(uuid,uuid,text,text,text),
    shoppilot_ticket.review_outcome_digest(shoppilot_ticket.escalation_decisions),
    shoppilot_ticket.check_escalation_receipt(),
    shoppilot_ticket.review_receipt(shoppilot_ticket.escalation_decisions,boolean),
    shoppilot_ticket.decide_escalation(uuid,uuid,text,text,uuid,text),
    shoppilot_ticket.admin_escalation_decision(uuid,uuid,text,text,uuid,text),
    shoppilot_ticket.supersede_stale_escalation(uuid)
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
grant execute on function shoppilot_ticket.escalation_review_facts(uuid),
    shoppilot_ticket.decide_escalation(uuid,uuid,text,text,uuid,text),
    shoppilot_ticket.admin_escalation_decision(uuid,uuid,text,text,uuid,text)
    to shoppilot_api;

commit;
