"use client";

import { useState } from "react";
import { decisionActions, type DecisionAction, type EscalationDetail } from "@/lib/admin-escalations";
import { useAdminMutation } from "@/lib/admin-mutation";
import { normalizeReviewReason, validReviewReason } from "@/lib/admin-support";
import { ConfirmationDialog } from "../../confirmation-dialog";
import { WorkspaceRefresh } from "../../refresh";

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
  accountId: string; detail: Pick<EscalationDetail, "id" | "scope" | "proposal" | "review" | "refund"> | null;
}) {
  const mutation = useAdminMutation(accountId);
  const [selection, setSelection] = useState<{ action: DecisionAction; marker: string } | null>(null);
  const [reason, setReason] = useState("");
  const actions = detail ? decisionActions(detail.review) : [];
  const marker = detail?.proposal.fingerprint;
  const current = selection !== null && selection.marker === marker && actions.includes(selection.action);
  return (
    <section className="sp-card space-y-2">
      <h2 className="text-xl font-semibold">Human decision</h2>
      <WorkspaceRefresh resource="the escalation review" label="Refresh review" hasSnapshot={!!detail} />
      {!actions.length && <p>No decision is available for this review.</p>}
      <div className="flex flex-wrap gap-2">
        {actions.map((action) => <button className={`sp-button ${action === "approve" ? "sp-primary" : ""}`} key={action} type="button"
          disabled={mutation.busy || mutation.pending}
          onClick={() => {
            if (!marker) return;
            setSelection({ action, marker });
            setReason("");
          }}>{labels[action]}</button>)}
      </div>
      <p role="status" className={!mutation.busy && !mutation.notice ? "sr-only" : undefined}>
        {mutation.notice || (mutation.busy && "Submitting the decision…")}
      </p>
      {mutation.pending && <button className="sp-button" type="button" disabled={mutation.busy}
        onClick={mutation.retry}>Retry same request</button>}
      {selection && <ConfirmationDialog title={confirmation[selection.action]} confirmLabel={confirmation[selection.action]}
        disabled={!current || mutation.busy || mutation.pending || (selection.action === "reject" && !validReviewReason(reason))}
        onCancel={() => setSelection(null)} onSubmit={(event) => {
          event.preventDefault();
          if (!detail || !current || mutation.busy || mutation.pending ||
            (selection.action === "reject" && !validReviewReason(reason))) return;
          mutation.submit(`/admin/escalations/${detail.id}/${selection.action}`, {
            expected_fingerprint: selection.marker,
            ...(selection.action === "reject" ? { reason: normalizeReviewReason(reason) } : {}),
          });
          setSelection(null);
          setReason("");
        }}>
          {!current ? <p role="alert">This review changed. Close this dialog and review the current proposal.</p> :
            selection.action === "approve" ? <p>Review amount: <strong>{detail?.refund?.currency} {detail?.refund?.calculated_amount}</strong>.{" "}
              {detail?.scope === "commerce"
                ? "Approving will execute simulated refund settlement for this direct-commerce order."
                : "This is a synthetic internal reservation only. No payment will be sent or settled."}</p> :
              selection.action === "acknowledge" ? <p>Record review of the existing internal approval.
                This does not approve a new refund, create another reservation, settle payment, or complete fulfillment.</p> : (
                <label className="block">Private rejection reason (3–500 characters after normalization)
                  <textarea required maxLength={4000} className="sp-input block w-full" value={reason}
                    onChange={(event) => setReason(event.target.value)} />
                </label>
              )}
      </ConfirmationDialog>}
    </section>
  );
}
