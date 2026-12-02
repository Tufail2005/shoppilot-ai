begin;

alter function shoppilot_ticket.complete(uuid,uuid,jsonb) rename to complete_fenced;

revoke execute on function shoppilot_ticket.complete_fenced(uuid,uuid,jsonb)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;

create function shoppilot_ticket.complete(job uuid,token uuid,candidate jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; context jsonb; question text; route text; source text;
begin
    route := candidate->>'route';
    if route in ('order','product','knowledge') and jsonb_typeof(candidate) = 'object'
       and octet_length(candidate::text) <= 4096 and candidate-'route'-'evidence' = '{}'::jsonb then
        -- Match the existing lock order before load_context acquires ticket/message locks.
        t := shoppilot_ticket.lock_scope(job,token,route='order');
        if t.id is null or t.status <> 'in_progress' then return null; end if;
        select j.source into strict source from shoppilot_ticket.jobs j where j.id=job;
        question := shoppilot_ticket.ticket_question(coalesce(t.description,t.subject));
        if source = 'reply' or (source = 'return_to_ai' and route = 'order') then
            context := shoppilot_ticket.load_context(job,token);
            if context is null then return jsonb_build_object('error','evidence_changed'); end if;
            if context->>'reply_kind' = 'details' then
                question := shoppilot_ticket.ticket_question(context->>'reply');
                -- An answer to one follow-up doesn't establish that the customer
                -- withdrew any other request in the original ticket.
                if source = 'reply' and (
                    shoppilot_ticket.ticket_question(t.subject) not in ('question','support question',question)
                    or shoppilot_ticket.ticket_question(coalesce(t.description,t.subject))
                        not in ('question','support question',question)
                ) then
                    candidate := jsonb_build_object('route','unsupported');
                end if;
            end if;
        end if;
        -- A status enum cannot prove location, arrival time, or a historical shipment event.
        if route = 'order' and question !~ '^(order status|what is (the )?status of (my|the|this) (linked )?order)$' then
            candidate := jsonb_build_object('route','unsupported');
        end if;
    end if;
    return shoppilot_ticket.complete_fenced(job,token,candidate);
end;
$$;

revoke execute on function shoppilot_ticket.complete(uuid,uuid,jsonb)
    from public, anon, authenticated, service_role, shoppilot_api;
grant execute on function shoppilot_ticket.complete(uuid,uuid,jsonb) to shoppilot_ticket_worker;

create schema shoppilot_guardrail;
revoke all on schema shoppilot_guardrail from public, anon, authenticated, service_role;
grant usage on schema shoppilot_guardrail to shoppilot_api, shoppilot_ticket_worker;

create type shoppilot_guardrail.request_class as enum (
    'chat_attempt', 'chat_send', 'rag_query', 'ticket_attempt', 'ticket_create',
    'customer_reply', 'admin_write', 'document_upload', 'public_catalog'
);
revoke all on type shoppilot_guardrail.request_class
    from public, anon, authenticated, service_role, shoppilot_ticket_worker;
grant usage on type shoppilot_guardrail.request_class to shoppilot_api;

create table shoppilot_guardrail.request_policy (
    operation shoppilot_guardrail.request_class primary key,
    request_limit integer not null check (request_limit between 1 and 10000),
    window_seconds integer not null check (window_seconds between 1 and 3600)
);
insert into shoppilot_guardrail.request_policy values
    ('chat_attempt', 60, 60), ('chat_send', 20, 60), ('rag_query', 20, 60),
    ('ticket_attempt', 30, 60), ('ticket_create', 10, 3600), ('customer_reply', 30, 60),
    ('admin_write', 60, 60), ('document_upload', 5, 60), ('public_catalog', 300, 60);

create table shoppilot_guardrail.request_windows (
    operation shoppilot_guardrail.request_class not null,
    actor uuid not null,
    expires_at timestamptz not null,
    used integer not null check (used between 1 and 10000),
    primary key(operation, actor, expires_at)
);
create index request_windows_expiry on shoppilot_guardrail.request_windows(expires_at);

create function shoppilot_guardrail.admit_request(
    target shoppilot_guardrail.request_class, subject uuid
) returns integer
language plpgsql security definer set search_path = '' as $$
declare policy shoppilot_guardrail.request_policy%rowtype;
    current_time_seconds double precision; expires timestamptz;
begin
    if target = 'public_catalog' then
        if subject is null or left(subject::text, 34) <> '00000000-0000-0000-0000-0000000000' then
            return -1;
        end if;
    elsif subject is null or not exists (
        select 1 from public.profiles p where p.id=subject and (
            (target in ('admin_write','document_upload') and p.role::text='admin')
            or (target='rag_query' and p.role::text in ('admin','customer'))
            or (target in ('ticket_attempt','customer_reply') and p.role::text in ('admin','customer'))
            or (target in ('chat_attempt','chat_send','ticket_create')
                and p.role::text='customer')
        )
    ) then
        return -1;
    end if;
    select * into strict policy from shoppilot_guardrail.request_policy where operation=target;
    current_time_seconds := extract(epoch from clock_timestamp());
    expires := to_timestamp((floor(current_time_seconds / policy.window_seconds) + 1) * policy.window_seconds);
    delete from shoppilot_guardrail.request_windows w
    using (
        select ctid from shoppilot_guardrail.request_windows
        where expires_at <= clock_timestamp() - interval '1 hour'
        order by expires_at limit 32 for update skip locked
    ) expired where w.ctid=expired.ctid;

    insert into shoppilot_guardrail.request_windows as w values(target,subject,expires,1)
        on conflict (operation,actor,expires_at) do update set used=w.used+1
        where w.used < policy.request_limit;
    if found then return 0; end if;
    return greatest(1, ceil(extract(epoch from expires-clock_timestamp()))::integer);
end;
$$;

create table shoppilot_guardrail.queue_policy (
    singleton boolean primary key check (singleton),
    global_limit integer not null check (global_limit between 1 and 10000),
    customer_limit integer not null check (customer_limit between 1 and global_limit)
);
insert into shoppilot_guardrail.queue_policy values (true, 256, 32);

create function shoppilot_guardrail.check_queue_capacity() returns trigger
language plpgsql security definer set search_path = '' as $$
declare capacity shoppilot_guardrail.queue_policy%rowtype; owner_id uuid; active integer; owned integer;
begin
    -- Updating the single policy row also fences transactions using an older
    -- repeatable-read snapshot; they cannot over-admit using a stale count.
    update shoppilot_guardrail.queue_policy set singleton=true where singleton returning * into strict capacity;
    select t.customer_id into strict owner_id from public.tickets t where t.id=new.ticket_id;
    select count(*), count(*) filter (where t.customer_id=owner_id) into active, owned
        from shoppilot_ticket.jobs j join public.tickets t on t.id=j.ticket_id
        where j.status in ('queued','running');
    if active >= capacity.global_limit or owned >= capacity.customer_limit then
        raise exception 'Ticket queue capacity exhausted' using errcode='P0001', constraint='ticket_queue_capacity';
    end if;
    return new;
end;
$$;

create trigger guardrail_queue_capacity before insert on shoppilot_ticket.jobs
    for each row when (new.status in ('queued','running')) execute function shoppilot_guardrail.check_queue_capacity();

create table shoppilot_guardrail.concurrency_policy (
    kind text primary key check (kind in ('interactive','upload')),
    global_limit integer not null check (global_limit between 1 and 1000),
    actor_limit integer not null check (actor_limit between 1 and global_limit),
    lease_seconds integer not null check (lease_seconds between 300 and 900)
);
insert into shoppilot_guardrail.concurrency_policy values ('interactive',64,4,300), ('upload',4,2,900);
create table shoppilot_guardrail.request_leases (
    token uuid primary key default gen_random_uuid(),
    kind text not null references shoppilot_guardrail.concurrency_policy,
    actor uuid not null,
    conversation uuid unique,
    expires_at timestamptz not null
);
create index request_leases_expiry on shoppilot_guardrail.request_leases(kind,expires_at);

create function shoppilot_guardrail.acquire_request(target text, subject uuid, thread uuid) returns uuid
language plpgsql security definer set search_path = '' as $$
declare policy shoppilot_guardrail.concurrency_policy%rowtype; permit uuid;
    active integer; owned integer; now_at timestamptz;
begin
    if target is null or target not in ('interactive','upload') or (thread is not null and (
        target <> 'interactive' or not exists (
            select 1 from public.conversations c where c.id=thread and c.user_id=subject
        )
    )) or not exists (
        select 1 from public.profiles p where p.id=subject and (
            p.role::text='admin' or (target='interactive' and p.role::text='customer')
        )
    ) then return null; end if;

    update shoppilot_guardrail.concurrency_policy set kind=target where kind=target returning * into strict policy;
    now_at := clock_timestamp();
    delete from shoppilot_guardrail.request_leases where kind=target and expires_at<=now_at;
    select count(*), count(*) filter (where actor=subject) into active,owned
        from shoppilot_guardrail.request_leases where kind=target;
    if active >= policy.global_limit or owned >= policy.actor_limit then return null; end if;
    insert into shoppilot_guardrail.request_leases(kind,actor,conversation,expires_at)
        values(target,subject,thread,now_at+make_interval(secs=>policy.lease_seconds))
        on conflict (conversation) do nothing returning token into permit;
    return permit;
end;
$$;

create function shoppilot_guardrail.release_request(permit uuid) returns void
language sql security definer set search_path = '' as $$
    delete from shoppilot_guardrail.request_leases where token=$1;
$$;

create table shoppilot_guardrail.provider_budget (
    quota_group text primary key check (quota_group in ('generation','embedding')),
    model text not null unique check (length(model) between 1 and 100),
    rpm integer not null check (rpm between 1 and 100000),
    tpm bigint not null check (tpm between 1 and 1000000000),
    rpd integer check (rpd between 1 and 10000000),
    max_active integer not null check (max_active between 1 and 1000),
    minute_start timestamptz not null default '-infinity',
    day_start date not null default '-infinity',
    requests_minute integer not null default 0 check (requests_minute between 0 and 100000),
    tokens_minute bigint not null default 0 check (tokens_minute between 0 and 2000000000),
    requests_day integer not null default 0 check (requests_day between 0 and 10000000),
    cooldown_until timestamptz not null default '-infinity'
);

create table shoppilot_guardrail.provider_permits (
    token uuid primary key default gen_random_uuid(),
    quota_group text not null references shoppilot_guardrail.provider_budget,
    minute_start timestamptz not null,
    reserved_tokens integer not null check (reserved_tokens between 1 and 1000000),
    expires_at timestamptz not null
);
create index provider_permits_expiry on shoppilot_guardrail.provider_permits(quota_group,expires_at);

create function shoppilot_guardrail.provider_ready(target text, expected_model text) returns boolean
language sql security definer set search_path = '' as $$
    select exists(select 1 from shoppilot_guardrail.provider_budget where quota_group=$1 and model=$2);
$$;

create function shoppilot_guardrail.acquire_provider(target text, expected_model text, reserve integer) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare budget shoppilot_guardrail.provider_budget%rowtype;
    now_at timestamptz; current_minute timestamptz; pacific_day date; available_at timestamptz;
    occupancy integer; first_expiry timestamptz; permit uuid;
begin
    if reserve is null or reserve not between 1 and 1000000 then return null; end if;
    select * into budget from shoppilot_guardrail.provider_budget
        where quota_group=target and model=expected_model for update;
    if not found then return null; end if;
    now_at := clock_timestamp();
    current_minute := date_trunc('minute',now_at);
    pacific_day := (now_at at time zone 'America/Los_Angeles')::date;
    if budget.minute_start < current_minute then
        budget.requests_minute := 0;
        budget.tokens_minute := 0;
    end if;
    if budget.day_start < pacific_day then budget.requests_day := 0; end if;
    if reserve > budget.tpm then return null; end if;

    delete from shoppilot_guardrail.provider_permits where quota_group=target and expires_at<=now_at;
    select count(*), min(expires_at) into occupancy,first_expiry
        from shoppilot_guardrail.provider_permits where quota_group=target;
    available_at := budget.cooldown_until;
    if budget.requests_minute >= budget.rpm or budget.tokens_minute+reserve > budget.tpm then
        available_at := greatest(available_at, current_minute+interval '1 minute');
    end if;
    if budget.rpd is not null and budget.requests_day >= budget.rpd then
        available_at := greatest(available_at, (pacific_day+1)::timestamp at time zone 'America/Los_Angeles');
    end if;
    if occupancy >= budget.max_active then available_at := greatest(available_at, first_expiry); end if;
    if available_at > now_at then
        return jsonb_build_object('retry_after',greatest(1,ceil(extract(epoch from available_at-now_at))::integer));
    end if;
    update shoppilot_guardrail.provider_budget set
        minute_start=greatest(budget.minute_start,current_minute),
        day_start=greatest(budget.day_start,pacific_day),
        requests_minute=budget.requests_minute+1, tokens_minute=budget.tokens_minute+reserve,
        requests_day=least(10000000,budget.requests_day+1)
        where quota_group=target;
    insert into shoppilot_guardrail.provider_permits(quota_group,minute_start,reserved_tokens,expires_at)
        values(target,greatest(budget.minute_start,current_minute),reserve,now_at+interval '5 minutes')
        returning token into permit;
    return jsonb_build_object('permit',permit);
end;
$$;

create function shoppilot_guardrail.settle_provider(
    target text, permit uuid, input_tokens integer, cooldown integer
) returns void language plpgsql security definer set search_path = '' as $$
declare settled shoppilot_guardrail.provider_permits%rowtype;
begin
    if cooldown is null or cooldown not between 0 and 900
       or (input_tokens is not null and input_tokens not between 1 and 1000000) then return; end if;
    perform 1 from shoppilot_guardrail.provider_budget where quota_group=target for update;
    delete from shoppilot_guardrail.provider_permits where quota_group=target and token=permit
        returning * into settled;
    if not found then return; end if;
    update shoppilot_guardrail.provider_budget b set
        tokens_minute=case when b.minute_start=settled.minute_start and input_tokens is not null then
            least(2000000000,b.tokens_minute+greatest(0,input_tokens-settled.reserved_tokens))
            else b.tokens_minute end,
        cooldown_until=case when cooldown > 0 then
            greatest(b.cooldown_until,clock_timestamp()+make_interval(secs=>cooldown)) else b.cooldown_until end
        where b.quota_group=target;
end;
$$;

alter table shoppilot_guardrail.request_policy enable row level security;
alter table shoppilot_guardrail.request_windows enable row level security;
alter table shoppilot_guardrail.queue_policy enable row level security;
alter table shoppilot_guardrail.concurrency_policy enable row level security;
alter table shoppilot_guardrail.request_leases enable row level security;
alter table shoppilot_guardrail.provider_budget enable row level security;
alter table shoppilot_guardrail.provider_permits enable row level security;
revoke all on all tables in schema shoppilot_guardrail
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;
revoke execute on function shoppilot_guardrail.admit_request(shoppilot_guardrail.request_class,uuid),
    shoppilot_guardrail.check_queue_capacity(), shoppilot_guardrail.acquire_request(text,uuid,uuid),
    shoppilot_guardrail.release_request(uuid)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;
grant execute on function shoppilot_guardrail.admit_request(shoppilot_guardrail.request_class,uuid),
    shoppilot_guardrail.acquire_request(text,uuid,uuid), shoppilot_guardrail.release_request(uuid) to shoppilot_api;
revoke execute on function shoppilot_guardrail.provider_ready(text,text),
    shoppilot_guardrail.acquire_provider(text,text,integer), shoppilot_guardrail.settle_provider(text,uuid,integer,integer)
    from public, anon, authenticated, service_role, shoppilot_api, shoppilot_ticket_worker;
grant execute on function shoppilot_guardrail.provider_ready(text,text),
    shoppilot_guardrail.acquire_provider(text,text,integer), shoppilot_guardrail.settle_provider(text,uuid,integer,integer)
    to shoppilot_api, shoppilot_ticket_worker;

commit;
