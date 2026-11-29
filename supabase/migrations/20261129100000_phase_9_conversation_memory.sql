begin;

alter table public.conversations add column summary_through_message_id uuid;
alter table public.conversations add constraint conversations_summary_shape check (
    summary_through_message_id is null or
    (summary is not null and octet_length(summary) between 1 and 1024 and btrim(summary) <> '')
);
grant update (summary, summary_through_message_id) on public.conversations to shoppilot_api;

alter table public.messages add column memory_position bigint;
create sequence shoppilot_checkpoint.message_memory_position as bigint;
revoke all on sequence shoppilot_checkpoint.message_memory_position from public, anon, authenticated, service_role;
grant usage on sequence shoppilot_checkpoint.message_memory_position to shoppilot_api;
alter table public.messages alter column memory_position
    set default nextval('shoppilot_checkpoint.message_memory_position'::regclass);
create index messages_memory_completed
    on public.messages (conversation_id, (coalesce(memory_position, 0)), created_at, id)
    where role = 'assistant' and reply_to_message_id is not null;

-- The restricted API role cannot lock profile or chunk rows directly. Keep
-- that privilege inside this narrow, read-only function. The caller must
-- commit the assistant in the same transaction while these locks are held.
create function shoppilot_checkpoint.lock_chat_authorization(
    customer uuid, conversation uuid, chunks uuid[], documents uuid[]
) returns text language plpgsql security definer set search_path = '' as $$
declare
    locked integer;
begin
    perform 1 from public.profiles p where p.id = customer and p.role = 'customer' for share;
    if not found then return 'role_denied'; end if;

    perform 1 from public.conversations c
    where c.id = conversation and c.user_id = customer for no key update;
    if not found then return 'ownership_denied'; end if;

    if chunks is null or documents is null or cardinality(chunks) <> cardinality(documents)
       or cardinality(chunks) > 5 then return 'evidence_denied'; end if;

    perform 1 from public.documents d
    where d.id = any(documents) and d.status = 'ready' and d.visibility = 'public'
    order by d.id for share;
    get diagnostics locked = row_count;
    if locked <> (select count(distinct d) from unnest(documents) as x(d)) then
        return 'evidence_denied';
    end if;

    perform 1 from public.document_chunks c
    join unnest(chunks, documents) as evidence(chunk_id, document_id)
        on evidence.chunk_id = c.id and evidence.document_id = c.document_id
    order by c.id for share of c;
    get diagnostics locked = row_count;
    if locked <> cardinality(chunks) then return 'evidence_denied'; end if;
    return 'allowed';
end;
$$;
revoke all on function shoppilot_checkpoint.lock_chat_authorization(uuid, uuid, uuid[], uuid[])
    from public, anon, authenticated, service_role;
grant execute on function shoppilot_checkpoint.lock_chat_authorization(uuid, uuid, uuid[], uuid[])
    to shoppilot_api;

commit;
