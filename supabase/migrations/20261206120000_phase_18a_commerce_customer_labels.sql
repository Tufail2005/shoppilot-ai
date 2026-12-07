begin;

-- The API supplies its verified JWT subject and IDs from one authorized read.
create function shoppilot_ticket.admin_commerce_customer_labels(
    p_actor uuid, p_resource text, p_ids uuid[]
) returns table (resource_id uuid, customer_id uuid, display_name text)
language plpgsql stable security definer set search_path = ''
as $$
begin
    if not shoppilot_ticket.account_is_active(p_actor) or not exists (
        select 1 from public.profiles p where p.id = p_actor and p.role = 'admin'
    ) then
        raise exception 'Insufficient permissions' using errcode = '42501';
    end if;

    if p_resource is null or p_resource not in ('order', 'ticket')
       or p_ids is null or pg_catalog.cardinality(p_ids) > 100 then
        raise exception 'Invalid commerce projection' using errcode = '22023';
    end if;

    return query
    select resource.id, resource.owner_id, p.full_name
    from (
        select o.id, o.customer_id as owner_id
        from public.orders o
        where p_resource = 'order' and o.id = any(p_ids)
        union all
        select t.id, t.customer_id as owner_id
        from public.tickets t
        where p_resource = 'ticket' and t.id = any(p_ids)
    ) resource
    left join public.profiles p on p.id = resource.owner_id;
end;
$$;

alter function shoppilot_ticket.admin_commerce_customer_labels(uuid, text, uuid[]) owner to postgres;
revoke all on function shoppilot_ticket.admin_commerce_customer_labels(uuid, text, uuid[])
    from public, anon, authenticated, service_role, shoppilot_ticket_worker;
grant execute on function shoppilot_ticket.admin_commerce_customer_labels(uuid, text, uuid[])
    to shoppilot_api;

commit;
