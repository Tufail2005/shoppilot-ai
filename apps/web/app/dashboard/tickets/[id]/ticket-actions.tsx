"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { useAdminMutation } from "@/lib/admin-mutation";
import { handoffBlock, updateAdminTicket, type HandoffState } from "@/lib/admin-tickets";
import { normalizeAdminMessage, validAdminMessage } from "@/lib/admin-support";
import { ApiError } from "@/lib/api";
import { createClient } from "@/lib/supabase/browser";
import type { Ticket } from "@/lib/commerce";

const button = "rounded border px-3 py-1 disabled:opacity-50";
const reasons = [
  ["customer_followup", "Customer follow-up"],
  ["previous_processing_failed", "Previous processing failed"],
  ["handoff_complete", "Human handoff complete"],
] as const;
const messages = { reply: "Reply to customer", note: "Add internal note", clarify: "Request customer clarification" };
type Mode = keyof typeof messages;
type ReturnReason = typeof reasons[number][0];
type Confirmation = { action: "takeover" | "return-to-ai" | "resolved"; marker: string; inputId: string | null };

export function TicketActions({ accountId, ticketId, state }: {
  accountId: string; ticketId: string; state: HandoffState | null;
}) {
  const router = useRouter();
  const mutation = useAdminMutation(accountId);
  const base = `/admin/tickets/${ticketId}` as const;
  const dialog = useRef<HTMLDialogElement>(null);
  const patchRequest = useRef<AbortController | null>(null);
  const [updating, setUpdating] = useState(false);
  const [patchNotice, setPatchNotice] = useState("");
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const [reason, setReason] = useState<ReturnReason>(reasons[0][0]);
  const [draft, setDraft] = useState<{ mode: Mode; marker: string; content: string } | null>(null);
  const [priority, setPriority] = useState<Ticket["priority"] | null>(null);
  const owner = state?.assignment.admin_id === accountId;
  const canResolve = owner && state?.status === "in_progress" && state.resolution.allowed;
  const canReturn = state?.return_to_ai.eligible && !!state.return_to_ai.input_message_id;
  const locked = mutation.busy || mutation.pending || updating;
  const marker = state?.expected_state;
  const canConfirm = !!marker && confirmation?.marker === marker && (
    confirmation.action === "takeover" ? state?.takeover.eligible :
      confirmation.action === "return-to-ai" ? canReturn && confirmation.inputId === state?.return_to_ai.input_message_id : canResolve
  );

  useEffect(() => {
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) patchRequest.current?.abort();
    });
    return () => {
      data.subscription.unsubscribe();
      patchRequest.current?.abort();
    };
  }, [accountId]);

  function confirm(action: Confirmation["action"]) {
    if (!marker) return;
    setConfirmation({ action, marker, inputId: state?.return_to_ai.input_message_id ?? null });
    dialog.current?.showModal();
  }

  async function patch(update: { status?: "resolved"; priority?: Ticket["priority"] }) {
    if (locked || patchRequest.current) return;
    const controller = new AbortController();
    patchRequest.current = controller;
    setUpdating(true);
    setPatchNotice("");
    try {
      const { data: { session } } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (session?.user.id !== accountId) throw new ApiError(401);
      await updateAdminTicket(session.access_token, ticketId, update, controller.signal);
      if (!controller.signal.aborted) {
        setPriority(null);
        setPatchNotice("Ticket updated.");
      }
    } catch {
      if (!controller.signal.aborted) setPatchNotice("The update was not confirmed. Check the current ticket state.");
    } finally {
      if (patchRequest.current === controller) patchRequest.current = null;
      if (!controller.signal.aborted) {
        setUpdating(false);
        router.refresh();
      }
    }
  }

  return (
    <section className="space-y-3 rounded-xl border border-black/10 bg-white p-5">
      <h2 className="text-xl font-semibold">Ticket actions</h2>
      <button className="underline" type="button" onClick={() => router.refresh()}>Refresh ticket</button>
      {!state && <p role="alert">Handoff state is unavailable. Refresh to check current actions.</p>}
      {state && <>
        <div className="flex flex-wrap gap-2">
          {state.takeover.eligible && <button className={button} type="button" disabled={locked}
            onClick={() => confirm("takeover")}>Take over</button>}
          {canReturn && <button className={button} type="button" disabled={locked}
            onClick={() => confirm("return-to-ai")}>Return to AI</button>}
          {canResolve && <button className={button} type="button" disabled={locked}
            onClick={() => confirm("resolved")}>Resolve ticket</button>}
        </div>
        {!state.takeover.eligible && state.assignment.type === "ai" && <p>{handoffBlock(state.takeover.reason)}
          {state.takeover.reason === "pending_review" && <>
            {" "}<Link prefetch={false} className="underline" href="/dashboard/escalations">Open pending reviews</Link>
          </>}</p>}
        {state.assignment.type === "admin" && !canReturn && <p>Return to AI: {handoffBlock(state.return_to_ai.reason)}</p>}
        {owner && !state.resolution.allowed && <p>Resolution: {handoffBlock(state.resolution.blocked_reason)}</p>}
        {owner && state.status !== "closed" && <form className="flex flex-wrap items-end gap-2" onSubmit={(event) => {
          event.preventDefault();
          if (priority && priority !== state.priority) void patch({ priority });
        }}>
          <label className="grid gap-1">Priority
            <select className="rounded border p-1" value={priority ?? state.priority} disabled={locked}
              onChange={(event) => setPriority(event.target.value as Ticket["priority"])}>
              <option value="low">Low</option><option value="medium">Medium</option>
              <option value="high">High</option><option value="urgent">Urgent</option>
            </select>
          </label>
          <button className={button} disabled={locked || !priority || priority === state.priority}>Save priority</button>
        </form>}
        {state.reply.can_message && marker && <>
          <div className="flex flex-wrap gap-2">
            {(["reply", "note", "clarify"] as const).map((mode) => (
              (mode !== "clarify" || state.reply.can_request_reply) && <button className={button} type="button" disabled={locked}
                key={mode} onClick={() => setDraft({ mode, marker, content: "" })}>{messages[mode]}</button>
            ))}
          </div>
          {draft && !locked && <form className="space-y-2" onSubmit={(event) => {
            event.preventDefault();
            if (draft.marker !== marker || !validAdminMessage(draft.content) ||
              (draft.mode === "clarify" && !state.reply.can_request_reply)) return;
            mutation.submit(`${base}/messages`, {
              expected_state: draft.marker,
              visibility: draft.mode === "note" ? "internal" : "customer",
              content: normalizeAdminMessage(draft.content),
              request_reply: draft.mode === "clarify",
            });
            setDraft(null);
          }}>
            <label className="block">{draft.mode === "note" ? "Internal note (administrators only)" :
              draft.mode === "clarify" ? "Customer-visible clarification" : "Customer-visible reply"}
              <textarea required className="block w-full rounded border p-2" maxLength={3200} value={draft.content}
                onChange={(event) => setDraft({ ...draft, content: event.target.value })} />
            </label>
            {draft.marker !== marker && <p role="alert">The ticket changed. Start this action again with the current state.</p>}
            <button className={button} type="submit" disabled={draft.marker !== marker || !validAdminMessage(draft.content) ||
              (draft.mode === "clarify" && !state.reply.can_request_reply)}>
              {draft.mode === "note" ? "Save internal note" : draft.mode === "clarify" ? "Send clarification request" : "Send customer reply"}
            </button>
          </form>}
        </>}
      </>}
      {patchNotice && <p role="status">{patchNotice}</p>}
      {mutation.notice && <p role="status">{mutation.notice}</p>}
      {mutation.pending && <button className={button} type="button" disabled={mutation.busy}
        onClick={mutation.retry}>Retry same request</button>}
      <dialog ref={dialog} aria-labelledby="ticket-confirmation" className="m-auto w-[min(90vw,32rem)] rounded-xl bg-white p-5 backdrop:bg-black/50">
        {confirmation && <form className="space-y-3" onSubmit={(event) => {
          event.preventDefault();
          if (!canConfirm || locked) return;
          if (confirmation.action === "resolved") {
            void patch({ status: "resolved" });
          } else if (confirmation.action === "takeover") {
            mutation.submit(`${base}/takeover`, { expected_state: confirmation.marker });
          } else if (confirmation.inputId) {
            mutation.submit(`${base}/return-to-ai`, {
              expected_state: confirmation.marker, reason_code: reason, input_message_id: confirmation.inputId,
            });
          }
          dialog.current?.close();
          setConfirmation(null);
        }}>
          <h3 id="ticket-confirmation" className="text-xl font-semibold">{confirmation.action === "takeover" ?
            "Confirm takeover" : confirmation.action === "return-to-ai" ? "Confirm return to AI" : "Confirm resolution"}</h3>
          {!canConfirm ? <p role="alert">The ticket changed. Close this dialog and review the current state.</p> :
            confirmation.action === "takeover" ? <p>You will take ownership of this ticket. Taking over invalidates active AI work.</p> :
              confirmation.action === "resolved" ? <p>Record that this ticket has been resolved?</p> : <>
                <p>This starts a new nonfinancial investigation and processing generation. It does not resume an old financial workflow.
                  Previous decisions and reservations stay unchanged.</p>
                <p className="break-all">Authorized customer input: {confirmation.inputId}</p>
                <label className="grid gap-1">Return reason
                  <select className="rounded border p-1" value={reason} onChange={(event) => setReason(event.target.value as ReturnReason)}>
                    {reasons.map(([code, name]) => <option key={code} value={code}>{name}</option>)}
                  </select>
                </label>
              </>}
          <div className="flex flex-wrap gap-2">
            <button className={button} type="button" onClick={() => dialog.current?.close()}>Cancel</button>
            <button className={button} type="submit" disabled={!canConfirm || locked}>
              {confirmation.action === "takeover" ? "Confirm takeover" :
                confirmation.action === "return-to-ai" ? "Confirm return to AI" : "Confirm resolution"}
            </button>
          </div>
        </form>}
      </dialog>
    </section>
  );
}
