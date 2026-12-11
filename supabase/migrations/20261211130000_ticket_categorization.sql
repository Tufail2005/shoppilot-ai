-- Phase 27 (T-27.1): Persist structured issue categorization on public.tickets.
begin;

alter table public.tickets
    add column if not exists category text not null default 'general'
    check (category in (
        'cancellation',
        'return_refund',
        'damaged_item',
        'order_inquiry',
        'policy_question',
        'general'
    ));

commit;
