"use client";

import { AlertTriangle, CheckCircle2, RefreshCw, RotateCcw, XCircle } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import { StatusBadge, Timestamp, commerceCard } from "@/app/components/commerce";
import { ConfirmationDialog } from "@/app/dashboard/confirmation-dialog";
import { ApiError } from "@/lib/api";
import {
  cancelCustomerOrder,
  createOrderCancelPayload,
  createOrderReturnPayload,
  getOrder,
  getOrderLifecycle,
  isOrderCancellable,
  isOrderReturnable,
  isUncertainPaymentError,
  requestCustomerReturn,
  statusLabel,
  validateOptionalCancelReason,
  validateRequiredReturnReason,
  type OrderCancelRequest,
  type OrderLifecycle,
  type OrderReturnRequest,
  type OrderSummary,
} from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { createClient } from "@/lib/supabase/browser";

type Notice = {
  kind: "success" | "error" | "warning";
  text: string;
};

export function OrderLifecyclePanel({
  initialOrder,
  initialLifecycle,
  initialLifecycleError = false,
  onOrderUpdated,
}: {
  initialOrder: OrderSummary;
  initialLifecycle: OrderLifecycle | null;
  initialLifecycleError?: boolean;
  onOrderUpdated?: (order: OrderSummary) => void;
}) {
  const router = useRouter();
  const [liveOrder, setLiveOrder] = useState<{ base: OrderSummary; current: OrderSummary } | null>(null);
  const order = liveOrder && liveOrder.base === initialOrder ? liveOrder.current : initialOrder;

  const [liveLifecycle, setLiveLifecycle] = useState<{
    base: OrderLifecycle | null;
    current: OrderLifecycle | null;
    error: boolean;
  } | null>(null);
  const lifecycle =
    liveLifecycle && liveLifecycle.base === initialLifecycle ? liveLifecycle.current : initialLifecycle;
  const lifecycleError =
    liveLifecycle && liveLifecycle.base === initialLifecycle ? liveLifecycle.error : initialLifecycleError;

  const [dialogMode, setDialogMode] = useState<"cancel" | "return" | null>(null);
  const [reasonInput, setReasonInput] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [reconciling, setReconciling] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [uncertainCancel, setUncertainCancel] = useState<OrderCancelRequest | null>(null);
  const [uncertainReturn, setUncertainReturn] = useState<OrderReturnRequest | null>(null);

  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const refreshAuthoritative = useCallback(
    async (signal?: AbortSignal) => {
      setReconciling(true);
      try {
        const {
          data: { session },
        } = await createClient().auth.getSession();
        if (!session?.access_token || signal?.aborted) return;

        const [freshOrder, freshLifecycle] = await Promise.all([
          getOrder(session.access_token, order.id, true, signal),
          getOrderLifecycle(session.access_token, order.id, true, signal, true).catch(() => null),
        ]);
        if (signal?.aborted) return;

        setLiveOrder({ base: initialOrder, current: freshOrder });
        onOrderUpdated?.(freshOrder);
        if (freshLifecycle) {
          setLiveLifecycle({ base: initialLifecycle, current: freshLifecycle, error: false });
        }
        router.refresh();
      } catch {
        // Keep current state; user can retry manually.
      } finally {
        if (!signal?.aborted) {
          setReconciling(false);
        }
      }
    },
    [initialLifecycle, initialOrder, onOrderUpdated, order.id, router],
  );

  const returns = lifecycle?.returns ?? [];
  const refunds = lifecycle?.refund_decisions ?? [];
  const cancellation = lifecycle?.cancellation ?? null;

  const canCancel = isOrderCancellable(order.status);
  const canReturn = isOrderReturnable(order.status, returns);

  async function submitCancel(retryExisting = false) {
    if (inFlightRef.current || busy) return;
    if (!retryExisting) {
      const err = validateOptionalCancelReason(reasonInput);
      if (err) {
        setValidationError(err);
        return;
      }
    }

    const payload = createOrderCancelPayload(
      reasonInput,
      retryExisting ? uncertainCancel : null,
    );

    const controller = new AbortController();
    abortRef.current = controller;
    inFlightRef.current = true;
    setBusy(true);
    setValidationError(null);
    setNotice(null);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (!session?.access_token) {
        router.push(`/login?redirectTo=${encodeURIComponent(`/orders/${order.id}`)}`);
        return;
      }

      const result = await cancelCustomerOrder(
        session.access_token,
        order.id,
        payload,
        controller.signal,
        true,
      );
      if (controller.signal.aborted) return;

      setUncertainCancel(null);
      setDialogMode(null);
      setReasonInput("");
      setLiveOrder({ base: initialOrder, current: result.order });
      onOrderUpdated?.(result.order);

      await refreshAuthoritative(controller.signal);

      if (!result.refund_decision) {
        setNotice({
          kind: "success",
          text: "Order cancelled. Reserved stock has been restored with no payment to refund.",
        });
      } else if (result.refund_decision.settlement === "settled") {
        setNotice({
          kind: "success",
          text: `Order cancelled and simulated refund of ${formatMoney(
            result.refund_decision.calculated_amount,
            result.refund_decision.currency,
          )} settled.`,
        });
      } else {
        setNotice({
          kind: "success",
          text: `Order cancelled. Simulated refund of ${formatMoney(
            result.refund_decision.calculated_amount,
            result.refund_decision.currency,
          )} is pending administrator review.`,
        });
      }
    } catch (err) {
      if (controller.signal.aborted) return;

      if (err instanceof ApiError && err.status === 401) {
        router.push(`/login?redirectTo=${encodeURIComponent(`/orders/${order.id}`)}`);
        return;
      }

      if (err instanceof ApiError && err.status === 409) {
        setUncertainCancel(null);
        setDialogMode(null);
        await refreshAuthoritative(controller.signal);
        setNotice({
          kind: "error",
          text: err.detail || "Order status changed before cancellation could complete.",
        });
        return;
      }

      if (isUncertainPaymentError(err)) {
        setUncertainCancel(payload);
        setDialogMode(null);
        setNotice({
          kind: "warning",
          text: "Connection interrupted before cancellation confirmation was received. Retry the same request or refresh order status.",
        });
        return;
      }

      setUncertainCancel(null);
      setNotice({
        kind: "error",
        text: err instanceof ApiError && err.detail ? err.detail : "Could not cancel order.",
      });
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      inFlightRef.current = false;
      if (!controller.signal.aborted) {
        setBusy(false);
      }
    }
  }

  async function submitReturn(retryExisting = false) {
    if (inFlightRef.current || busy) return;
    if (!retryExisting) {
      const err = validateRequiredReturnReason(reasonInput);
      if (err) {
        setValidationError(err);
        return;
      }
    }

    const payload = createOrderReturnPayload(
      reasonInput,
      retryExisting ? uncertainReturn : null,
    );

    const controller = new AbortController();
    abortRef.current = controller;
    inFlightRef.current = true;
    setBusy(true);
    setValidationError(null);
    setNotice(null);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (!session?.access_token) {
        router.push(`/login?redirectTo=${encodeURIComponent(`/orders/${order.id}`)}`);
        return;
      }

      const result = await requestCustomerReturn(
        session.access_token,
        order.id,
        payload,
        controller.signal,
        true,
      );
      if (controller.signal.aborted) return;

      setUncertainReturn(null);
      setDialogMode(null);
      setReasonInput("");
      setLiveOrder({ base: initialOrder, current: result.order });
      onOrderUpdated?.(result.order);

      await refreshAuthoritative(controller.signal);

      if (result.refund_decision.settlement === "settled") {
        setNotice({
          kind: "success",
          text: `Return submitted and simulated refund of ${formatMoney(
            result.refund_decision.calculated_amount,
            result.refund_decision.currency,
          )} settled. Returned items remain pending inspection.`,
        });
      } else {
        setNotice({
          kind: "success",
          text: `Return submitted. Simulated refund of ${formatMoney(
            result.refund_decision.calculated_amount,
            result.refund_decision.currency,
          )} is pending administrator review.`,
        });
      }
    } catch (err) {
      if (controller.signal.aborted) return;

      if (err instanceof ApiError && err.status === 401) {
        router.push(`/login?redirectTo=${encodeURIComponent(`/orders/${order.id}`)}`);
        return;
      }

      if (err instanceof ApiError && err.status === 409) {
        setUncertainReturn(null);
        setDialogMode(null);
        await refreshAuthoritative(controller.signal);
        setNotice({
          kind: "error",
          text: err.detail || "Order is not eligible for return in its current state.",
        });
        return;
      }

      if (isUncertainPaymentError(err)) {
        setUncertainReturn(payload);
        setDialogMode(null);
        setNotice({
          kind: "warning",
          text: "Connection interrupted before return confirmation was received. Retry the same request or refresh order status.",
        });
        return;
      }

      setUncertainReturn(null);
      setNotice({
        kind: "error",
        text: err instanceof ApiError && err.detail ? err.detail : "Could not submit return request.",
      });
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      inFlightRef.current = false;
      if (!controller.signal.aborted) {
        setBusy(false);
      }
    }
  }

  return (
    <section className={commerceCard} aria-labelledby="order-lifecycle-heading">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="order-lifecycle-heading" className="text-lg font-semibold">
          Cancellation, Return &amp; Refund Status
        </h2>
        <button
          type="button"
          className="sp-button text-xs"
          disabled={reconciling || busy}
          onClick={() => void refreshAuthoritative()}
        >
          <RefreshCw className={`h-3.5 w-3.5 ${reconciling ? "animate-spin" : ""}`} />
          {reconciling ? "Refreshing…" : "Refresh lifecycle"}
        </button>
      </div>

      <p className="sp-muted text-xs">
        Simulated commerce environment: all refund approvals and settlements are simulated. Approval does not imply settlement until settlement status is Settled.
      </p>

      {notice && (
        <div
          role={notice.kind === "error" ? "alert" : "status"}
          className={`flex items-start gap-2 rounded-lg border p-3 text-sm ${
            notice.kind === "success"
              ? "border-emerald-200 bg-emerald-50 text-emerald-900"
              : notice.kind === "warning"
                ? "border-amber-200 bg-amber-50 text-amber-900"
                : "border-red-200 bg-red-50 text-red-900"
          }`}
        >
          {notice.kind === "success" ? (
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
          ) : notice.kind === "warning" ? (
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          ) : (
            <XCircle className="mt-0.5 h-4 w-4 shrink-0" />
          )}
          <span>{notice.text}</span>
        </div>
      )}

      {uncertainCancel && (
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="sp-button"
            disabled={busy}
            onClick={() => void submitCancel(true)}
          >
            {busy ? "Retrying…" : "Retry same cancellation request"}
          </button>
        </div>
      )}

      {uncertainReturn && (
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="sp-button"
            disabled={busy}
            onClick={() => void submitReturn(true)}
          >
            {busy ? "Retrying…" : "Retry same return request"}
          </button>
        </div>
      )}

      {(canCancel || canReturn) && (
        <div className="flex flex-wrap gap-2 pt-1">
          {canCancel && (
            <button
              type="button"
              className="sp-button"
              disabled={busy}
              onClick={() => {
                setReasonInput("");
                setValidationError(null);
                setDialogMode("cancel");
              }}
            >
              Cancel Order
            </button>
          )}
          {canReturn && (
            <button
              type="button"
              className="sp-button"
              disabled={busy}
              onClick={() => {
                setReasonInput("");
                setValidationError(null);
                setDialogMode("return");
              }}
            >
              <RotateCcw className="h-4 w-4" />
              Request Return
            </button>
          )}
        </div>
      )}

      {lifecycleError && !lifecycle && (
        <p className="sp-muted text-sm">Could not load cancellation, return, or refund records.</p>
      )}

      {cancellation && (
        <div className="space-y-1 border-t border-[var(--line)] pt-3 text-sm">
          <p className="font-semibold">Cancellation record</p>
          <p className="sp-muted text-xs">
            Cancelled: <Timestamp value={cancellation.created_at} />
          </p>
          {cancellation.reason && <p className="text-xs">Reason: {cancellation.reason}</p>}
        </div>
      )}

      {returns.length > 0 && (
        <div className="space-y-2 border-t border-[var(--line)] pt-3 text-sm">
          <p className="font-semibold">Return requests</p>
          <ul className="space-y-2">
            {returns.map((ret) => (
              <li key={ret.id} className="rounded-lg border border-[var(--line)] p-3 text-xs space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium">Return {ret.id.slice(0, 8)}</span>
                  <div className="flex flex-wrap gap-1.5">
                    <StatusBadge value={ret.status} />
                    <span className="sp-badge" data-status={ret.inventory_disposition}>
                      Inspection: {statusLabel(ret.inventory_disposition)}
                    </span>
                  </div>
                </div>
                <p>Reason: {ret.reason}</p>
                <p className="sp-muted">
                  Requested: <Timestamp value={ret.created_at} />
                </p>
                {ret.restocked_at && (
                  <p className="sp-muted">
                    Restocked: <Timestamp value={ret.restocked_at} />
                  </p>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {refunds.length > 0 && (
        <div className="space-y-2 border-t border-[var(--line)] pt-3 text-sm">
          <p className="font-semibold">Simulated refund decisions</p>
          <ul className="space-y-2">
            {refunds.map((refund) => (
              <li key={refund.id} className="rounded-lg border border-[var(--line)] p-3 text-xs space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold tabular-nums">
                    {formatMoney(refund.calculated_amount, refund.currency)} ({refund.currency})
                  </span>
                  <div className="flex flex-wrap gap-1.5">
                    <span className="sp-badge" data-status={refund.disposition}>
                      Approval: {statusLabel(refund.disposition)}
                    </span>
                    <span className="sp-badge" data-status={refund.settlement}>
                      Settlement: {statusLabel(refund.settlement)}
                    </span>
                  </div>
                </div>
                <p className="sp-muted">
                  Decided: <Timestamp value={refund.decided_at} />
                </p>
                {refund.settled_at && (
                  <p className="sp-muted">
                    Settled (simulated): <Timestamp value={refund.settled_at} />
                  </p>
                )}
                {refund.settlement_ref && (
                  <p className="sp-muted break-all">
                    Settlement ref: <code>{refund.settlement_ref}</code>
                  </p>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {dialogMode === "cancel" && (
        <ConfirmationDialog
          title="Confirm order cancellation"
          confirmLabel={busy ? "Cancelling…" : "Confirm Cancel Order"}
          disabled={busy}
          onCancel={() => {
            if (!busy) setDialogMode(null);
          }}
          onSubmit={(event) => {
            event.preventDefault();
            void submitCancel(false);
          }}
        >
          <p className="text-sm">
            {order.status === "confirmed"
              ? "Cancelling this paid order will restore reserved stock immediately. Simulated refunds within the currency auto-approval limit settle automatically; higher amounts require administrator approval."
              : "Cancelling this pending order will release reserved stock immediately with no payment refund."}
          </p>
          <label className="block space-y-1 text-sm">
            <span>Cancellation reason (optional, max 500 bytes)</span>
            <textarea
              className="sp-input block w-full"
              rows={3}
              maxLength={500}
              value={reasonInput}
              onChange={(event) => {
                setReasonInput(event.target.value);
                setValidationError(null);
              }}
              placeholder="Optional reason for cancelling this order"
            />
          </label>
          {validationError && (
            <p role="alert" className="text-xs font-medium text-red-700">
              {validationError}
            </p>
          )}
        </ConfirmationDialog>
      )}

      {dialogMode === "return" && (
        <ConfirmationDialog
          title="Confirm whole-order return request"
          confirmLabel={busy ? "Submitting…" : "Confirm Request Return"}
          disabled={busy}
          onCancel={() => {
            if (!busy) setDialogMode(null);
          }}
          onSubmit={(event) => {
            event.preventDefault();
            void submitReturn(false);
          }}
        >
          <p className="text-sm">
            Whole-order returns apply to all items in this delivered order. Simulated refunds are processed according to policy thresholds, and returned items remain pending physical inspection before any restocking.
          </p>
          <label className="block space-y-1 text-sm">
            <span>Return reason (required, 1–1,000 characters)</span>
            <textarea
              required
              className="sp-input block w-full"
              rows={3}
              maxLength={1000}
              value={reasonInput}
              onChange={(event) => {
                setReasonInput(event.target.value);
                setValidationError(null);
              }}
              placeholder="Describe why you are returning this order"
            />
          </label>
          {validationError && (
            <p role="alert" className="text-xs font-medium text-red-700">
              {validationError}
            </p>
          )}
        </ConfirmationDialog>
      )}
    </section>
  );
}
