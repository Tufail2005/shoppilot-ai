-- Phase 6.12: document ingestion claims.
--
-- A `processing` document has no owner and no deadline in the Phase 5.7
-- schema, so a crashed or stalled ingestion cannot be distinguished from
-- a slow one. These two nullable columns give each ingestion attempt a
-- fencing token and a database-clock lease:
--
--   ingestion_attempt     unguessable UUID identifying ONE attempt,
--   ingestion_expires_at  database-clock instant after which the attempt
--                         is considered abandoned unless it is renewed.
--
-- Additive and default-less on purpose: every existing row keeps both
-- columns NULL, which is exactly the "no claim" state. No data rewrite,
-- no backfill, no index, no grant and no RLS change. The
-- `shoppilot_api` role already holds table-level privileges on
-- `public.documents`, so new columns are covered without new grants.
--
-- One ALTER TABLE applies all four changes atomically. Use migration
-- history to apply once; this SQL is not a rerunnable repair script.
--
-- Two invariants are enforced by the database rather than by application
-- branching:
--
-- 1. A claim is all-or-nothing: both fields present, or both absent.
--    A half-written claim can never be mistaken for a valid or an
--    abandoned one.
-- 2. Only a `processing` document may hold a claim. `ready` and `failed`
--    rows are terminal and must clear the claim in the same statement
--    that makes them terminal, so a later writer can never confuse a
--    finished attempt with a live one.

alter table public.documents
    add column ingestion_attempt uuid,
    add column ingestion_expires_at timestamptz,
    add constraint documents_claim_fields_paired
    check (
        (ingestion_attempt is null) = (ingestion_expires_at is null)
    ),
    add constraint documents_terminal_has_no_claim
    check (
        status = 'processing'
        or (ingestion_attempt is null and ingestion_expires_at is null)
    );
