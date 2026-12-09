-- Shopping cart persistence, order creation idempotency, and least-privilege
-- application role grants for customer purchasing.
--
-- Forward-only.

begin;

-- =====================================================================
-- 1. Shopping cart items
-- =====================================================================

create table public.cart_items (
    id uuid primary key default gen_random_uuid(),
    customer_id uuid not null references public.profiles(id) on delete cascade,
    product_id uuid not null references public.products(id) on delete restrict,
    quantity integer not null check (quantity > 0),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),

    unique (customer_id, product_id)
);

create index cart_items_customer_created_idx
    on public.cart_items (customer_id, created_at, id);

alter table public.cart_items enable row level security;
alter table public.cart_items force row level security;

create policy cart_items_select_own
    on public.cart_items
    for select
    to authenticated
    using (customer_id = (select auth.uid()));

create policy cart_items_insert_own
    on public.cart_items
    for insert
    to authenticated
    with check (customer_id = (select auth.uid()));

create policy cart_items_update_own
    on public.cart_items
    for update
    to authenticated
    using (customer_id = (select auth.uid()))
    with check (customer_id = (select auth.uid()));

create policy cart_items_delete_own
    on public.cart_items
    for delete
    to authenticated
    using (customer_id = (select auth.uid()));

-- =====================================================================
-- 2. Order creation idempotency
-- =====================================================================

alter table public.orders
    add column client_request_id uuid,
    add column creation_fingerprint bytea,
    add constraint orders_creation_key_shape check (
        (client_request_id is null and creation_fingerprint is null)
        or
        (client_request_id is not null and creation_fingerprint is not null
         and octet_length(creation_fingerprint) = 32)
    );

create unique index orders_customer_creation_key
    on public.orders (customer_id, client_request_id)
    where client_request_id is not null;

create function private.enforce_order_creation_key()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    raise exception 'order creation metadata is immutable'
        using errcode = '23514', constraint = 'orders_creation_key_immutable';
end;
$$;

revoke execute on function private.enforce_order_creation_key() from public;

create trigger orders_enforce_creation_key
    before update of customer_id, client_request_id, creation_fingerprint
    on public.orders
    for each row
    when (
        old.client_request_id is distinct from new.client_request_id
        or old.creation_fingerprint is distinct from new.creation_fingerprint
        or (old.client_request_id is not null and old.customer_id is distinct from new.customer_id)
    )
    execute function private.enforce_order_creation_key();

-- =====================================================================
-- 3. Least-privilege application role grants
-- =====================================================================

grant select, insert, update, delete on public.cart_items to shoppilot_api;
grant insert on public.orders to shoppilot_api;
grant insert on public.order_items to shoppilot_api;
grant update (stock, updated_at) on public.products to shoppilot_api;

commit;
