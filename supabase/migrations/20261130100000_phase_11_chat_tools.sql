begin;

-- A bounded immutable transcript reference, never a foreign key to commerce.
create function shoppilot_checkpoint.valid_business_ids(ids uuid[], maximum integer)
returns boolean language sql immutable set search_path = '' as $$
    select case
        when ids is null then false
        when cardinality(ids) = 0 then true
        when cardinality(ids) > maximum or array_ndims(ids) <> 1 or array_lower(ids, 1) <> 1 then false
        else cardinality(ids) = (select count(distinct id) from unnest(ids) as value(id))
    end;
$$;

alter table public.messages
    add column business_reference_kind text,
    add column business_reference_ids uuid[],
    add constraint messages_business_reference_shape check (
        (business_reference_kind is null and business_reference_ids is null)
        or (
            role = 'assistant' and reply_to_message_id is not null
            and business_reference_kind is not null
            and business_reference_kind in ('order', 'ticket', 'order_list', 'ticket_list')
            and (business_reference_kind in ('order_list', 'ticket_list') or cardinality(business_reference_ids) = 1)
            and case
                when business_reference_ids is null
                  or cardinality(business_reference_ids) not between 1 and 10
                  or array_ndims(business_reference_ids) <> 1
                  or array_lower(business_reference_ids, 1) <> 1
                then false
                else array_position(business_reference_ids, null::uuid) is null
                     and not (business_reference_ids[1:1] && business_reference_ids[2:10])
                     and not (business_reference_ids[2:2] && business_reference_ids[3:10])
                     and not (business_reference_ids[3:3] && business_reference_ids[4:10])
                     and not (business_reference_ids[4:4] && business_reference_ids[5:10])
                     and not (business_reference_ids[5:5] && business_reference_ids[6:10])
                     and not (business_reference_ids[6:6] && business_reference_ids[7:10])
                     and not (business_reference_ids[7:7] && business_reference_ids[8:10])
                     and not (business_reference_ids[8:8] && business_reference_ids[9:10])
                     and not (business_reference_ids[9:9] && business_reference_ids[10:10])
                end
        )
    );

alter table public.tool_runs alter column conversation_id drop not null;
alter table public.tool_runs add constraint tool_runs_unscoped_confirmation_only
    check (conversation_id is not null or tool_name = 'create_ticket');

-- Chat has no ownership-transfer operation. Protect all historical replies,
-- including those with no reference metadata and those served by Phase 10.
create function shoppilot_checkpoint.prevent_conversation_transfer()
returns trigger language plpgsql set search_path = '' as $$
begin
    raise exception 'Conversation ownership is immutable'
        using errcode = '23514', constraint = 'conversations_immutable_owner';
end;
$$;

create trigger conversations_immutable_owner
after update on public.conversations
for each row when (old.user_id is distinct from new.user_id)
execute function shoppilot_checkpoint.prevent_conversation_transfer();

create function shoppilot_checkpoint.lock_commerce_authorization(
    customer uuid, conversation uuid, order_ids uuid[], ticket_ids uuid[],
    item_ids uuid[], message_ids uuid[]
) returns text language plpgsql security definer set search_path = '' as $$
declare
    decision text;
    locked integer;
begin
    if customer is null then return 'role_denied'; end if;
    if not shoppilot_checkpoint.valid_business_ids(order_ids, 10)
       or not shoppilot_checkpoint.valid_business_ids(ticket_ids, 10)
       or not shoppilot_checkpoint.valid_business_ids(item_ids, 21)
       or not shoppilot_checkpoint.valid_business_ids(message_ids, 11)
       or (cardinality(item_ids) > 0 and cardinality(order_ids) <> 1)
       or (cardinality(message_ids) > 0 and cardinality(ticket_ids) <> 1)
    then return 'resource_denied'; end if;

    if conversation is null then
        if cardinality(order_ids) > 1 or cardinality(ticket_ids) <> 0
           or cardinality(item_ids) <> 0 or cardinality(message_ids) <> 0
        then return 'resource_denied'; end if;
        perform 1 from public.profiles p where p.id = customer and p.role = 'customer' for share;
        if not found then return 'role_denied'; end if;
    else
        decision := shoppilot_checkpoint.lock_chat_authorization(customer, conversation, '{}', '{}');
        if decision in ('role_denied', 'ownership_denied') then return decision; end if;
        if decision is distinct from 'allowed' then return 'resource_denied'; end if;
    end if;

    perform 1 from public.orders o where o.customer_id = customer and o.id = any(order_ids)
        order by o.id for share;
    get diagnostics locked = row_count;
    if locked <> cardinality(order_ids) then return 'resource_denied'; end if;

    perform 1 from public.tickets t where t.customer_id = customer and t.id = any(ticket_ids)
        order by t.id for share;
    get diagnostics locked = row_count;
    if locked <> cardinality(ticket_ids) then return 'resource_denied'; end if;

    perform 1 from public.order_items i where i.order_id = order_ids[1] and i.id = any(item_ids)
        order by i.id for share;
    get diagnostics locked = row_count;
    if locked <> cardinality(item_ids) then return 'resource_denied'; end if;

    perform 1 from public.ticket_messages m
        where m.ticket_id = ticket_ids[1] and m.id = any(message_ids) and not m.is_internal
        order by m.id for share;
    get diagnostics locked = row_count;
    if locked <> cardinality(message_ids) then return 'resource_denied'; end if;
    return 'allowed';
end;
$$;

create function shoppilot_checkpoint.record_tool_run(
    customer uuid, conversation uuid, user_message uuid, attempt uuid, ordinal smallint,
    tool text, outcome text, elapsed_ms integer, record_count smallint, truncated boolean
) returns boolean language plpgsql security definer set search_path = '' as $$
declare
    succeeded boolean;
    metadata jsonb;
begin
    if customer is null or attempt is null or ordinal is distinct from 1
       or tool is null or tool not in (
           'search_products', 'list_orders', 'get_order', 'list_tickets', 'get_ticket',
           'create_ticket', 'check_return_policy', 'calculate_refund'
       )
       or outcome is null or outcome not in (
           'ok', 'empty', 'incomplete', 'created', 'replayed', 'invalid_input', 'denied',
           'not_found', 'ambiguous', 'unsupported', 'unavailable', 'timeout', 'cancelled'
       )
       or elapsed_ms is null or elapsed_ms not between 0 and 80000
       or record_count is null or record_count not between 0 and 21 or truncated is null
    then return false; end if;

    perform 1 from public.profiles p where p.id = customer and p.role = 'customer' for share;
    if not found then return false; end if;
    metadata := jsonb_build_object('attempt_id', attempt, 'ordinal', ordinal);

    if conversation is null then
        if user_message is not null or tool <> 'create_ticket' or outcome in ('ok', 'empty', 'incomplete')
        then return false; end if;
    else
        if user_message is null or tool = 'create_ticket' or outcome in ('created', 'replayed')
        then return false; end if;
        perform 1 from public.conversations c join public.messages m on m.conversation_id = c.id
        where c.id = conversation and c.user_id = customer and m.id = user_message and m.role = 'user'
        for key share of c, m;
        if not found then return false; end if;
        metadata := metadata || jsonb_build_object('user_message_id', user_message);
    end if;

    succeeded := outcome in ('ok', 'empty', 'incomplete', 'created', 'replayed');
    insert into public.tool_runs (
        conversation_id, tool_name, params, result, status, latency_ms, error_message, completed_at
    ) values (
        conversation, tool, metadata,
        jsonb_build_object('outcome', outcome, 'row_count', record_count, 'truncated', truncated),
        case when succeeded then 'success'::public.tool_run_status else 'failed'::public.tool_run_status end,
        elapsed_ms, case when not succeeded then outcome end, clock_timestamp()
    );
    return true;
end;
$$;

alter function shoppilot_checkpoint.valid_business_ids(uuid[], integer) owner to postgres;
alter function shoppilot_checkpoint.prevent_conversation_transfer() owner to postgres;
alter function shoppilot_checkpoint.lock_commerce_authorization(uuid, uuid, uuid[], uuid[], uuid[], uuid[]) owner to postgres;
alter function shoppilot_checkpoint.record_tool_run(uuid, uuid, uuid, uuid, smallint, text, text, integer, smallint, boolean) owner to postgres;

revoke all on function shoppilot_checkpoint.prevent_conversation_transfer(),
    shoppilot_checkpoint.valid_business_ids(uuid[], integer)
    from public, anon, authenticated, service_role, shoppilot_api;
revoke all on function shoppilot_checkpoint.lock_commerce_authorization(uuid, uuid, uuid[], uuid[], uuid[], uuid[]),
    shoppilot_checkpoint.record_tool_run(uuid, uuid, uuid, uuid, smallint, text, text, integer, smallint, boolean)
    from public, anon, authenticated, service_role;
grant execute on function shoppilot_checkpoint.lock_commerce_authorization(uuid, uuid, uuid[], uuid[], uuid[], uuid[]),
    shoppilot_checkpoint.record_tool_run(uuid, uuid, uuid, uuid, smallint, text, text, integer, smallint, boolean)
    to shoppilot_api;

commit;
