-- Phase 7.1: customer chat persistence.
--
-- Phase 7 turns the existing ``public.conversations`` / ``public.messages``
-- / ``public.feedback`` tables into an append-only customer chat history.
-- No table is created and no historical migration is edited.
--
-- The migration adds:
--   * the client idempotency key for a user message,
--   * the explicit reply link from an assistant message to its user
--     message (unique: one reply per user message),
--   * database-enforced shape checks so an assistant row can never exist
--     without a user-message reply and a user row can never exist without
--     an idempotency key in new writes,
--   * a composite foreign key so the reply target is in the same
--     conversation,
--   * a narrowly scoped trigger so the reply target is a ``user`` row,
--   * deterministic history ordering indexes,
--   * the exact Phase 7 application privileges.
--
-- Append-only is enforced by privilege: ``shoppilot_api`` receives no
-- UPDATE or DELETE on ``public.messages``. Account deletion still
-- cascades from ``conversations.user_id`` (unchanged).
--
-- Forward-only. The migration runner does not open a transaction for a
-- migration file, so this file opens and closes its own.

begin;

-- ---------------------------------------------------------------------
-- 1. Reply / idempotency columns
-- ---------------------------------------------------------------------

alter table public.messages
    add column client_message_id uuid,
    add column reply_to_message_id uuid;

-- ---------------------------------------------------------------------
-- 2. Shape checks
--
-- ``role`` keeps the historical vocabulary (system/user/assistant/tool);
-- Phase 7 only writes user and assistant rows.
-- ---------------------------------------------------------------------

alter table public.messages
    add constraint messages_content_not_blank
        check (length(btrim(content)) > 0) not valid,
    add constraint messages_client_message_id_role
        check (client_message_id is null or role = 'user') not valid,
    add constraint messages_reply_to_message_id_role
        check (reply_to_message_id is null or role = 'assistant') not valid,
    add constraint messages_user_message_has_client_id
        check (role <> 'user' or client_message_id is not null) not valid,
    add constraint messages_assistant_has_reply
        check (role <> 'assistant' or reply_to_message_id is not null) not valid,
    add constraint messages_reply_not_self
        check (reply_to_message_id is null or reply_to_message_id <> id) not valid;

-- ---------------------------------------------------------------------
-- 3. Idempotency uniqueness
--
-- Partial unique indexes: one user message per (conversation, client
-- key), and at most one assistant reply per user message.
-- ---------------------------------------------------------------------

create unique index messages_conversation_client_message_id_key
    on public.messages (conversation_id, client_message_id)
    where client_message_id is not null;

create unique index messages_reply_to_message_id_key
    on public.messages (reply_to_message_id)
    where reply_to_message_id is not null;

-- ---------------------------------------------------------------------
-- 4. Same-conversation reply integrity
--
-- The composite foreign key requires a unique key on the referenced
-- columns. ``(id, conversation_id)`` is redundant with the primary key
-- but is the key the foreign key can target.
-- ---------------------------------------------------------------------

alter table public.messages
    add constraint messages_id_conversation_key
        unique (id, conversation_id);

alter table public.messages
    add constraint messages_reply_same_conversation_fkey
        foreign key (reply_to_message_id, conversation_id)
        references public.messages (id, conversation_id)
        on delete cascade;

-- ---------------------------------------------------------------------
-- 5. Reply target role
--
-- A foreign key cannot compare the target's ``role``, so a narrow
-- trigger enforces it. The function is SECURITY DEFINER with an empty
-- search path (Phase 6.9 convention). EXECUTE is restricted to the owner;
-- permitted table writes still invoke the trigger.
-- ---------------------------------------------------------------------

create or replace function private.enforce_message_reply_target()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if new.reply_to_message_id is not null then
        if not exists (
            select 1
            from public.messages m
            where m.id = new.reply_to_message_id
              and m.conversation_id = new.conversation_id
              and m.role = 'user'
        ) then
            raise exception
                'reply_to_message_id must reference a user message in the same conversation'
                using errcode = '23514',
                      constraint = 'messages_reply_target_is_user';
        end if;
    end if;

    if tg_op = 'UPDATE' then
        -- Keep the referenced role stable even during concurrent privileged writes.
        if old.role = 'user' and new.role <> 'user' then
            raise exception
                'a user message cannot change role'
                using errcode = '23514',
                      constraint = 'messages_reply_target_is_user';
        end if;
    end if;

    return new;
end;
$$;

revoke execute on function private.enforce_message_reply_target() from public;

create trigger messages_enforce_reply_target
    before insert or update of reply_to_message_id, conversation_id, role
    on public.messages
    for each row
    execute function private.enforce_message_reply_target();

-- ---------------------------------------------------------------------
-- 6. Deterministic ordering indexes
-- ---------------------------------------------------------------------

create index idx_messages_conversation_id_created_at_id
    on public.messages (conversation_id, created_at, id);

create index idx_conversations_user_id_updated_at
    on public.conversations (user_id, updated_at desc, id desc);

-- ---------------------------------------------------------------------
-- 7. Exact Phase 7 application privileges
--
-- No UPDATE/DELETE on messages: history is append-only.
-- conversations may only bump ``updated_at``; feedback may only change
-- ``rating``. Client roles receive nothing (unchanged).
-- ---------------------------------------------------------------------

grant select, insert on public.conversations to shoppilot_api;
grant update (updated_at) on public.conversations to shoppilot_api;

grant select, insert on public.messages to shoppilot_api;

grant select, insert on public.feedback to shoppilot_api;
grant update (rating) on public.feedback to shoppilot_api;

commit;
