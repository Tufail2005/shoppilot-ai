-- Phase 6.9.2b (M2): dedicated least-privilege role for the FastAPI backend.
--
-- The backend previously connected as `postgres`, which bypasses RLS and
-- owns every table. This migration introduces `shoppilot_api` with only
-- the table operations the application actually performs.
--
-- Password: this migration deliberately sets NO password. Local host
-- connections use the Supabase CLI trust rule for 127.0.0.1; Docker and
-- cloud deployments must provision a password out of band:
--
--     alter role shoppilot_api password '<secret>';
--
-- Never commit that password. See docs/architecture.md.
--
-- Forward-only. Roles are cluster-global, so the creation is guarded:
-- `supabase db reset` re-runs migrations while the role already exists.

do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'shoppilot_api') then
        create role shoppilot_api
            login
            noinherit
            nosuperuser
            nocreatedb
            nocreaterole
            noreplication
            bypassrls;
    end if;
end
$$;

-- Re-assert the attributes on an existing role (idempotent). The
-- password is intentionally not touched here. NOSUPERUSER is omitted:
-- PostgreSQL requires a superuser to *specify* the superuser attribute,
-- and only a superuser can grant it, so re-asserting it is unnecessary.
alter role shoppilot_api
    login
    noinherit
    nocreatedb
    nocreaterole
    noreplication
    bypassrls;

-- `<=>` lives in the extensions schema. A role's default search_path is
-- "$user", public, so the operator would not resolve. Only trusted
-- schemas are listed: `$user` is deliberately excluded because a schema
-- named after the role must never shadow application objects.
alter role shoppilot_api
    set search_path = pg_catalog, public, extensions;

-- Future functions created by the migration role must not inherit the
-- built-in PUBLIC EXECUTE. The global form (no IN SCHEMA) is the form
-- that actually removes it on this cluster: a schema-scoped REVOKE is a
-- no-op when PUBLIC is not already listed in the schema-level default
-- ACL. This affects only objects created by `postgres` in this database;
-- Supabase-managed functions are created by other roles. Future
-- migrations that intentionally expose a function to PostgREST roles
-- must grant EXECUTE explicitly.
alter default privileges for role postgres
    revoke execute on functions from public;

do $$
begin
    execute format(
        'grant connect on database %I to shoppilot_api',
        current_database()
    );
end
$$;

grant usage on schema public to shoppilot_api;
grant usage on schema extensions to shoppilot_api;

-- Converge if the role already exists with manual grants. Table-level
-- and column-level privileges are revoked separately by PostgreSQL.
revoke all on all tables in schema public from shoppilot_api;
revoke all on all sequences in schema public from shoppilot_api;
revoke all on all functions in schema public from shoppilot_api;
revoke all (id, role) on public.profiles from shoppilot_api;
revoke create on schema public from shoppilot_api;

-- Exact application privilege matrix.
-- profiles: role lookup only; column-level SELECT prevents reading PII
-- fields (full_name) the backend never needs.
grant select (id, role) on public.profiles to shoppilot_api;

grant select on
    public.products,
    public.orders,
    public.tickets,
    public.documents,
    public.document_chunks
to shoppilot_api;

grant insert, update on public.tickets to shoppilot_api;
grant insert, update, delete on public.documents to shoppilot_api;
grant insert, delete on public.document_chunks to shoppilot_api;

-- Deliberately not granted: profiles/products/orders writes, tickets
-- DELETE, document_chunks UPDATE, the seven tables the backend does not
-- use yet, TRUNCATE/REFERENCES/TRIGGER/MAINTAIN, DDL, sequences, and any
-- auth/storage schema access. Future phases must grant explicitly.
--
-- Residual (cannot be revoked for one role): PUBLIC keeps CONNECT and
-- TEMP on the database, and USAGE on schema public. The application role
-- has no table privileges through PUBLIC.
