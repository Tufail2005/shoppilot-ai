begin;

alter table public.tickets
    add column client_request_id uuid,
    add column creation_fingerprint bytea,
    add constraint tickets_creation_key_shape check (
        (client_request_id is null and creation_fingerprint is null)
        or
        (client_request_id is not null and creation_fingerprint is not null
         and octet_length(creation_fingerprint) = 32)
    );

create unique index tickets_customer_creation_key
    on public.tickets (customer_id, client_request_id)
    where client_request_id is not null;

create function private.enforce_ticket_creation_key()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    raise exception 'ticket creation metadata is immutable'
        using errcode = '23514', constraint = 'tickets_creation_key_immutable';
end;
$$;

revoke execute on function private.enforce_ticket_creation_key() from public;

create trigger tickets_enforce_creation_key
    before update of customer_id, client_request_id, creation_fingerprint
    on public.tickets
    for each row
    when (
        old.client_request_id is distinct from new.client_request_id
        or old.creation_fingerprint is distinct from new.creation_fingerprint
        or (old.client_request_id is not null and old.customer_id is distinct from new.customer_id)
    )
    execute function private.enforce_ticket_creation_key();

commit;
