-- Phase 6.9.8: audit writer privileges for the backend role.
--
-- Ticket creation and meaningful ticket updates write one audit row in
-- the same transaction as the mutation. The backend is granted INSERT
-- only: it never reads audit records through the application role, and
-- the writer deliberately avoids RETURNING (which would need SELECT).
--
-- Scope of the guarantee: application mutation paths only. A direct
-- database UPDATE (migration, manual SQL, future worker) is not
-- automatically audited.
--
-- Actor model (Phase 6.9.3): human rows carry an actor_id that must
-- come from verified server-side identity; ai/system rows carry none.
-- The check makes the second half a database invariant.
--
-- Forward-only.

begin;

grant insert on public.audit_logs to shoppilot_api;

alter table public.audit_logs
    add constraint audit_logs_ai_system_actor_has_no_profile check (
        actor_type not in ('ai', 'system') or actor_id is null
    );

commit;
