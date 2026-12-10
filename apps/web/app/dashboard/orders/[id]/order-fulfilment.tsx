"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { StatusBadge } from "@/app/components/commerce";
import { ApiError, authenticatedJson } from "@/lib/api";
import {
  advanceAdminOrderStatus,
  nextFulfilmentAction,
  statusLabel,
  type OrderDetail,
} from "@/lib/commerce";
import { createClient } from "@/lib/supabase/browser";
import { ConfirmationDialog } from "../../confirmation-dialog";

export function OrderFulfilment({
  accountId,
  orderId,
  initialStatus,
}: {
  accountId: string;
  orderId: string;
  initialStatus: string;
}) {
  const router = useRouter();
  const active = useRef<AbortController | null>(null);
  const [serverStatus, setServerStatus] = useState<{ base: string; current: string } | null>(null);
  const status = serverStatus && serverStatus.base === initialStatus ? serverStatus.current : initialStatus;
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: "success" | "error"; text: string } | null>(null);

  useEffect(() => () => {
    active.current?.abort();
  }, []);

  const action = nextFulfilmentAction(status);

  async function submitTransition() {
    if (!action || busy || active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setNotice(null);

    try {
      const { data: { session } } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (!session?.access_token || session.user.id !== accountId) {
        throw new ApiError(401);
      }

      const updated = await advanceAdminOrderStatus(
        session.access_token,
        orderId,
        action.targetStatus,
        controller.signal,
      );
      if (controller.signal.aborted) return;

      setServerStatus({ base: initialStatus, current: updated.status });
      setConfirming(false);
      setNotice({
        kind: "success",
        text: `Order status updated to ${statusLabel(updated.status)}.`,
      });
      router.refresh();
    } catch (error) {
      if (controller.signal.aborted) return;
      setConfirming(false);

      if (error instanceof ApiError && error.status === 409) {
        // Reconcile stale order state from the authoritative backend record.
        try {
          const { data: { session } } = await createClient().auth.getSession();
          if (session?.access_token && session.user.id === accountId && !controller.signal.aborted) {
            const fresh = await authenticatedJson<OrderDetail>(
              `/orders/${orderId}?include_customer_label=true`,
              session.access_token,
              { signal: controller.signal },
              true,
            );
            if (!controller.signal.aborted) {
              setServerStatus({ base: initialStatus, current: fresh.status });
            }
          }
        } catch {
          // router.refresh() below still refreshes server-rendered state.
        }
        setNotice({
          kind: "error",
          text: error.detail || "Order status changed before this update. Showing current status.",
        });
        router.refresh();
      } else if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        setNotice({ kind: "error", text: "Administrator access is no longer available." });
      } else if (error instanceof ApiError && error.status === 404) {
        setNotice({ kind: "error", text: "Order not found." });
      } else {
        setNotice({
          kind: "error",
          text: "Could not update order status. Please try again.",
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

  return (
    <section className="sp-card space-y-3" aria-label="Order Fulfilment">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-lg font-semibold">Fulfilment</h2>
        <StatusBadge value={status} />
      </div>

      {action ? (
        <div className="space-y-2">
          <p className="sp-muted text-sm">
            Advance this order to the next fulfilment stage.
          </p>
          <button
            type="button"
            className="sp-primary"
            disabled={busy}
            onClick={() => {
              if (busy) return;
              setNotice(null);
              setConfirming(true);
            }}
          >
            {busy ? "Updating…" : action.label}
          </button>
        </div>
      ) : (
        <p className="sp-muted text-sm">
          No further fulfilment actions are available for {statusLabel(status).toLowerCase()} orders.
        </p>
      )}

      {notice && (
        <p
          role={notice.kind === "error" ? "alert" : "status"}
          className={notice.kind === "error" ? "text-sm font-medium text-red-700" : "text-sm font-medium text-emerald-700"}
        >
          {notice.text}
        </p>
      )}

      {confirming && action && (
        <ConfirmationDialog
          title={action.confirmTitle}
          confirmLabel={busy ? "Updating…" : action.confirmLabel}
          disabled={busy}
          onCancel={() => {
            if (!busy) setConfirming(false);
          }}
          onSubmit={(event) => {
            event.preventDefault();
            void submitTransition();
          }}
        >
          <p className="text-sm">
            Change order status from <strong>{statusLabel(status)}</strong> to{" "}
            <strong>{statusLabel(action.targetStatus)}</strong>?
          </p>
        </ConfirmationDialog>
      )}
    </section>
  );
}
