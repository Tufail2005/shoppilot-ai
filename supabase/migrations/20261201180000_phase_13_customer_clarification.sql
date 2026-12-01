begin;

create or replace function shoppilot_ticket.processing_status(subject uuid,target uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare t public.tickets%rowtype; j shoppilot_ticket.jobs%rowtype; m public.ticket_messages%rowtype;
        human_clarification jsonb;
begin
    if not shoppilot_ticket.lock_customer(subject) then return jsonb_build_object('error','forbidden'); end if;
    select * into t from public.tickets tk where tk.id=target and tk.customer_id=processing_status.subject for share;
    if not found then return jsonb_build_object('error','not_found'); end if;
    select * into j from shoppilot_ticket.jobs where ticket_id=target order by generation desc limit 1;
    if t.status='waiting_customer' and t.assigned_to_type='admin' and t.assigned_admin_id is not null then
        select jsonb_build_object('id', prompt.id, 'content', prompt.content)
        into human_clarification
        from public.ticket_messages prompt
        where prompt.id=t.human_clarification_id and prompt.ticket_id=t.id
          and prompt.sender_type='admin' and prompt.sender_id=t.assigned_admin_id
          and not prompt.is_internal
          and not exists (select 1 from public.ticket_messages reply
                          where reply.in_reply_to_message_id=prompt.id);
    elsif j.outcome='waiting_customer' and t.status='waiting_customer' and t.assigned_to_type='ai' then
        select * into m from public.ticket_messages where ai_job_id=j.id and not is_internal;
    end if;
    return jsonb_build_object(
        'state',case
            when t.assigned_to_type<>'ai' or t.status not in ('open','in_progress') then 'idle'
            when j.status='running' and j.lease_expires_at>clock_timestamp() then 'processing'
            when j.status in ('queued','running') then 'queued'
            when j.status in ('failed','cancelled') then 'paused'
            else 'idle' end,
        'clarification_id',m.id,'reply_kind',m.clarification_kind)
        || case when human_clarification is null then '{}'::jsonb
                else jsonb_build_object('human_clarification',human_clarification) end;
end;
$$;

commit;
