-- Phase 6.9.2a (SEC-01..SEC-04): client-facing least privilege + RLS.
--
-- The frontend talks to FastAPI only. The client roles (anon,
-- authenticated) must therefore hold no direct privileges on public
-- tables, and RLS stays enabled as defense-in-depth in case a future
-- migration grants read access.
--
-- The Phase 3.10 staff policies are intentionally left untouched. They
-- are rewritten in M4, when the legacy support_agent role is removed.
--
-- Forward-only.

-- 1. Future objects created by the migration role must not grant to
--    the client roles. (PostgreSQL cannot revoke the built-in PUBLIC
--    EXECUTE default for functions; each new function must revoke it
--    explicitly in its own migration.)
alter default privileges in schema public
    revoke all on tables from anon, authenticated;
alter default privileges in schema public
    revoke all on sequences from anon, authenticated;
alter default privileges in schema public
    revoke all on functions from anon, authenticated;

-- 2. Existing objects.
revoke all on all tables in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
revoke all on all functions in schema public from anon, authenticated;
revoke execute on all functions in schema public from public;

-- 3. No DDL for client roles (no-op if already absent).
revoke create on schema public from anon, authenticated;

-- 4. RLS on every public table. Six of these previously had none, so
--    the table ACL was the only boundary.
alter table public.profiles enable row level security;
alter table public.products enable row level security;
alter table public.tool_runs enable row level security;
alter table public.escalations enable row level security;
alter table public.feedback enable row level security;
alter table public.audit_logs enable row level security;

-- 5. Policies only. No GRANT is issued to a client role; these apply
--    solely if a future migration grants SELECT.
create policy profiles_select_own
    on public.profiles
    for select
    to authenticated
    using (id = auth.uid());

create policy products_select_authenticated
    on public.products
    for select
    to authenticated
    using (true);
