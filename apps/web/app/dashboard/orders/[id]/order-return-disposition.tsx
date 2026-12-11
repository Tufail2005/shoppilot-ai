"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { StatusBadge, Timestamp, commerceCard } from "@/app/components/commerce";
import { ConfirmationDialog } from "@/app/dashboard/confirmation-dialog";
import { ApiError } from "@/lib/api";
import {
  disposeAdminReturn,
  getOrderLifecycle,
  statusLabel,
  type OrderLifecycle,
  type ReturnRecord,
} from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { createClient } from "@/lib/supabase/browser";

export function OrderReturnDisposition({
  accountId,
  orderId,
  initialLifecycle,
}: {
  accountId: string;
  orderId: string;
  initialLifecycle: OrderLifecycle | null;
}) {
  const router = useRouter();
  const active = useRef<AbortController | null>(null);
  const [liveLifecycle, setLiveLifecycle] = useState<{
    base: OrderLifecycle | null;
    current: OrderLifecycle | null;
  } | null>(null);
  const lifecycle =
    liveLifecycle && liveLifecycle.base === initialLifecycle ? liveLifecycle.current : initialLifecycle;

  const [pendingAction, setPendingAction] = useState<{
    returnRecord: ReturnRecord;
    disposition: "restocked" | "damaged_discarded";
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: "success" | "error"; text: string } | null>(null);

  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );

  async function refreshLifecycle(signal?: AbortSignal) {
    const {
      data: { session },
    } = await createClient().auth.getSession();
    if (!session?.access_token || session.user.id !== accountId || signal?.aborted) return;
    const fresh = await getOrderLifecycle(session.access_token, orderId, false, signal, true);
    if (!signal?.aborted) {
      setLiveLifecycle({ base: initialLifecycle, current: fresh });
    }
  }

  async function submitDisposition() {
    if (!pendingAction || busy || active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setNotice(null);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (!session?.access_token || session.user.id !== accountId) {
        throw new ApiError(401);
      }

      const updated = await disposeAdminReturn(
        session.access_token,
        pendingAction.returnRecord.id,
        pendingAction.disposition,
        controller.signal,
        true,
      );
      if (controller.signal.aborted) return;

      await refreshLifecycle(controller.signal).catch(() => null);
      setPendingAction(null);
      setNotice({
        kind: "success",
        text:
          updated.inventory_disposition === "restocked"
            ? "Return marked restocked and inventory incremented once."
            : "Return marked damaged / discarded with no inventory change.",
      });
      router.refresh();
    } catch (error) {
      if (controller.signal.aborted) return;
      setPendingAction(null);

      if (error instanceof ApiError && error.status === 409) {
        await refreshLifecycle(controller.signal).catch(() => null);
        setNotice({
          kind: "error",
          text: error.detail || "Return state changed concurrently. Showing latest authoritative state.",
        });
        router.refresh();
      } else if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        setNotice({ kind: "error", text: "Administrator access is no longer available." });
      } else {
        setNotice({
          kind: "error",
          text: error instanceof ApiError && error.detail ? error.detail : "Could not record return disposition.",
        });
      }
    } finally {
      if (active.current === controller) {
        active.current = null;
      }
      if (!controller.signal.aborted) {
        setBusy(false);
      }
    }
  }

  const returns = lifecycle?.returns ?? [];
  const refunds = lifecycle?.refund_decisions ?? [];
  const cancellation = lifecycle?.cancellation ?? null;

  if (!cancellation && returns.length === 0 && refunds.length === 0) {
    return null;
  }

  return (
    <section className={commerceCard} aria-label="Returns and Refunds">
      <h2 className="text-lg font-semibold">Cancellation, Returns &amp; Refunds</h2>
      <p className="sp-muted text-xs">
        Simulated financial operations. Physical return inspection is independent of refund settlement.
      </p>

      {notice && (
        <p
          role={notice.kind === "error" ? "alert" : "status"}
          className={notice.kind === "error" ? "text-sm font-medium text-red-700" : "text-sm font-medium text-emerald-700"}
        >
          {notice.text}
        </p>
      )}

      {cancellation && (
        <div className="border-t border-[var(--line)] pt-2 text-xs space-y-1">
          <p className="font-semibold">Cancelled</p>
          <p className="sp-muted">
            <Timestamp value={cancellation.created_at} />
          </p>
          {cancellation.reason && <p>Reason: {cancellation.reason}</p>}
        </div>
      )}

      {refunds.length > 0 && (
        <div className="border-t border-[var(--line)] pt-2 space-y-2 text-xs">
          <p className="font-semibold">Refund decisions</p>
          {refunds.map((refund) => (
            <div key={refund.id} className="rounded border border-[var(--line)] p-2 space-y-1">
              <div className="flex flex-wrap items-center justify-between gap-1">
                <span className="font-medium tabular-nums">
                  {formatMoney(refund.calculated_amount, refund.currency)} ({refund.currency})
                </span>
                <span className="sp-badge" data-status={refund.settlement}>
                  Settlement: {statusLabel(refund.settlement)}
                </span>
              </div>
              <p>Approval: {statusLabel(refund.disposition)}</p>
              {refund.settlement_ref && (
                <p className="sp-muted break-all">
                  Ref: <code>{refund.settlement_ref}</code>
                </p>
              )}
              {refund.escalation_id && (
                <Link
                  href={`/dashboard/escalations/${refund.escalation_id}`}
                  prefetch={false}
                  className="inline-block font-medium text-[var(--accent)] hover:underline"
                >
                  Open escalation review
                </Link>
              )}
            </div>
          ))}
        </div>
      )}

      {returns.length > 0 && (
        <div className="border-t border-[var(--line)] pt-2 space-y-2 text-xs">
          <p className="font-semibold">Return inspection</p>
          {returns.map((ret) => {
            const canDispose =
              ret.inventory_disposition === "pending_inspection" &&
              (ret.status === "requested" || ret.status === "approved" || ret.status === "completed");
            return (
              <div key={ret.id} className="rounded border border-[var(--line)] p-2 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-1">
                  <StatusBadge value={ret.status} />
                  <span className="sp-badge" data-status={ret.inventory_disposition}>
                    {statusLabel(ret.inventory_disposition)}
                  </span>
                </div>
                <p>Reason: {ret.reason}</p>
                {ret.restocked_at && (
                  <p className="sp-muted">
                    Restocked: <Timestamp value={ret.restocked_at} />
                  </p>
                )}
                {canDispose && (
                  <div className="flex flex-wrap gap-2 pt-1">
                    <button
                      type="button"
                      className="sp-button sp-primary"
                      disabled={busy}
                      onClick={() => setPendingAction({ returnRecord: ret, disposition: "restocked" })}
                    >
                      Mark Restocked
                    </button>
                    <button
                      type="button"
                      className="sp-button"
                      disabled={busy}
                      onClick={() => setPendingAction({ returnRecord: ret, disposition: "damaged_discarded" })}
                    >
                      Mark Damaged / Discarded
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {pendingAction && (
        <ConfirmationDialog
          title={
            pendingAction.disposition === "restocked"
              ? "Confirm return restock"
              : "Confirm damaged / discarded disposition"
          }
          confirmLabel={
            busy
              ? "Saving…"
              : pendingAction.disposition === "restocked"
                ? "Mark Restocked"
                : "Mark Damaged / Discarded"
          }
          disabled={busy}
          onCancel={() => {
            if (!busy) setPendingAction(null);
          }}
          onSubmit={(event) => {
            event.preventDefault();
            void submitDisposition();
          }}
        >
          <p className="text-sm">
            {pendingAction.disposition === "restocked"
              ? "Marking this return restocked will atomically increment product stock once and finalize inspection."
              : "Marking this return damaged / discarded will finalize inspection with no stock increment."}
          </p>
        </ConfirmationDialog>
      )}
    </section>
  );
}
