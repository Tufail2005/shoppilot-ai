"use client";

import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { decisionActions, type DecisionAction, type EscalationDetail } from "@/lib/admin-escalations";
import { useAdminMutation } from "@/lib/admin-mutation";
import { normalizeReviewReason, validReviewReason } from "@/lib/admin-support";

const labels = {
  approve: "Approve",
  reject: "Reject",
  acknowledge: "Acknowledge",
};
const confirmation = {
  approve: "Confirm approval",
  reject: "Confirm rejection",
  acknowledge: "Confirm acknowledgement",
};

export function EscalationDecision({ accountId, detail }: {
  accountId: string; detail: Pick<EscalationDetail, "id" | "proposal" | "review" | "refund"> | null;
}) {
  const router = useRouter();
  const mutation = useAdminMutation(accountId);
  const dialog = useRef<HTMLDialogElement>(null);
  const [selection, setSelection] = useState<{ action: DecisionAction; marker: string } | null>(null);
  const [reason, setReason] = useState("");
  const actions = detail ? decisionActions(detail.review) : [];
  const marker = detail?.proposal.fingerprint;
  const current = selection !== null && selection.marker === marker && actions.includes(selection.action);
  return (
    <section className="space-y-2 rounded-xl border border-black/10 bg-white p-5">
      <h2 className="text-xl font-semibold">Human decision</h2>
      <button className="underline" type="button" onClick={() => router.refresh()}>Refresh review</button>
      {!actions.length && <p>No decision is available for this review.</p>}
      <div className="flex flex-wrap gap-2">
        {actions.map((action) => <button className="rounded border px-3 py-1 disabled:opacity-50" key={action} type="button"
          disabled={mutation.busy || mutation.pending}
          onClick={() => {
            if (!marker) return;
            setSelection({ action, marker });
            setReason("");
            dialog.current?.showModal();
          }}>{labels[action]}</button>)}
      </div>
      {mutation.notice && <p role="status">{mutation.notice}</p>}
      {mutation.pending && <button className="rounded border px-3 py-1" type="button" disabled={mutation.busy}
        onClick={mutation.retry}>Retry same request</button>}
      <dialog ref={dialog} aria-labelledby="decision-title" className="m-auto w-[min(90vw,32rem)] rounded-xl bg-white p-5 backdrop:bg-black/50">
        {selection && <form className="space-y-3" onSubmit={(event) => {
          event.preventDefault();
          if (!detail || !current || (selection.action === "reject" && !validReviewReason(reason))) return;
          mutation.submit(`/admin/escalations/${detail.id}/${selection.action}`, {
            expected_fingerprint: selection.marker,
            ...(selection.action === "reject" ? { reason: normalizeReviewReason(reason) } : {}),
          });
          dialog.current?.close();
          setSelection(null);
          setReason("");
        }}>
          <h3 id="decision-title" className="text-xl font-semibold">{confirmation[selection.action]}</h3>
          {!current ? <p role="alert">This review changed. Close this dialog and review the current proposal.</p> :
            selection.action === "approve" ? <p>Review amount: <strong>{detail?.refund?.currency} {detail?.refund?.calculated_amount}</strong>.
              This is a synthetic internal reservation only. No payment will be sent or settled.</p> :
              selection.action === "acknowledge" ? <p>Record review of the existing internal approval.
                This does not approve a new refund, create another reservation, settle payment, or complete fulfillment.</p> : (
                <label className="block">Private rejection reason (3–500 characters after normalization)
                  <textarea required maxLength={4000} className="block w-full rounded border p-2" value={reason}
                    onChange={(event) => setReason(event.target.value)} />
                </label>
              )}
          <div className="flex flex-wrap gap-3">
            <button className="rounded border px-3 py-1" type="button" onClick={() => dialog.current?.close()}>Cancel</button>
            <button className="rounded border px-3 py-1 disabled:opacity-50" type="submit"
              disabled={!current || mutation.busy || mutation.pending || (selection.action === "reject" && !validReviewReason(reason))}>
              {confirmation[selection.action]}
            </button>
          </div>
        </form>}
      </dialog>
    </section>
  );
}
