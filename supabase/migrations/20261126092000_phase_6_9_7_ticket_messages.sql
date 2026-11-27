-- Phase 6.9.7: ticket message persistence.
--
-- Ticket messages are a separate persistence responsibility from the
-- Phase 7 chat tables (``public.conversations`` / ``public.messages``).
-- Phase 6.9 introduces storage, read authorization and a read endpoint
-- only: there is no customer, AI or admin message writer yet, so the
-- backend role receives SELECT and nothing else.
--
-- Sender rules:
--   * sender_type is one of customer | ai | admin;
--   * sender_id references a human profile and is nullable, because
--     ON DELETE SET NULL must be able to keep the message when an
--     account is removed;
--   * an AI message never carries a human profile id.
--
-- Visibility:
--   * is_internal = true is administrator-only evidence;
--   * a customer message can never be internal.
--
-- Forward-only.

begin;

create type public.ticket_message_sender as enum (
    'customer',
    'ai',
    'admin'
);

create table public.ticket_messages (
    id uuid primary key default gen_random_uuid(),
    ticket_id uuid not null references public.tickets(id) on delete cascade,
    sender_type public.ticket_message_sender not null,
    sender_id uuid references public.profiles(id) on delete set null,
    content text not null check (length(btrim(content)) > 0),
    is_internal boolean not null default false,
    created_at timestamptz not null default now(),

    constraint ticket_messages_ai_sender_has_no_profile check (
        sender_type <> 'ai' or sender_id is null
    ),
    constraint ticket_messages_customer_message_is_visible check (
        sender_type <> 'customer' or is_internal = false
    )
);

-- Deterministic ordering: the endpoint sorts by (created_at, id), so
-- the index carries the same key.
create index idx_ticket_messages_ticket_id_created_at_id
    on public.ticket_messages (ticket_id, created_at, id);

-- Defense in depth only: client roles hold no table privilege on any
-- public table since Phase 6.9.2a. The policy matters if a future
-- migration ever grants SELECT to a client role.
alter table public.ticket_messages enable row level security;

create policy ticket_messages_select_customer_or_admin
    on public.ticket_messages
    for select
    to authenticated
    using (
        exists (
            select 1
            from public.tickets t
            where t.id = ticket_messages.ticket_id
              and (
                  t.customer_id = (select auth.uid())
                  or
                  (select private.is_admin())
              )
        )
        and (
            not ticket_messages.is_internal
            or
            (select private.is_admin())
        )
    );

-- The read endpoint runs as shoppilot_api, which bypasses RLS, so the
-- service layer enforces ticket ownership and the internal-message
-- filter. No INSERT/UPDATE/DELETE grant: a future writer must add its
-- own migration, derive sender identity server-side and re-check
-- ownership.
grant select on public.ticket_messages to shoppilot_api;

commit;
