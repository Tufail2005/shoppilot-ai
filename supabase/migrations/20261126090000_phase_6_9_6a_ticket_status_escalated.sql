-- Phase 6.9.6a: add the `escalated` ticket lifecycle status.
--
-- docs/architecture.md defines `escalated` as a ticket state:
--
--     in_progress -> escalated
--     escalated   -> open (authorized for AI processing)
--
-- PostgreSQL does not allow a new enum value to be *used* in the same
-- transaction that adds it, so this addition ships as its own migration
-- and is committed before M6b, which references the value in the
-- transition trigger.
--
-- Forward-only. Enum values cannot be removed; a future migration may
-- stop using one but cannot drop it.

alter type public.ticket_status
    add value if not exists 'escalated' after 'waiting_customer';
