-- Phase 26 (T-26.1): Pending Confirmation Integrity & Scoped Finalization
--
-- Hardens public.pending_confirmations initial-record integrity and adds the
-- missing scoped finalization function for confirmed -> executed / failed:
--   1. BEFORE INSERT trigger enforcing initial status = 'pending',
--      consumed_at IS NULL, and authoritative DB created_at for shoppilot_api.
--   2. Scoped SECURITY DEFINER public.finalize_pending_confirmation() granted
--      exclusively to shoppilot_api, preserving zero direct UPDATE grants.
--
-- Forward-only. Does not modify previously accepted migrations.

begin;

-- =====================================================================
-- 1. Enforce initial-record integrity on INSERT
-- =====================================================================

create function private.enforce_pending_confirmation_insert_integrity()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    if new.status is distinct from 'pending' then
        raise exception 'New pending confirmations must originate in pending status'
            using errcode = '23514',
                  constraint = 'pending_confirmations_initial_status_pending';
    end if;

    if new.consumed_at is not null then
        raise exception 'New pending confirmations cannot have consumed_at set'
            using errcode = '23514',
                  constraint = 'pending_confirmations_initial_consumed_null';
    end if;

    -- Prevent runtime API callers from fabricating backdated or future-dated
    -- created_at / expires_at timestamps while allowing postgres test fixtures
    -- to seed expired rows.
    if current_user = 'shoppilot_api' and new.created_at is distinct from pg_catalog.now() then
        raise exception 'shoppilot_api must use authoritative database created_at'
            using errcode = '23514',
                  constraint = 'pending_confirmations_authoritative_created_at';
    end if;

    return new;
end;
$$;

revoke all on function private.enforce_pending_confirmation_insert_integrity() from public;

create trigger pending_confirmations_enforce_insert_integrity
    before insert
    on public.pending_confirmations
    for each row
    execute function private.enforce_pending_confirmation_insert_integrity();

-- =====================================================================
-- 2. Scoped finalization function (confirmed -> executed / failed)
-- =====================================================================

create function public.finalize_pending_confirmation(
    p_actor uuid,
    p_confirmation_id uuid,
    p_conversation_id uuid,
    p_final_status text
)
returns public.pending_confirmations
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_now timestamptz := pg_catalog.now();
    v_row public.pending_confirmations%rowtype;
begin
    if p_actor is null or not exists (
        select 1
        from public.profiles p
        join auth.users u on u.id = p.id
        where p.id = p_actor
          and p.role = 'customer'
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= v_now)
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_confirmation_id is null
       or p_conversation_id is null
       or p_final_status not in ('executed', 'failed')
    then
        raise exception 'Valid confirmation finalization parameters are required'
            using errcode = '22023';
    end if;

    select * into v_row
    from public.pending_confirmations pc
    where pc.id = p_confirmation_id
    for update;

    if not found then
        raise exception 'Pending confirmation not found' using errcode = 'P0002';
    end if;

    if v_row.customer_id is distinct from p_actor
       or v_row.conversation_id is distinct from p_conversation_id
    then
        raise exception 'Confirmation access denied' using errcode = '42501';
    end if;

    if v_row.status is distinct from 'confirmed' or v_row.consumed_at is null then
        raise exception 'Confirmation is not in confirmed state: %', v_row.status
            using errcode = '23514';
    end if;

    update public.pending_confirmations
    set status = p_final_status
    where id = v_row.id
    returning * into v_row;

    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
    values (
        p_actor,
        'customer',
        case
            when p_final_status = 'executed' then 'confirmation.executed'
            else 'confirmation.failed'
        end,
        'public.pending_confirmations',
        pg_catalog.jsonb_strip_nulls(
            pg_catalog.jsonb_build_object(
                'confirmation_id', v_row.id,
                'conversation_id', v_row.conversation_id,
                'operation_type', v_row.operation_type,
                'target_resource_id', v_row.target_resource_id,
                'client_request_id', v_row.client_request_id
            )
        )
    );

    return v_row;
end;
$$;

revoke all on function public.finalize_pending_confirmation(uuid, uuid, uuid, text)
    from public, anon, authenticated, service_role;
grant execute on function public.finalize_pending_confirmation(uuid, uuid, uuid, text)
    to shoppilot_api;

commit;
