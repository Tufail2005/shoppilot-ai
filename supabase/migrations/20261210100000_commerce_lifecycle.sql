-- Phase 23 (T-23.1): Commerce Lifecycle Database Foundation
--
-- Introduces the forward-only schema foundation for:
--   1. public.orders lifecycle metadata (expires_at, stock_restored_at) and
--      composite uniqueness keys for relational integrity.
--   2. public.tickets composite uniqueness key for return-ticket consistency.
--   3. public.payments with order/customer/currency consistency, idempotency,
--      32-byte SHA-256 fingerprint validation, and RLS.
--   4. public.returns with order/customer/ticket consistency, whole-order
--      active-return uniqueness, inventory_disposition (PD-07), idempotency,
--      32-byte SHA-256 fingerprint validation, and RLS.
--   5. shoppilot_ticket.return_policies & shoppilot_ticket.refund_decisions
--      settlement states (not_settled, pending_settlement, settled, failed),
--      settlement metadata, and dual-currency (INR / USD) policy integrity
--      (PD-04, PD-09).
--
-- Forward-only. Preserves all historical orders, currencies, stock, and
-- refund decisions untouched.

begin;

-- =====================================================================
-- 1. Extend public.orders
-- =====================================================================

alter table public.orders
    add column expires_at timestamptz,
    add column stock_restored_at timestamptz,
    add constraint orders_expires_at_finite
        check (expires_at is null or isfinite(expires_at)),
    add constraint orders_stock_restored_at_finite
        check (stock_restored_at is null or isfinite(stock_restored_at)),
    add constraint orders_id_currency_unique
        unique (id, currency),
    add constraint orders_id_customer_unique
        unique (id, customer_id),
    add constraint orders_id_customer_currency_unique
        unique (id, customer_id, currency);

-- =====================================================================
-- 2. Composite uniqueness on public.tickets for return consistency
-- =====================================================================

alter table public.tickets
    add constraint tickets_id_customer_order_unique
        unique (id, customer_id, order_id);

-- =====================================================================
-- 3. Create public.payments
-- =====================================================================

create table public.payments (
    id uuid primary key default gen_random_uuid(),
    order_id uuid not null references public.orders(id) on delete restrict,
    customer_id uuid not null references public.profiles(id) on delete restrict,
    amount numeric(12, 2) not null check (amount between 0.01 and 9999999999.99),
    currency text not null check (currency in ('USD', 'INR')),
    status text not null check (status in ('pending', 'succeeded', 'failed')),
    failure_reason text,
    client_request_id uuid not null,
    request_fingerprint bytea not null check (octet_length(request_fingerprint) = 32),
    created_at timestamptz not null default now() check (isfinite(created_at)),

    constraint payments_order_customer_currency_fkey
        foreign key (order_id, customer_id, currency)
        references public.orders(id, customer_id, currency) on delete restrict,
    constraint payments_customer_request_unique
        unique (customer_id, client_request_id),
    constraint payments_failure_reason_shape
        check (
            (status = 'failed' and (failure_reason is null or octet_length(btrim(failure_reason)) between 1 and 500))
            or (status in ('pending', 'succeeded') and failure_reason is null)
        )
);

create index payments_order_created_idx
    on public.payments (order_id, created_at desc);

create index payments_customer_created_idx
    on public.payments (customer_id, created_at desc);

create unique index payments_one_succeeded_per_order
    on public.payments (order_id)
    where status = 'succeeded';

alter table public.payments enable row level security;
alter table public.payments force row level security;

revoke all on public.payments from public, anon, authenticated;

create policy payments_select_own
    on public.payments
    for select
    to authenticated
    using (customer_id = (select auth.uid()));

grant select, insert on public.payments to shoppilot_api;

-- =====================================================================
-- 4. Create public.returns
-- =====================================================================

create table public.returns (
    id uuid primary key default gen_random_uuid(),
    order_id uuid not null references public.orders(id) on delete restrict,
    customer_id uuid not null references public.profiles(id) on delete restrict,
    ticket_id uuid references public.tickets(id) on delete restrict,
    reason text not null check (char_length(btrim(reason)) between 1 and 1000),
    status text not null default 'requested'
        check (status in ('requested', 'approved', 'rejected', 'completed')),
    inventory_disposition text not null default 'pending_inspection'
        check (inventory_disposition in ('pending_inspection', 'restocked', 'damaged_discarded')),
    restocked_at timestamptz check (restocked_at is null or isfinite(restocked_at)),
    client_request_id uuid not null,
    request_fingerprint bytea not null check (octet_length(request_fingerprint) = 32),
    created_at timestamptz not null default now() check (isfinite(created_at)),
    updated_at timestamptz not null default now() check (isfinite(updated_at)),

    constraint returns_order_customer_fkey
        foreign key (order_id, customer_id)
        references public.orders(id, customer_id) on delete restrict,
    constraint returns_ticket_customer_order_fkey
        foreign key (ticket_id, customer_id, order_id)
        references public.tickets(id, customer_id, order_id) on delete restrict,
    constraint returns_customer_request_unique
        unique (customer_id, client_request_id),
    constraint returns_restocked_at_shape
        check (
            (inventory_disposition = 'restocked' and restocked_at is not null)
            or (inventory_disposition <> 'restocked' and restocked_at is null)
        )
);

create unique index returns_one_active_per_order
    on public.returns (order_id)
    where status in ('requested', 'approved');

create index returns_order_created_idx
    on public.returns (order_id, created_at desc);

create index returns_customer_created_idx
    on public.returns (customer_id, created_at desc);

alter table public.returns enable row level security;
alter table public.returns force row level security;

revoke all on public.returns from public, anon, authenticated;

create policy returns_select_own
    on public.returns
    for select
    to authenticated
    using (customer_id = (select auth.uid()));

grant select, insert on public.returns to shoppilot_api;

-- =====================================================================
-- 5. Dual-currency policy & refund_decisions settlement extension
-- =====================================================================

-- 5a. Extend shoppilot_ticket.return_policies to support INR (<= 500.00
--     inclusive) alongside preserved historical USD policies.
do $$
declare
    currency_check text;
begin
    select c.conname into strict currency_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.return_policies'::regclass
      and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) = 'CHECK ((currency = ''USD''::text))';

    execute pg_catalog.format(
        'alter table shoppilot_ticket.return_policies drop constraint %I',
        currency_check
    );
end;
$$;

alter table shoppilot_ticket.return_policies
    add constraint return_policies_currency_check
        check (currency in ('USD', 'INR')),
    add constraint return_policies_inr_limit_check
        check (currency <> 'INR' or auto_approval_limit is null or auto_approval_limit <= 500.00),
    add constraint return_policies_id_origin_currency_unique
        unique (id, origin, currency);

-- 5b. Extend shoppilot_ticket.refund_decisions for settlement tracking
--     and currency consistency with orders and return_policies.
do $$
declare
    refund_currency_check text;
    refund_settlement_check text;
begin
    select c.conname into strict refund_currency_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.refund_decisions'::regclass
      and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) = 'CHECK ((currency = ''USD''::text))';

    select c.conname into strict refund_settlement_check
    from pg_catalog.pg_constraint c
    where c.conrelid = 'shoppilot_ticket.refund_decisions'::regclass
      and c.contype = 'c'
      and pg_catalog.pg_get_constraintdef(c.oid) = 'CHECK ((settlement = ''not_settled''::text))';

    execute pg_catalog.format(
        'alter table shoppilot_ticket.refund_decisions drop constraint %I, drop constraint %I',
        refund_currency_check,
        refund_settlement_check
    );
end;
$$;

alter table shoppilot_ticket.refund_decisions
    add column settled_at timestamptz,
    add column settlement_ref text,
    add constraint refund_decisions_currency_check
        check (currency in ('USD', 'INR')),
    add constraint refund_decisions_settlement_check
        check (settlement in ('not_settled', 'pending_settlement', 'settled', 'failed')),
    add constraint refund_decisions_settlement_shape
        check (
            (settled_at is null or isfinite(settled_at))
            and (settlement_ref is null or octet_length(btrim(settlement_ref)) between 1 and 200)
            and (
                (settlement = 'settled' and settled_at is not null and settlement_ref is not null
                 and disposition = 'internally_approved' and reserved_amount > 0)
                or (settlement <> 'settled' and settled_at is null)
            )
        ),
    add constraint refund_decisions_order_currency_fkey
        foreign key (order_id, currency)
        references public.orders(id, currency) on delete restrict,
    add constraint refund_decisions_policy_currency_fkey
        foreign key (policy_id, origin, currency)
        references shoppilot_ticket.return_policies(id, origin, currency) on delete restrict;

commit;
