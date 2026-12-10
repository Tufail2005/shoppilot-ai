"use client";

import { AlertTriangle, CheckCircle2, Clock, CreditCard, RefreshCw, XCircle } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import { StatusBadge, Timestamp, commerceCard } from "@/app/components/commerce";
import { ApiError } from "@/lib/api";
import {
  createPaymentAttemptPayload,
  formatCountdown,
  getOrder,
  getRemainingExpiryMs,
  isOrderPayable,
  isUncertainPaymentError,
  listOrderPayments,
  simulateOrderPayment,
  statusLabel,
  type OrderSummary,
  type PaymentAttempt,
  type PaymentOutcome,
  type PaymentSimulateRequest,
} from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { createClient } from "@/lib/supabase/browser";

type Notice = {
  kind: "success" | "error" | "warning";
  text: string;
};

export function OrderPaymentPanel({
  initialOrder,
  initialPayments = [],
  initialPaymentsError = false,
  onOrderUpdated,
  resumeHref,
  showHistoryWhenEmpty = true,
}: {
  initialOrder: OrderSummary;
  initialPayments?: PaymentAttempt[];
  initialPaymentsError?: boolean;
  onOrderUpdated?: (order: OrderSummary) => void;
  resumeHref?: string;
  showHistoryWhenEmpty?: boolean;
}) {
  const router = useRouter();
  const [liveOrder, setLiveOrder] = useState<{ base: OrderSummary; current: OrderSummary } | null>(null);
  const order = liveOrder && liveOrder.base === initialOrder ? liveOrder.current : initialOrder;
  const [livePayments, setLivePayments] = useState<{
    base: PaymentAttempt[];
    items: PaymentAttempt[];
    error: boolean;
  } | null>(null);
  const payments = livePayments && livePayments.base === initialPayments ? livePayments.items : initialPayments;
  const paymentsError =
    livePayments && livePayments.base === initialPayments ? livePayments.error : initialPaymentsError;
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [busy, setBusy] = useState(false);
  const [reconciling, setReconciling] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [uncertainAttempt, setUncertainAttempt] = useState<PaymentSimulateRequest | null>(null);

  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const reconciledZeroRef = useRef(false);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const remainingMs = getRemainingExpiryMs(order.expires_at, nowMs);
  const isPending = order.status === "pending";
  const isExpiredOnClock = isPending && remainingMs !== null && remainingMs <= 0;
  const payable = isOrderPayable(order.status, order.expires_at, nowMs);

  const reconcileOrderAndHistory = useCallback(async (signal?: AbortSignal) => {
    setReconciling(true);
    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();
      if (!session?.access_token || signal?.aborted) return;

      const [freshOrder, freshPayments] = await Promise.all([
        getOrder(session.access_token, order.id, true, signal),
        listOrderPayments(session.access_token, order.id, signal, true).catch(() => null),
      ]);
      if (signal?.aborted) return;

      setLiveOrder({ base: initialOrder, current: freshOrder });
      onOrderUpdated?.(freshOrder);
      if (freshPayments) {
        setLivePayments({ base: initialPayments, items: freshPayments.items, error: false });
      }
      router.refresh();
    } catch {
      // Keep current state if reconciliation fails; user can retry manually.
    } finally {
      if (!signal?.aborted) {
        setReconciling(false);
      }
    }
  }, [initialOrder, initialPayments, onOrderUpdated, order.id, router]);

  // Countdown tick + tab visibility / focus sync.
  useEffect(() => {
    if (!isPending || !order.expires_at) return;

    const updateNow = () => setNowMs(Date.now());

    const intervalId = window.setInterval(updateNow, 1000);
    const onVisibility = () => {
      if (document.visibilityState === "visible") {
        updateNow();
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("focus", updateNow);

    return () => {
      window.clearInterval(intervalId);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("focus", updateNow);
    };
  }, [isPending, order.expires_at]);

  // Reconcile authoritative state once when the countdown reaches zero.
  useEffect(() => {
    if (!isExpiredOnClock || reconciledZeroRef.current) return;
    reconciledZeroRef.current = true;
    const controller = new AbortController();
    void reconcileOrderAndHistory(controller.signal);
    return () => controller.abort();
  }, [isExpiredOnClock, reconcileOrderAndHistory]);

  async function submitPayment(outcome: PaymentOutcome, retryExisting = false) {
    if (inFlightRef.current || busy) return;
    if (!payable && !retryExisting) return;

    const payload = createPaymentAttemptPayload(
      outcome,
      retryExisting ? uncertainAttempt : null,
    );

    const controller = new AbortController();
    abortRef.current = controller;
    inFlightRef.current = true;
    setBusy(true);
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

      const result = await simulateOrderPayment(
        session.access_token,
        order.id,
        payload,
        controller.signal,
        true,
      );
      if (controller.signal.aborted) return;

      setUncertainAttempt(null);
      setLiveOrder({ base: initialOrder, current: result.order });
      onOrderUpdated?.(result.order);

      const history = await listOrderPayments(
        session.access_token,
        order.id,
        controller.signal,
        true,
      ).catch(() => null);
      if (!controller.signal.aborted && history) {
        setLivePayments({ base: initialPayments, items: history.items, error: false });
      }

      if (result.payment.status === "succeeded") {
        setNotice({
          kind: "success",
          text: "Payment succeeded (simulated). Your order is now confirmed.",
        });
      } else {
        setNotice({
          kind: "error",
          text: `Simulated payment failed${
            result.payment.failure_reason ? `: ${result.payment.failure_reason}` : ""
          }. Your order remains pending—you can retry before expiry.`,
        });
      }
      router.refresh();
    } catch (err) {
      if (controller.signal.aborted) return;

      if (err instanceof ApiError && err.status === 401) {
        router.push(`/login?redirectTo=${encodeURIComponent(`/orders/${order.id}`)}`);
        return;
      }

      if (err instanceof ApiError && err.status === 409) {
        setUncertainAttempt(null);
        await reconcileOrderAndHistory(controller.signal);
        setNotice({
          kind: "error",
          text: err.detail || "Order status changed or reservation expired. Showing current status.",
        });
        return;
      }

      if (isUncertainPaymentError(err)) {
        setUncertainAttempt(payload);
        setNotice({
          kind: "warning",
          text: "Connection interrupted before payment confirmation was received. Retry the same attempt or refresh order status.",
        });
        return;
      }

      setUncertainAttempt(null);
      setNotice({
        kind: "error",
        text:
          err instanceof ApiError && err.detail
            ? err.detail
            : "Could not submit simulated payment. Please try again.",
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

  const currency = order.currency ?? "INR";

  return (
    <div className="space-y-4">
      <section className={commerceCard} aria-labelledby="simulated-payment-heading">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="space-y-1">
            <h2 id="simulated-payment-heading" className="text-lg font-semibold">
              Simulated Payment
            </h2>
            <p className="sp-muted text-xs">
              Simulated checkout only. No card details, banking credentials, or real payment information are collected.
            </p>
          </div>
          <p className="text-base font-semibold tabular-nums" data-testid="payment-order-total">
            {formatMoney(order.total, currency)}
          </p>
        </div>

        {isPending && (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--canvas)] px-3 py-2 text-sm">
            <div className="flex items-center gap-2">
              <Clock size={16} className="text-[var(--accent)]" aria-hidden />
              {remainingMs === null ? (
                <span className="sp-muted">Reservation expiry unavailable; server enforces expiry.</span>
              ) : remainingMs > 0 ? (
                <span>
                  Reservation expires in{" "}
                  <strong className="tabular-nums" data-testid="expiry-countdown">
                    {formatCountdown(remainingMs)}
                  </strong>
                  {order.expires_at && (
                    <span className="sp-muted ml-2 text-xs">
                      (<Timestamp value={order.expires_at} />)
                    </span>
                  )}
                </span>
              ) : (
                <span className="font-medium text-amber-800" data-testid="expiry-countdown">
                  {reconciling
                    ? "Reservation window elapsed. Checking order status..."
                    : "Reservation window elapsed. Payment disabled pending server reconciliation."}
                </span>
              )}
            </div>
            {isExpiredOnClock && (
              <button
                type="button"
                className="sp-button text-xs"
                disabled={reconciling}
                onClick={() => void reconcileOrderAndHistory()}
              >
                <RefreshCw size={14} aria-hidden />
                {reconciling ? "Checking..." : "Refresh status"}
              </button>
            )}
          </div>
        )}

        {notice && (
          <div
            role={notice.kind === "success" ? "status" : "alert"}
            className={`mt-3 flex items-start gap-2 rounded-lg border p-3 text-sm ${
              notice.kind === "success"
                ? "border-emerald-300 bg-emerald-50 text-emerald-950"
                : notice.kind === "warning"
                  ? "border-amber-300 bg-amber-50 text-amber-950"
                  : "border-red-300 bg-red-50 text-red-900"
            }`}
          >
            {notice.kind === "success" ? (
              <CheckCircle2 size={16} className="mt-0.5 shrink-0" aria-hidden />
            ) : notice.kind === "warning" ? (
              <AlertTriangle size={16} className="mt-0.5 shrink-0" aria-hidden />
            ) : (
              <XCircle size={16} className="mt-0.5 shrink-0" aria-hidden />
            )}
            <span>{notice.text}</span>
          </div>
        )}

        {isPending ? (
          <div className="mt-4 space-y-3">
            {uncertainAttempt ? (
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className="sp-primary"
                  disabled={busy || reconciling}
                  onClick={() => void submitPayment(uncertainAttempt.outcome, true)}
                >
                  <RefreshCw size={15} aria-hidden />
                  {busy ? "Retrying attempt..." : "Retry last attempt"}
                </button>
                <button
                  type="button"
                  className="sp-button"
                  disabled={busy || reconciling}
                  onClick={() => void reconcileOrderAndHistory()}
                >
                  {reconciling ? "Refreshing..." : "Refresh order status"}
                </button>
              </div>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className="sp-primary"
                  disabled={!payable || busy || reconciling}
                  onClick={() => void submitPayment("succeeded")}
                >
                  <CreditCard size={15} aria-hidden />
                  {busy ? "Processing simulated payment..." : "Pay Now (Simulated)"}
                </button>
                <button
                  type="button"
                  className="sp-button"
                  disabled={!payable || busy || reconciling}
                  onClick={() => void submitPayment("failed")}
                >
                  Simulate Payment Failure
                </button>
                {resumeHref && (
                  <Link href={resumeHref} prefetch={false} className="sp-button">
                    Resume payment from order details
                  </Link>
                )}
              </div>
            )}
          </div>
        ) : (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
            <p className="sp-muted text-sm">
              Payment actions are not available because this order is {statusLabel(order.status).toLowerCase()}.
            </p>
            {resumeHref && (
              <Link href={resumeHref} prefetch={false} className="sp-button">
                View order details
              </Link>
            )}
          </div>
        )}
      </section>

      {(showHistoryWhenEmpty || payments.length > 0) && (
        <section className={commerceCard} aria-labelledby="payment-history-heading">
          <h2 id="payment-history-heading" className="text-lg font-semibold">
            Payment attempt history
          </h2>
          {paymentsError ? (
            <p className="sp-muted mt-2 text-sm">
              Could not load payment attempt history right now.
            </p>
          ) : payments.length === 0 ? (
            <p className="sp-muted mt-2 text-sm">No payment attempts recorded yet.</p>
          ) : (
            <ul className="mt-2 divide-y divide-[var(--line)]" data-testid="payment-history-list">
              {payments.map((attempt) => (
                <li
                  key={attempt.id}
                  className="flex flex-wrap items-start justify-between gap-2 py-2.5 text-sm"
                >
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <StatusBadge value={attempt.status} />
                      <span className="font-medium tabular-nums">
                        {formatMoney(attempt.amount, attempt.currency)}
                      </span>
                    </div>
                    {attempt.failure_reason && (
                      <p className="text-xs text-red-700 [overflow-wrap:anywhere]">
                        Reason: {attempt.failure_reason}
                      </p>
                    )}
                  </div>
                  <p className="sp-muted text-xs">
                    <Timestamp value={attempt.created_at} />
                  </p>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}
