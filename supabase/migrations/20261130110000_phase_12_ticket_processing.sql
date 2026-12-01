begin;

do $$
begin
    if not exists (select 1 from pg_catalog.pg_roles where rolname = 'shoppilot_ticket_worker') then
        create role shoppilot_ticket_worker login noinherit nosuperuser nocreatedb
            nocreaterole noreplication nobypassrls;
    end if;
    if exists (
        select 1 from pg_catalog.pg_roles r
        where r.rolname = 'shoppilot_ticket_worker'
          and (not r.rolcanlogin or r.rolinherit or r.rolsuper or r.rolcreatedb
               or r.rolcreaterole or r.rolreplication or r.rolbypassrls
               or exists (select 1 from pg_catalog.pg_auth_members m where m.member = r.oid))
    ) then
        raise exception 'Invalid ticket worker role';
    end if;
    if 2 <> (select count(*) from information_schema.columns
             where table_schema = 'auth' and table_name = 'users'
               and column_name in ('deleted_at', 'banned_until')
               and data_type = 'timestamp with time zone') then
        raise exception 'Unsupported Supabase account-status schema';
    end if;
end;
$$;

create schema shoppilot_ticket authorization postgres;

-- TEMP is inherited from PUBLIC on the existing Supabase database. A
-- role-specific denial is not representable with a PostgreSQL ACL; enforce
-- the worker's DDL boundary without changing other roles' effective rights.
create function shoppilot_ticket.reject_worker_ddl() returns event_trigger
language plpgsql set search_path = '' as $$
begin
    if session_user='shoppilot_ticket_worker' then
        raise exception 'Ticket worker cannot run DDL' using errcode='42501';
    end if;
end;
$$;
create event trigger shoppilot_ticket_worker_no_ddl on ddl_command_start
    execute function shoppilot_ticket.reject_worker_ddl();

create table shoppilot_ticket.jobs (
    id uuid primary key default gen_random_uuid(),
    ticket_id uuid not null references public.tickets(id) on delete cascade,
    generation integer not null check (generation > 0),
    source text not null check (source in ('created','historical','reply','reopen','recovery')),
    predecessor_id uuid,
    clarification_round smallint not null default 0 check (clarification_round between 0 and 2),
    status text not null default 'queued' check (status in ('queued','running','succeeded','failed','cancelled')),
    attempt_count smallint not null default 0 check (attempt_count between 0 and 3),
    available_at timestamptz not null default clock_timestamp(),
    claimed_by uuid,
    claim_token uuid,
    lease_expires_at timestamptz,
    attempt_started_at timestamptz,
    started_at timestamptz,
    completed_at timestamptz,
    failure_code text check (failure_code in (
        'provider_rate_limit','provider_transport','provider_capacity','database_unavailable',
        'deadline_exceeded','evidence_changed','lease_expired','shutdown','authorization_revoked',
        'ticket_changed','internal_error'
    )),
    outcome text check (outcome in ('resolved','waiting_customer','escalated')),
    outcome_digest bytea,
    created_at timestamptz not null default clock_timestamp(),
    updated_at timestamptz not null default clock_timestamp(),
    unique (ticket_id, generation),
    unique (id, ticket_id),
    foreign key (predecessor_id, ticket_id) references shoppilot_ticket.jobs(id,ticket_id) on delete restrict,
    check ((source in ('reply','reopen','recovery')) = (predecessor_id is not null)),
    check ((attempt_count = 0) = (started_at is null)),
    check (
        (status = 'running' and claimed_by is not null and claim_token is not null
         and lease_expires_at is not null and attempt_started_at is not null and attempt_count > 0)
        or
        (status <> 'running' and claimed_by is null and claim_token is null
         and lease_expires_at is null and attempt_started_at is null)
    ),
    check ((status in ('succeeded','failed','cancelled')) = (completed_at is not null)),
    check (status not in ('failed','cancelled') or failure_code is not null),
    check (
        (status = 'succeeded' and outcome is not null and outcome_digest is not null
         and octet_length(outcome_digest) = 32 and failure_code is null)
        or (status <> 'succeeded' and outcome is null and outcome_digest is null)
    )
);
create unique index ticket_jobs_one_active on shoppilot_ticket.jobs(ticket_id)
    where status in ('queued','running');
create unique index ticket_jobs_one_successor on shoppilot_ticket.jobs(predecessor_id,source)
    where predecessor_id is not null;
create index ticket_jobs_due on shoppilot_ticket.jobs(available_at,created_at,id) where status = 'queued';
create index ticket_jobs_expired on shoppilot_ticket.jobs(lease_expires_at,id) where status = 'running';
create index ticket_jobs_retention on shoppilot_ticket.jobs(completed_at,id) where completed_at is not null;
alter table shoppilot_ticket.jobs enable row level security;

alter table public.tickets add column ai_scheduling_required boolean not null default false;

alter table public.ticket_messages
    add column ai_job_id uuid,
    add column clarification_kind text check (clarification_kind in ('details','order','refund_confirmation')),
    add column client_message_id uuid,
    add column in_reply_to_message_id uuid,
    add column reply_digest bytea,
    add column confirms_whole_refund boolean not null default false,
    add column confirmed_order_id uuid,
    add column citations jsonb,
    add constraint ticket_messages_id_ticket_key unique(id,ticket_id),
    add constraint ticket_messages_ai_job_fk foreign key (ai_job_id,ticket_id)
        references shoppilot_ticket.jobs(id,ticket_id) on delete restrict,
    add constraint ticket_messages_reply_target_fk foreign key (in_reply_to_message_id,ticket_id)
        references public.ticket_messages(id,ticket_id) on delete restrict,
    add constraint ticket_messages_ai_job_shape check (
        ai_job_id is null or (sender_type = 'ai' and sender_id is null and not is_internal
            and octet_length(content) <= 8192)
    ),
    add constraint ticket_messages_clarification_shape check
        (clarification_kind is null or ai_job_id is not null),
    add constraint ticket_messages_refund_binding_shape check
        (confirms_whole_refund = (confirmed_order_id is not null)),
    add constraint ticket_messages_reply_shape check (
        (client_message_id is null and in_reply_to_message_id is null
            and reply_digest is null and not confirms_whole_refund)
        or (client_message_id is not null and in_reply_to_message_id is not null
            and in_reply_to_message_id <> id and reply_digest is not null
            and octet_length(reply_digest) = 32 and sender_type = 'customer'
            and not is_internal and octet_length(content) between 1 and 3200)
    ),
    add constraint ticket_messages_citations_shape check (
        case when citations is null then true
             when ai_job_id is null or jsonb_typeof(citations) <> 'array' then false
             else jsonb_array_length(citations) between 1 and 4 and octet_length(citations::text) <= 8192 end
    );
create unique index ticket_messages_one_ai_result on public.ticket_messages(ai_job_id)
    where ai_job_id is not null;
create unique index ticket_messages_reply_key on public.ticket_messages(ticket_id,client_message_id)
    where client_message_id is not null;
create unique index ticket_messages_one_answer on public.ticket_messages(in_reply_to_message_id)
    where in_reply_to_message_id is not null;

alter table public.escalations
    alter column conversation_id drop not null,
    add column ticket_id uuid,
    add column ticket_job_id uuid,
    add constraint escalations_ticket_job_fk foreign key (ticket_job_id,ticket_id)
        references shoppilot_ticket.jobs(id,ticket_id) on delete restrict,
    add constraint escalations_scope_shape check (
        (conversation_id is not null and ticket_id is null and ticket_job_id is null)
        or (conversation_id is null and ticket_id is not null and ticket_job_id is not null
            and type in ('verify_facts','support_remedy','refund_decision','fulfillment_review'))
    );
create unique index escalations_one_per_job on public.escalations(ticket_job_id) where ticket_job_id is not null;
create index escalations_ticket_pending on public.escalations(ticket_id,created_at,id)
    where ticket_id is not null and status = 'pending';

alter table public.tool_runs
    drop constraint tool_runs_unscoped_confirmation_only,
    add column ticket_job_id uuid references shoppilot_ticket.jobs(id) on delete cascade,
    add column job_attempt smallint,
    add column job_ordinal smallint,
    add constraint tool_runs_execution_scope check (
        (ticket_job_id is null and job_attempt is null and job_ordinal is null
            and (conversation_id is not null or tool_name = 'create_ticket'))
        or (ticket_job_id is not null and conversation_id is null and tool_name <> 'create_ticket'
            and job_attempt is not null and job_attempt between 1 and 3
            and job_ordinal is not null and job_ordinal between 1 and 4)
    );
create unique index tool_runs_ticket_attempt_step on public.tool_runs(ticket_job_id,job_attempt,job_ordinal)
    where ticket_job_id is not null;
create index tool_runs_ticket_retention on public.tool_runs(created_at,id) where ticket_job_id is not null;

-- Lock order: Auth account, profile, owned order (if needed), ticket, job,
-- then evidence rows. Read IDs without locks first, and compare after locking.
-- A ticket trigger starts with its already-locked ticket and only locks jobs.
-- Queue-only claim/recovery never lock a parent after a job lock.
create function shoppilot_ticket.lock_customer(subject uuid) returns boolean
language plpgsql security definer set search_path = '' as $$
declare account_active boolean; role_name public.user_role;
begin
    select u.deleted_at is null and (u.banned_until is null or u.banned_until<=clock_timestamp())
        into account_active from auth.users u where u.id=subject for share;
    select p.role into role_name from public.profiles p where p.id=subject for share;
    return account_active is true and role_name is not distinct from 'customer';
end;
$$;

create function shoppilot_ticket.job_audit(event text, job uuid, ticket uuid, code text default null)
returns void language sql security definer set search_path = '' as $$
    insert into public.audit_logs(actor_type,action,resource,metadata)
    values ('system',event,'shoppilot_ticket.jobs',
        jsonb_strip_nulls(jsonb_build_object('job_id',job,'ticket_id',ticket,'code',code)));
$$;

create function shoppilot_ticket.guard_ticket_update() returns trigger
language plpgsql security definer set search_path = '' as $$
declare cancelled uuid;
begin
    if tg_op='DELETE' then
        if exists (select 1 from shoppilot_ticket.jobs j where j.ticket_id=old.id and j.status='succeeded') then
            raise exception 'Ticket has retained processing history'
                using errcode='23503', constraint='ticket_processing_retained_history';
        end if;
        return old;
    end if;
    if new.ai_scheduling_required is distinct from old.ai_scheduling_required then
        raise exception 'Ticket scheduling marker is immutable' using errcode='23514';
    end if;
    if new.customer_id is distinct from old.customer_id and exists (
        select 1 from shoppilot_ticket.jobs j where j.ticket_id = old.id
    ) then
        raise exception 'Ticket processing ownership is immutable'
            using errcode = '23514', constraint = 'ticket_processing_immutable_owner';
    end if;
    if (new.customer_id,new.order_id,new.subject,new.description,new.assigned_to_type,new.assigned_admin_id)
           is distinct from
       (old.customer_id,old.order_id,old.subject,old.description,old.assigned_to_type,old.assigned_admin_id)
       or (new.status <> old.status and new.status not in ('open','in_progress')) then
        for cancelled in
            update shoppilot_ticket.jobs j set status='cancelled', failure_code='ticket_changed',
                completed_at=clock_timestamp(), updated_at=clock_timestamp(), claimed_by=null,
                claim_token=null, lease_expires_at=null, attempt_started_at=null
            where j.ticket_id=old.id and j.status in ('queued','running') returning j.id
        loop
            perform shoppilot_ticket.job_audit('ticket_job.cancelled',cancelled,old.id,'ticket_changed');
        end loop;
    end if;
    return new;
end;
$$;
create trigger tickets_phase12_guard before update or delete on public.tickets
    for each row execute function shoppilot_ticket.guard_ticket_update();

-- Called before taking any Phase 11 profile/order locks on fresh writes.
create function shoppilot_ticket.authorize_creation(subject uuid, linked_order uuid) returns text
language plpgsql security definer set search_path = '' as $$
begin
    if not shoppilot_ticket.lock_customer(subject) then return 'role_denied'; end if;
    if linked_order is not null then
        perform 1 from public.orders o where o.id=linked_order and o.customer_id=subject for share;
        if not found then return 'resource_denied'; end if;
    end if;
    return 'allowed';
end;
$$;

create function shoppilot_ticket.enqueue_initial(subject uuid, target uuid) returns uuid
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; job uuid;
begin
    if not shoppilot_ticket.lock_customer(subject) then
        raise exception 'Ticket scheduling denied' using errcode='42501';
    end if;
    select * into t from public.tickets where id=target and customer_id=enqueue_initial.subject for update;
    if not found or t.status <> 'open' or t.assigned_to_type <> 'ai' then
        raise exception 'Ticket scheduling denied' using errcode='42501';
    end if;
    insert into shoppilot_ticket.jobs(ticket_id,generation,source)
        values(target,1,'created') returning id into job;
    return job;
end;
$$;

create function shoppilot_ticket.creation_scheduled(subject uuid, target uuid) returns boolean
language sql security definer set search_path = '' as $$
    select exists(select 1 from public.tickets t where t.id=$2 and t.customer_id=$1
        and (not t.ai_scheduling_required or exists (
            select 1 from shoppilot_ticket.jobs j where j.ticket_id=t.id and j.generation=1 and j.source='created'
        )));
$$;

create function shoppilot_ticket.require_initial_job() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
    if not shoppilot_ticket.creation_scheduled(new.customer_id,new.id) then
        raise exception 'Initial ticket job missing' using errcode='23514',
            constraint='tickets_initial_job_required';
    end if;
    return null;
end;
$$;
create constraint trigger tickets_require_initial_job after insert on public.tickets
    deferrable initially deferred for each row
    when (new.ai_scheduling_required and new.assigned_to_type='ai')
    execute function shoppilot_ticket.require_initial_job();

create function shoppilot_ticket.schedule_existing(
    target uuid, operation text, predecessor uuid, dry_run boolean default true
) returns text language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; prior shoppilot_ticket.jobs%rowtype; owner_id uuid; job uuid;
begin
    if operation is null or operation not in ('historical','reopen','recovery') or dry_run is null
       or (operation='historical') <> (predecessor is null) then return 'invalid'; end if;
    select customer_id into owner_id from public.tickets where id=target;
    if not found or not shoppilot_ticket.lock_customer(owner_id) then return 'ineligible'; end if;
    select * into t from public.tickets where id=target and customer_id=owner_id for update;
    if not found or t.assigned_to_type <> 'ai' or t.status not in ('open','in_progress') then
        return 'ineligible';
    end if;
    select * into prior from shoppilot_ticket.jobs where ticket_id=target order by generation desc limit 1;
    if prior.status in ('queued','running') then return 'already_active'; end if;
    if exists(select 1 from public.escalations e where e.ticket_id=target and e.status='pending') then
        return 'pending_review';
    end if;
    if operation='historical' and prior.id is not null then return 'already_enrolled'; end if;
    if operation <> 'historical' and prior.id is distinct from predecessor then return 'stale_predecessor'; end if;
    if operation='recovery' and (prior.status <> 'failed' or prior.source='recovery'
       or prior.failure_code not in ('provider_rate_limit','provider_transport','provider_capacity',
           'database_unavailable','deadline_exceeded','evidence_changed','lease_expired','shutdown')) then
        return 'ineligible';
    end if;
    if operation='reopen' and (t.status <> 'open' or prior.outcome is distinct from 'resolved'
       or not exists (
           select 1 from public.audit_logs a where a.action='ticket.updated' and a.actor_type='admin'
             and a.created_at > prior.completed_at
             and a.metadata @> jsonb_build_object('ticket_id',target,'previous_status','resolved','new_status','open')
       )) then return 'ineligible'; end if;
    if dry_run then return 'eligible'; end if;
    insert into shoppilot_ticket.jobs(ticket_id,generation,source,predecessor_id,clarification_round)
        values(target,coalesce(prior.generation,0)+1,operation,predecessor,
            case when operation='recovery' then prior.clarification_round else 0 end)
        returning id into job;
    perform shoppilot_ticket.job_audit('ticket_job.queued',job,target,operation);
    return 'scheduled';
end;
$$;

create function shoppilot_ticket.claim(worker uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare j shoppilot_ticket.jobs%rowtype; now_at timestamptz;
begin
    if worker is null then return null; end if;
    select * into j from shoppilot_ticket.jobs q
    where q.status='queued' and q.available_at <= clock_timestamp() and q.attempt_count < 3
      and (q.started_at is null or clock_timestamp() < q.started_at + interval '15 minutes')
    order by q.available_at,q.created_at,q.id limit 1 for update skip locked;
    if not found then return null; end if;
    now_at := clock_timestamp();
    if j.started_at is not null and now_at >= j.started_at + interval '15 minutes' then return null; end if;
    update shoppilot_ticket.jobs set status='running',attempt_count=attempt_count+1,
        claimed_by=worker,claim_token=gen_random_uuid(),attempt_started_at=now_at,
        lease_expires_at=least(now_at+interval '20 seconds',coalesce(started_at,now_at)+interval '15 minutes'),
        started_at=coalesce(started_at,now_at),updated_at=now_at
        where id=j.id returning * into j;
    perform shoppilot_ticket.job_audit('ticket_job.claimed',j.id,j.ticket_id);
    return jsonb_build_object('id',j.id,'token',j.claim_token,'attempt',j.attempt_count,
        'queue_milliseconds',greatest(0,least(86400000,extract(epoch from now_at-j.available_at)*1000))::integer);
end;
$$;

-- Security-critical worker operations call this themselves. The order ID is
-- discovered from the ticket, never accepted from a tool or model.
create function shoppilot_ticket.lock_scope(job uuid, token uuid, lock_order boolean default false)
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

create function shoppilot_ticket.start(job uuid, token uuid) returns boolean
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype;
begin
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null then return false; end if;
    if t.status='open' then
        update public.tickets set status='in_progress' where id=t.id;
        insert into public.audit_logs(actor_type,action,resource,metadata)
            values('ai','ticket.updated','public.tickets',
                jsonb_build_object('ticket_id',t.id,'job_id',job,'previous_status','open','new_status','in_progress'));
    end if;
    return true;
end;
$$;

create function shoppilot_ticket.heartbeat(job uuid, token uuid) returns boolean
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; now_at timestamptz;
begin
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null then return false; end if;
    now_at := clock_timestamp();
    update shoppilot_ticket.jobs
        set lease_expires_at=least(now_at+interval '20 seconds',attempt_started_at+interval '50 seconds',
                                   started_at+interval '15 minutes'),
            updated_at=now_at
        where id=job and claim_token=token and lease_expires_at>now_at
          and attempt_started_at+interval '50 seconds'>now_at;
    return found;
end;
$$;

-- Called only with the job row locked. A caller uncertain about COMMIT never
-- uses this helper; the committed row or expiry decides what happens.
create function shoppilot_ticket.end_attempt(job uuid, code text, delay_seconds integer) returns void
language plpgsql security definer set search_path = '' as $$
declare j shoppilot_ticket.jobs%rowtype; now_at timestamptz := clock_timestamp(); retry boolean;
begin
    select * into strict j from shoppilot_ticket.jobs where id=job;
    retry := delay_seconds is not null and j.attempt_count < 3
        and now_at+make_interval(secs=>delay_seconds) < j.started_at+interval '15 minutes';
    update shoppilot_ticket.jobs set
        status=case when retry then 'queued' else 'failed' end,
        available_at=case when retry then now_at+make_interval(secs=>delay_seconds) else available_at end,
        failure_code=code, updated_at=now_at, completed_at=case when retry then null else now_at end,
        claim_token=null, claimed_by=null, lease_expires_at=null, attempt_started_at=null
        where id=job;
    perform shoppilot_ticket.job_audit(case when retry then 'ticket_job.retried' else 'ticket_job.failed' end,
        j.id,j.ticket_id,code);
end;
$$;

create function shoppilot_ticket.release_job(job uuid, token uuid, code text, delay_seconds integer) returns boolean
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype;
begin
    if code is null or code not in ('provider_rate_limit','provider_transport','provider_capacity',
        'database_unavailable','deadline_exceeded','evidence_changed','shutdown','internal_error')
       or (delay_seconds is not null and delay_seconds not between 1 and 900)
       or (code='internal_error' and delay_seconds is not null) then return false; end if;
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null or not exists(
        select 1 from shoppilot_ticket.jobs where id=job and lease_expires_at>clock_timestamp()
    ) then return false; end if;
    perform shoppilot_ticket.end_attempt(job,code,delay_seconds);
    return true;
end;
$$;

create function shoppilot_ticket.recover_expired(batch smallint) returns integer
language plpgsql security definer set search_path = '' as $$
declare j shoppilot_ticket.jobs%rowtype; recovered integer := 0;
begin
    if batch is null or batch not between 1 and 25 then return 0; end if;
    for j in select * from shoppilot_ticket.jobs
        where (status='running' and lease_expires_at<=clock_timestamp())
           or (status='queued' and started_at+interval '15 minutes'<=clock_timestamp())
        order by coalesce(lease_expires_at,available_at),id limit batch for update skip locked
    loop
        if j.status='running' then
            perform shoppilot_ticket.job_audit('ticket_job.expired',j.id,j.ticket_id,'lease_expired');
        end if;
        perform shoppilot_ticket.end_attempt(j.id,coalesce(
            case when j.status='running' then 'lease_expired' else j.failure_code end,'deadline_exceeded'),
            case when j.status='running' then
                (case when j.attempt_count=1 then 10 else 20 end) + floor(random()*3)::integer
            else null end);
        recovered := recovered+1;
    end loop;
    return recovered;
end;
$$;

create function shoppilot_ticket.load_context(job uuid, token uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; reply public.ticket_messages%rowtype;
    reply_kind text; question_key text; reviewed_knowledge boolean;
begin
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null or t.status <> 'in_progress' then return null; end if;
    select * into strict j from shoppilot_ticket.jobs where id=job;
    if j.source='reply' then
        select r.* into reply from public.ticket_messages r
        join public.ticket_messages m on m.id=r.in_reply_to_message_id and m.ticket_id=r.ticket_id
        where m.ai_job_id=j.predecessor_id and r.ticket_id=t.id and r.sender_type='customer'
          and r.sender_id=t.customer_id and not r.is_internal for share of r,m;
        if not found then return null; end if;
        select clarification_kind into reply_kind from public.ticket_messages where id=reply.in_reply_to_message_id;
    end if;
    question_key := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
    reviewed_knowledge := (t.description is null or shoppilot_ticket.ticket_question(t.subject) in (
        'question','policy question','support question',question_key
    )) and exists(select 1 from shoppilot_ticket.knowledge_answers a where a.question=question_key);
    return jsonb_build_object('ticket_id',t.id,'customer_id',t.customer_id,'order_id',t.order_id,
        'generation',j.generation,'subject',t.subject,'description',t.description,
        'round',j.clarification_round,'reply',reply.content,'reply_kind',reply_kind,
        'reviewed_knowledge',reviewed_knowledge);
end;
$$;

create function shoppilot_ticket.read_linked_order(job uuid, token uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; result jsonb;
begin
    t := shoppilot_ticket.lock_scope(job,token,true);
    if t.id is null or t.order_id is null then return null; end if;
    select jsonb_build_object('id',o.id,'status',o.status)
        into result from public.orders o where o.id=t.order_id and o.customer_id=t.customer_id;
    return result;
end;
$$;

create function shoppilot_ticket.search_product(job uuid, token uuid, term text) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype;
begin
    if term is null or octet_length(term) not between 1 and 200 then return null; end if;
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null then return null; end if;
    return (select coalesce(jsonb_agg(to_jsonb(p) order by p.id),'[]'::jsonb) from (
        select id,left(name,200) as name,left(sku,80) as sku,stock
        from public.products where lower(sku)=lower(term) or lower(name)=lower(term) order by id limit 2
    ) p);
end;
$$;

-- Each entry is published by the deployment owner from a reviewed artifact.
-- Replacing or hiding a document cannot turn its new contents into an answer.
create table shoppilot_ticket.knowledge_answers (
    id uuid primary key default gen_random_uuid(),
    question text not null check (octet_length(question) between 1 and 320),
    document_id uuid not null,
    document_version integer not null check (document_version > 0),
    chunk_id uuid not null,
    chunk_digest bytea not null check (octet_length(chunk_digest)=32),
    quote text not null check (octet_length(quote) between 1 and 320),
    answer text not null check (octet_length(answer) between 1 and 2048),
    approval_ref text not null check (octet_length(approval_ref) between 1 and 200),
    unique(question,chunk_id)
);
alter table shoppilot_ticket.knowledge_answers enable row level security;

create function shoppilot_ticket.ticket_question(value text) returns text
language sql immutable set search_path = '' as $$
    select lower(btrim(regexp_replace(btrim(coalesce($1,'')), '[[:space:]]+', ' ', 'g'), ' ?.!'));
$$;

create function shoppilot_ticket.retrieve_public(
    job uuid, token uuid, vector_text text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; question_key text; source_count integer; query_vector extensions.vector;
begin
    if vector_text is null or octet_length(vector_text) not between 1 and 24576 then return null; end if;
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null then return null; end if;
    query_vector := vector_text::extensions.vector;
    if extensions.vector_dims(query_vector) <> 768 then return null; end if;
    question_key := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
    -- Only approved, exact-question evidence can participate in this path.
    -- An unrelated title or multiple applicable contracts abstain.
    if t.description is not null and shoppilot_ticket.ticket_question(t.subject) not in (
        'question','policy question','support question',question_key
    ) then return '[]'::jsonb; end if;
    select count(*) into source_count from shoppilot_ticket.knowledge_answers where question=question_key;
    if source_count <> 1 then return '[]'::jsonb; end if;
    return (
        select coalesce(jsonb_agg(jsonb_build_object('id',a.id,'document_id',d.id,'chunk_id',c.id,
            'document_title',left(d.title,200),'quote',a.quote)), '[]'::jsonb)
        from shoppilot_ticket.knowledge_answers a
        join public.documents d on d.id=a.document_id and d.version=a.document_version
        join public.document_chunks c on c.id=a.chunk_id and c.document_id=d.id
        where a.question=question_key and d.status='ready' and d.visibility='public'
            and sha256(convert_to(c.content,'UTF8'))=a.chunk_digest and strpos(c.content,a.quote)>0
            and (c.embedding operator(extensions.<=>) query_vector) >= 0
            and (c.embedding operator(extensions.<=>) query_vector) < 1.0
    );
end;
$$;

create function shoppilot_ticket.record_ticket_tool(
    job uuid, token uuid, ordinal smallint, tool text, result_code text,
    elapsed_ms integer, record_count smallint, truncated boolean
) returns boolean language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; current_attempt smallint; ok boolean;
begin
    if ordinal is null or ordinal not between 1 and 4 or tool is null or tool not in (
        'get_order','search_products','retrieve_public','load_financial_facts','check_return_policy','calculate_refund'
    ) or result_code is null or result_code not in ('ok','empty','incomplete','denied','unavailable','timeout')
       or elapsed_ms is null or elapsed_ms not between 0 and 40000 or record_count is null
       or record_count not between 0 and 21 or truncated is null then return false; end if;
    t := shoppilot_ticket.lock_scope(job,token);
    if t.id is null then return false; end if;
    select attempt_count into strict current_attempt from shoppilot_ticket.jobs where id=job;
    ok := result_code in ('ok','empty','incomplete');
    insert into public.tool_runs(ticket_job_id,job_attempt,job_ordinal,tool_name,result,status,
        latency_ms,error_message,completed_at)
    values(job,current_attempt,ordinal,tool,
        jsonb_build_object('outcome',result_code,'row_count',record_count,'truncated',truncated),
        case when ok then 'success'::public.tool_run_status else 'failed'::public.tool_run_status end,
        elapsed_ms,case when not ok then result_code end,clock_timestamp())
    on conflict (ticket_job_id,job_attempt,job_ordinal) where ticket_job_id is not null do nothing;
    return found;
end;
$$;

create function shoppilot_ticket.processing_status(subject uuid,target uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; m public.ticket_messages%rowtype;
begin
    if not shoppilot_ticket.lock_customer(subject) then return jsonb_build_object('error','forbidden'); end if;
    select * into t from public.tickets tk where tk.id=target and tk.customer_id=processing_status.subject for share;
    if not found then return jsonb_build_object('error','not_found'); end if;
    select * into j from shoppilot_ticket.jobs where ticket_id=target order by generation desc limit 1;
    if j.outcome='waiting_customer' and t.status='waiting_customer' and t.assigned_to_type='ai' then
        select * into m from public.ticket_messages where ai_job_id=j.id and not is_internal;
    end if;
    return jsonb_build_object(
        'state',case
            when t.assigned_to_type<>'ai' or t.status not in ('open','in_progress') then 'idle'
            when j.status='running' and j.lease_expires_at>clock_timestamp() then 'processing'
            when j.status in ('queued','running') then 'queued'
            when j.status in ('failed','cancelled') then 'paused'
            else 'idle' end,
        'clarification_id',m.id,'reply_kind',m.clarification_kind);
end;
$$;

create function shoppilot_ticket.submit_reply(
    subject uuid,target uuid,client_key uuid,clarification uuid,body text,selected_order uuid,confirm_refund boolean
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; m public.ticket_messages%rowtype;
    checksum bytea; reply_id uuid; successor uuid; selected_owned boolean;
begin
    if not shoppilot_ticket.lock_customer(subject) then return jsonb_build_object('error','forbidden'); end if;
    body := regexp_replace(body,'^[[:space:]]+|[[:space:]]+$','','g');
    if client_key is null or clarification is null or body is null or octet_length(body) not between 1 and 3200
       or confirm_refund is null then return jsonb_build_object('error','invalid'); end if;
    checksum := sha256(convert_to(jsonb_build_array(clarification,body,selected_order,confirm_refund)::text,'UTF8'));
    -- Acquire the optional order lock before locking the ticket. A committed
    -- replay remains valid after later order removal or state changes.
    if selected_order is not null then
        perform 1 from public.orders o where o.id=selected_order and o.customer_id=submit_reply.subject for share;
        selected_owned := found;
    end if;
    select * into t from public.tickets tk where tk.id=target and tk.customer_id=submit_reply.subject for update;
    if not found then return jsonb_build_object('error','not_found'); end if;
    select * into m from public.ticket_messages where ticket_id=target and client_message_id=client_key;
    if found then
        if m.reply_digest is distinct from checksum or m.is_internal
           or m.sender_id is distinct from subject then return jsonb_build_object('error','conflict'); end if;
        return to_jsonb(m);
    end if;
    if t.status<>'waiting_customer' or t.assigned_to_type<>'ai' then return jsonb_build_object('error','conflict'); end if;
    select * into j from shoppilot_ticket.jobs where ticket_id=target order by generation desc limit 1 for update;
    if j.outcome is distinct from 'waiting_customer' or j.clarification_round>=2 then
        return jsonb_build_object('error','conflict');
    end if;
    select * into m from public.ticket_messages where id=clarification and ticket_id=target
        and ai_job_id=j.id and clarification_kind is not null and not is_internal for share;
    if not found then return jsonb_build_object('error','conflict'); end if;
    if m.clarification_kind='order' and selected_order is null then return jsonb_build_object('error','invalid'); end if;
    if selected_order is not null and (m.clarification_kind<>'order' or t.order_id is not null
        or not selected_owned
    ) then return jsonb_build_object('error','not_found'); end if;
    if confirm_refund and (m.clarification_kind<>'refund_confirmation' or t.order_id is null
        or shoppilot_ticket.ticket_question(body)<>'i confirm the full-order refund request'
    ) then return jsonb_build_object('error','invalid'); end if;
    insert into public.ticket_messages(ticket_id,sender_type,sender_id,content,client_message_id,
        in_reply_to_message_id,reply_digest,confirms_whole_refund,confirmed_order_id)
        values(target,'customer',subject,body,client_key,clarification,checksum,confirm_refund,
            case when confirm_refund then t.order_id end)
        returning * into m;
    reply_id := m.id;
    update public.tickets set order_id=coalesce(t.order_id,selected_order),status='open' where id=target;
    insert into shoppilot_ticket.jobs(ticket_id,generation,source,predecessor_id,clarification_round)
        values(target,j.generation+1,'reply',j.id,j.clarification_round+1) returning id into successor;
    insert into public.audit_logs(actor_id,actor_type,action,resource,metadata)
        values(subject,'customer','ticket.customer_replied','public.tickets',jsonb_build_object(
            'ticket_id',target,'reply_id',reply_id,'clarification_id',clarification,'job_id',successor,
            'previous_status','waiting_customer','new_status','open'));
    return to_jsonb(m);
end;
$$;

-- Migration 23 replaces this owner-only hook. The transaction and its fence
-- remain the same when the financial slice is absent.
create function shoppilot_ticket.financial_outcome(
    t public.tickets,j shoppilot_ticket.jobs,route text,evidence jsonb
) returns jsonb language sql security definer set search_path = '' as $$ select null::jsonb; $$;

create function shoppilot_ticket.complete(job uuid,token uuid,candidate jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; a record; item record; order_status text;
    route text; evidence jsonb; normalized_question text; title text; term text; outcome jsonb; reply_id uuid;
    escalation_id uuid; disposition public.ticket_status; digest bytea; result jsonb; audit_metadata jsonb;
    clarified text;
begin
    if candidate is null or jsonb_typeof(candidate)<>'object' or octet_length(candidate::text)>4096
       or candidate-'route'-'evidence'<>'{}'::jsonb then return jsonb_build_object('error','invalid'); end if;
    route := candidate->>'route';
    evidence := candidate->'evidence';
    if route is null or route not in ('knowledge','product','order','return_inquiry','refund_inquiry',
        'refund_request','damaged','missing','ambiguous','mixed','unsupported') then
        return jsonb_build_object('error','invalid');
    end if;
    t := shoppilot_ticket.lock_scope(job,token,route in ('order','return_inquiry','refund_inquiry','refund_request'));
    if t.id is null or t.status<>'in_progress' then return null; end if;
    select * into strict j from shoppilot_ticket.jobs where id=job;
    normalized_question := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
    title := shoppilot_ticket.ticket_question(t.subject);
    if j.source='reply' and route in ('order','product','knowledge') then
        select r.content into clarified from public.ticket_messages r
        join public.ticket_messages m on m.id=r.in_reply_to_message_id and m.ticket_id=r.ticket_id
        where m.ai_job_id=j.predecessor_id and m.clarification_kind='details'
          and r.sender_id=t.customer_id and r.sender_type='customer' and not r.is_internal
          and not m.is_internal for share of r,m;
        if found then
            normalized_question := shoppilot_ticket.ticket_question(clarified);
            title := normalized_question;
        end if;
    end if;
    if t.description is null or title in (normalized_question,'question','support question') or (case route
        when 'order' then title='order status'
        when 'product' then title='product question'
        when 'knowledge' then title='policy question'
        when 'return_inquiry' then title in ('return inquiry','return eligibility')
        when 'refund_inquiry' then title='refund inquiry'
        when 'refund_request' then title in ('refund request','full refund')
        else false end) then
        if route='order' and normalized_question ~ '^(order status|what is (the )?status of (my|the|this) (linked )?order|where is my order|has my order been (shipped|delivered))$' then
            if t.order_id is null then
                outcome := jsonb_build_object('state','waiting_customer','kind','order','text',
                    'Please select the order you want me to check.');
            else
                select status::text into order_status from public.orders where id=t.order_id;
                if evidence is distinct from jsonb_build_object('id',t.order_id,'status',order_status) then
                    return jsonb_build_object('error','evidence_changed');
                end if;
                outcome := jsonb_build_object('state','resolved','text','Your linked order status is: '||order_status||'.');
            end if;
        elsif route='product' and normalized_question ~ '^is (.+) in stock$' then
            term := substring(normalized_question from '^is (.+) in stock$');
            lock table public.products in share mode;
            select p.id,p.name,p.stock into item from public.products p
                where lower(p.sku)=term or lower(p.name)=term order by p.id limit 1 for share;
            if found and (select count(*) from public.products p where lower(p.sku)=term or lower(p.name)=term)=1 then
                if evidence->>'id' is distinct from item.id::text
                   or evidence->'stock' is distinct from to_jsonb(item.stock) then
                    return jsonb_build_object('error','evidence_changed');
                end if;
                outcome := jsonb_build_object('state','resolved','text',
                    left(item.name,200)||case when item.stock>0 then ' is currently in stock.' else ' is currently out of stock.' end);
            end if;
        elsif route='knowledge' then
            select k.answer,k.id,d.id as document_id,c.id as chunk_id,left(d.title,200) as document_title
                into a from shoppilot_ticket.knowledge_answers k
                join public.documents d on d.id=k.document_id and d.version=k.document_version
                join public.document_chunks c on c.id=k.chunk_id and c.document_id=d.id
                where k.question=normalized_question and d.status='ready' and d.visibility='public'
                  and k.id::text=evidence->>'id'
                  and sha256(convert_to(c.content,'UTF8'))=k.chunk_digest and strpos(c.content,k.quote)>0
                  and (select count(*) from shoppilot_ticket.knowledge_answers k2 where k2.question=normalized_question)=1
                for share of k,d,c;
            if found then
                outcome := jsonb_build_object('state','resolved','text',a.answer,'citations',
                    jsonb_build_array(jsonb_build_object('document_id',a.document_id,'chunk_id',a.chunk_id,
                        'document_title',a.document_title)));
            end if;
        elsif route in ('return_inquiry','refund_inquiry','refund_request') then
            outcome := shoppilot_ticket.financial_outcome(t,j,route,evidence);
        end if;
    end if;
    if outcome ? 'error' then return outcome; end if;
    if outcome is null then
        outcome := case when route in ('ambiguous','mixed') and j.clarification_round<2 then
            jsonb_build_object('state','waiting_customer','kind','details','text',
                'Please clarify the single question or action you need help with.')
        else jsonb_build_object('state','escalated','review',
            case when route in ('damaged','missing','unsupported') then 'support_remedy' else 'verify_facts' end,
            'reason','unsupported_or_incomplete','text','This issue needs further review. It has not been resolved.') end;
    end if;
    if outcome->>'state'='waiting_customer' and j.clarification_round>=2 then
        outcome := jsonb_build_object('state','escalated','review','verify_facts','reason','clarification_limit',
            'text','This issue needs further review. It has not been resolved.');
    end if;
    if not exists(select 1 from shoppilot_ticket.jobs where id=job and claim_token=token and status='running'
                  and lease_expires_at>clock_timestamp()) then
        -- The finance hook may have written within this transaction.
        raise exception 'Ticket claim expired' using errcode='40001';
    end if;
    disposition := (outcome->>'state')::public.ticket_status;
    insert into public.ticket_messages(ticket_id,sender_type,content,ai_job_id,clarification_kind,citations)
        values(t.id,'ai',outcome->>'text',job,outcome->>'kind',outcome->'citations') returning id into reply_id;
    if disposition='escalated' then
        insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action)
            values(t.id,job,outcome->>'review',
                jsonb_strip_nulls(jsonb_build_object('reason',outcome->>'reason','order_id',t.order_id,
                    'required_decision',outcome->>'review'))) returning id into escalation_id;
        insert into public.audit_logs(actor_type,action,resource,metadata)
            values('ai','ticket.escalated','public.escalations',jsonb_build_object('ticket_id',t.id,'job_id',job,
                'escalation_id',escalation_id,'reason',outcome->>'reason'));
    end if;
    result := jsonb_build_object('job_id',job,'attempt',j.attempt_count,'status',disposition,
        'message_id',reply_id,'escalation_id',escalation_id,'refund_decision_id',outcome->>'decision_id');
    digest := sha256(convert_to((result||jsonb_build_object('text',outcome->>'text','citations',outcome->'citations'))::text,'UTF8'));
    update shoppilot_ticket.jobs set status='succeeded',outcome=disposition::text,outcome_digest=digest,
        completed_at=clock_timestamp(),updated_at=clock_timestamp(),failure_code=null,claim_token=null,
        claimed_by=null,lease_expires_at=null,attempt_started_at=null where id=job;
    update public.tickets set status=disposition where id=t.id;
    audit_metadata := jsonb_build_object('ticket_id',t.id,'job_id',job,'message_id',reply_id,
        'previous_status','in_progress','new_status',disposition);
    insert into public.audit_logs(actor_type,action,resource,metadata)
        values('ai','ticket.ai_outcome','public.tickets',audit_metadata);
    return result||jsonb_build_object('digest',encode(digest,'hex'));
end;
$$;

create function shoppilot_ticket.receipt_refund_id(job uuid) returns text
language sql security definer set search_path = '' as $$ select null::text; $$;

create function shoppilot_ticket.receipt(job uuid,attempt smallint,checksum bytea) returns boolean
language sql security definer set search_path = '' as $$
    select exists(
        select 1 from shoppilot_ticket.jobs j
        join public.ticket_messages m on m.ai_job_id=j.id and m.ticket_id=j.ticket_id
            and m.sender_type='ai' and not m.is_internal
        left join public.escalations e on e.ticket_job_id=j.id and e.ticket_id=j.ticket_id
        where j.id=$1 and j.attempt_count=$2 and j.outcome_digest=$3 and j.status='succeeded'
          and (j.outcome='escalated')=(e.id is not null)
          and $3=sha256(convert_to(jsonb_build_object('job_id',j.id,'attempt',j.attempt_count,
              'status',j.outcome,'message_id',m.id,'escalation_id',e.id,
              'refund_decision_id',shoppilot_ticket.receipt_refund_id(j.id),'text',m.content,
              'citations',m.citations)::text,'UTF8'))
    );
$$;

create function shoppilot_ticket.prune_operations(batch smallint) returns integer
language plpgsql security definer set search_path = '' as $$
declare deleted_jobs integer; deleted_tools integer;
begin
    if batch is null or batch not between 1 and 100 then return 0; end if;
    delete from public.tool_runs where id in (
        select id from public.tool_runs where ticket_job_id is not null
          and created_at<clock_timestamp()-interval '30 days' order by created_at,id limit batch
          for update skip locked
    );
    get diagnostics deleted_tools=row_count;
    delete from shoppilot_ticket.jobs where id in (
        select j.id from shoppilot_ticket.jobs j
        where j.status in ('failed','cancelled') and j.completed_at<clock_timestamp()-interval '90 days'
          and exists(select 1 from shoppilot_ticket.jobs later
              where later.ticket_id=j.ticket_id and later.generation>j.generation)
          and not exists(select 1 from shoppilot_ticket.jobs child where child.predecessor_id=j.id)
          and not exists(select 1 from public.ticket_messages m where m.ai_job_id=j.id)
          and not exists(select 1 from public.escalations e where e.ticket_job_id=j.id)
        order by j.completed_at,j.id limit batch for update of j skip locked
    );
    get diagnostics deleted_jobs=row_count;
    return deleted_jobs+deleted_tools;
end;
$$;

revoke all on schema shoppilot_ticket from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
revoke all on all tables in schema shoppilot_ticket
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
revoke execute on all functions in schema shoppilot_ticket
    from public,anon,authenticated,service_role,shoppilot_api,shoppilot_ticket_worker;
grant usage on schema shoppilot_ticket to shoppilot_api,shoppilot_ticket_worker;
grant execute on function shoppilot_ticket.authorize_creation(uuid,uuid),
    shoppilot_ticket.enqueue_initial(uuid,uuid),shoppilot_ticket.creation_scheduled(uuid,uuid),
    shoppilot_ticket.processing_status(uuid,uuid),
    shoppilot_ticket.submit_reply(uuid,uuid,uuid,uuid,text,uuid,boolean) to shoppilot_api;
grant execute on function shoppilot_ticket.claim(uuid),shoppilot_ticket.start(uuid,uuid),
    shoppilot_ticket.heartbeat(uuid,uuid),shoppilot_ticket.release_job(uuid,uuid,text,integer),
    shoppilot_ticket.recover_expired(smallint),shoppilot_ticket.load_context(uuid,uuid),
    shoppilot_ticket.read_linked_order(uuid,uuid),shoppilot_ticket.search_product(uuid,uuid,text),
    shoppilot_ticket.retrieve_public(uuid,uuid,text),
    shoppilot_ticket.complete(uuid,uuid,jsonb),shoppilot_ticket.receipt(uuid,smallint,bytea),
    shoppilot_ticket.record_ticket_tool(uuid,uuid,smallint,text,text,integer,smallint,boolean)
    to shoppilot_ticket_worker;

commit;
