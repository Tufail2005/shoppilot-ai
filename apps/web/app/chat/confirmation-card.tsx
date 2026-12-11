"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import type { ConfirmationCard, ConfirmationStatus } from "@/lib/chat";

type Props = {
  card: ConfirmationCard;
  submitting: boolean;
  uncertain: boolean;
  onDecision: (card: ConfirmationCard, decision: "confirm" | "cancel") => void;
};

const OP_LABELS: Record<ConfirmationCard["operation_type"], string> = {
  create_order: "Create Order",
  cancel_order: "Cancel Order",
  initiate_return: "Initiate Return",
  create_ticket: "Create Support Ticket",
};

const STATUS_LABELS: Record<ConfirmationStatus, string> = {
  pending: "Awaiting Confirmation",
  confirmed: "Processing",
  cancelled: "Cancelled",
  expired: "Expired",
  superseded: "Superseded",
  executed: "Executed",
  failed: "Failed",
};

function strVal(obj: Record<string, unknown> | null | undefined, key: string): string | null {
  if (!obj) return null;
  const v = obj[key];
  return typeof v === "string" && v.length > 0 ? v : null;
}

function numVal(obj: Record<string, unknown> | null | undefined, key: string): number | null {
  if (!obj) return null;
  const v = obj[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function boolVal(obj: Record<string, unknown> | null | undefined, key: string): boolean {
  return Boolean(obj && obj[key] === true);
}

function formatRemaining(ms: number): string {
  if (ms <= 0) return "0:00";
  const totalSec = Math.ceil(ms / 1000);
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

export function ConfirmationCardView({ card, submitting, uncertain, onDecision }: Props) {
  const initialRemainingMs = useMemo(() => {
    const exp = Date.parse(card.expires_at);
    const now = Date.parse(card.db_now);
    if (!Number.isFinite(exp) || !Number.isFinite(now)) return 0;
    return Math.max(0, exp - now);
  }, [card.expires_at, card.db_now]);

  const cardKey = `${card.id}:${card.status}:${card.db_now}`;
  const [tick, setTick] = useState<{ key: string; elapsed: number }>({ key: cardKey, elapsed: 0 });
  const elapsedMs = tick.key === cardKey ? tick.elapsed : 0;
  const remainingMs = Math.max(0, initialRemainingMs - elapsedMs);

  useEffect(() => {
    if (card.status !== "pending" || initialRemainingMs <= 0) {
      return;
    }
    const anchor = Date.now();
    const timer = setInterval(() => {
      const elapsed = Date.now() - anchor;
      setTick({ key: cardKey, elapsed });
      if (elapsed >= initialRemainingMs) {
        clearInterval(timer);
      }
    }, 1000);
    return () => clearInterval(timer);
  }, [cardKey, card.status, initialRemainingMs]);

  const effectiveStatus: ConfirmationStatus =
    card.status === "pending" && remainingMs <= 0 ? "expired" : card.status;

  const isPending = effectiveStatus === "pending";
  const controlsDisabled = !isPending || submitting || uncertain;
  const details = card.display_details;
  const receipt = card.receipt;

  const statusText = uncertain
    ? "Uncertain — Reconciling"
    : submitting
      ? "Submitting…"
      : STATUS_LABELS[effectiveStatus];

  const renderProposedDetails = () => {
    if (card.operation_type === "create_order") {
      const name = strVal(details, "product_name") ?? "Selected product";
      const sku = strVal(details, "product_sku");
      const qty = numVal(details, "quantity");
      const unitPrice = strVal(details, "unit_price");
      const currency = strVal(details, "currency");
      const total = strVal(details, "total");
      return (
        <dl className="sp-meta-grid" style={{ marginTop: "0.5rem", fontSize: "0.9rem" }}>
          <div><dt>Product</dt><dd>{name}{sku ? ` (${sku})` : ""}</dd></div>
          {qty !== null && <div><dt>Quantity</dt><dd>{qty}</dd></div>}
          {unitPrice && currency && <div><dt>Unit price</dt><dd>{currency} {unitPrice}</dd></div>}
          {total && currency && <div><dt>Total</dt><dd><strong>{currency} {total}</strong></dd></div>}
          <div><dt>Payment</dt><dd>Pending order — complete simulated payment on the order page after creation.</dd></div>
        </dl>
      );
    }

    if (card.operation_type === "cancel_order") {
      const orderId = strVal(details, "order_id") ?? card.target_resource_id;
      const orderStatus = strVal(details, "order_status");
      const total = strVal(details, "total");
      const currency = strVal(details, "currency");
      const isPaid = boolVal(details, "is_paid");
      const requiresAdmin = boolVal(details, "requires_admin_approval");
      const reason = strVal(details, "reason") ?? strVal(card.parameters, "reason");
      let consequence = "Order will be cancelled and inventory restored.";
      if (!isPaid && orderStatus === "pending") {
        consequence = "Unpaid order — no refund needed.";
      } else if (isPaid && requiresAdmin) {
        consequence = total && currency
          ? `Refund of ${currency} ${total} requires administrator approval.`
          : "Refund requires administrator approval.";
      } else if (isPaid && total && currency) {
        consequence = `Refund of ${currency} ${total} will be processed automatically.`;
      }
      return (
        <dl className="sp-meta-grid" style={{ marginTop: "0.5rem", fontSize: "0.9rem" }}>
          {orderId && <div><dt>Order</dt><dd><code>{orderId}</code></dd></div>}
          {orderStatus && <div><dt>Current status</dt><dd>{orderStatus}</dd></div>}
          {reason && <div><dt>Reason</dt><dd>{reason}</dd></div>}
          <div><dt>Refund consequence</dt><dd>{consequence}</dd></div>
        </dl>
      );
    }

    if (card.operation_type === "initiate_return") {
      const orderId = strVal(details, "order_id") ?? card.target_resource_id;
      const reason = strVal(details, "reason") ?? strVal(card.parameters, "reason");
      const total = strVal(details, "total");
      const currency = strVal(details, "currency");
      const requiresAdmin = boolVal(details, "requires_admin_approval");
      const refundNote = requiresAdmin
        ? "Refund will be submitted for administrator approval."
        : total && currency
          ? `Refund of ${currency} ${total} will be processed automatically.`
          : "Refund will be evaluated deterministically.";
      return (
        <dl className="sp-meta-grid" style={{ marginTop: "0.5rem", fontSize: "0.9rem" }}>
          {orderId && <div><dt>Order</dt><dd><code>{orderId}</code></dd></div>}
          {reason && <div><dt>Return reason</dt><dd>{reason}</dd></div>}
          <div><dt>Refund</dt><dd>{refundNote}</dd></div>
          <div><dt>Inspection</dt><dd>Pending inspection — inventory is only restocked after administrator inspection.</dd></div>
        </dl>
      );
    }

    const subject = strVal(details, "subject") ?? strVal(card.parameters, "subject");
    const description = strVal(details, "description") ?? strVal(card.parameters, "body");
    const orderId = strVal(details, "order_id") ?? strVal(card.parameters, "order_id");
    return (
      <dl className="sp-meta-grid" style={{ marginTop: "0.5rem", fontSize: "0.9rem" }}>
        {subject && <div><dt>Subject</dt><dd>{subject}</dd></div>}
        {description && <div><dt>Description</dt><dd>{description}</dd></div>}
        {orderId && <div><dt>Associated order</dt><dd><code>{orderId}</code></dd></div>}
        <div><dt>Assignment</dt><dd>AI support</dd></div>
      </dl>
    );
  };

  const renderReceipt = () => {
    if (effectiveStatus !== "executed" || !receipt) return null;
    if (card.operation_type === "create_order") {
      const orderId = strVal(receipt, "order_id");
      const status = strVal(receipt, "status");
      const total = strVal(receipt, "total");
      const currency = strVal(receipt, "currency");
      if (!orderId) return null;
      return (
        <div className="sp-alert sp-alert-success" style={{ marginTop: "0.75rem" }} data-testid="confirmation-receipt">
          <p style={{ margin: 0 }}>
            <strong>Order created</strong> ({status ?? "pending"}
            {total && currency ? ` · ${currency} ${total}` : ""}).
          </p>
          <p style={{ margin: "0.35rem 0 0" }}>
            <Link href={`/orders/${orderId}`} prefetch={false} className="sp-button sp-button-secondary">
              Complete Payment
            </Link>
          </p>
        </div>
      );
    }

    if (card.operation_type === "cancel_order") {
      const orderId = strVal(receipt, "order_id");
      const refundSettlement = strVal(receipt, "refund_settlement");
      const refundDisp = strVal(receipt, "refund_disposition");
      const refundAmt = strVal(receipt, "refund_amount");
      const refundCurr = strVal(receipt, "refund_currency");
      const settlementRef = strVal(receipt, "settlement_ref");
      let badge = "Order cancelled — no refund required";
      if (refundSettlement === "settled") {
        badge = `Order cancelled — Refund settled (${refundCurr ?? ""} ${refundAmt ?? ""}${settlementRef ? `, ref: ${settlementRef}` : ""})`;
      } else if (refundDisp === "pending_review") {
        badge = `Order cancelled — Refund awaiting administrator approval (${refundCurr ?? ""} ${refundAmt ?? ""})`;
      } else if (refundDisp) {
        badge = `Order cancelled — Refund ${refundDisp} (${refundSettlement ?? "not_settled"})`;
      }
      return (
        <div className="sp-alert sp-alert-success" style={{ marginTop: "0.75rem" }} data-testid="confirmation-receipt">
          <p style={{ margin: 0 }}><strong>{badge}</strong></p>
          {orderId && (
            <p style={{ margin: "0.35rem 0 0" }}>
              <Link href={`/orders/${orderId}`} prefetch={false} className="sp-button sp-button-secondary">
                View Order
              </Link>
            </p>
          )}
        </div>
      );
    }

    if (card.operation_type === "initiate_return") {
      const orderId = strVal(receipt, "order_id");
      const refundSettlement = strVal(receipt, "refund_settlement");
      const refundDisp = strVal(receipt, "refund_disposition");
      const refundAmt = strVal(receipt, "refund_amount");
      const refundCurr = strVal(receipt, "refund_currency");
      let badge = "Return requested (pending inspection)";
      if (refundSettlement === "settled") {
        badge = `Return requested — Refund settled (${refundCurr ?? ""} ${refundAmt ?? ""})`;
      } else if (refundDisp === "pending_review") {
        badge = `Return requested — Refund awaiting administrator approval (${refundCurr ?? ""} ${refundAmt ?? ""})`;
      }
      return (
        <div className="sp-alert sp-alert-success" style={{ marginTop: "0.75rem" }} data-testid="confirmation-receipt">
          <p style={{ margin: 0 }}><strong>{badge}</strong></p>
          {orderId && (
            <p style={{ margin: "0.35rem 0 0" }}>
              <Link href={`/orders/${orderId}`} prefetch={false} className="sp-button sp-button-secondary">
                View Order
              </Link>
            </p>
          )}
        </div>
      );
    }

    const ticketId = strVal(receipt, "ticket_id");
    if (!ticketId) return null;
    return (
      <div className="sp-alert sp-alert-success" style={{ marginTop: "0.75rem" }} data-testid="confirmation-receipt">
        <p style={{ margin: 0 }}>
          <strong>Ticket created</strong> (assigned to AI support).
        </p>
        <p style={{ margin: "0.35rem 0 0" }}>
          <Link href={`/tickets/${ticketId}`} prefetch={false} className="sp-button sp-button-secondary">
            View Ticket
          </Link>
        </p>
      </div>
    );
  };

  return (
    <section
      className="sp-card"
      data-testid={`confirmation-card-${card.id}`}
      data-confirmation-status={effectiveStatus}
      data-confirmation-operation={card.operation_type}
      aria-label={`Confirmation for ${OP_LABELS[card.operation_type]}`}
      style={{ marginTop: "0.6rem", padding: "0.85rem 1rem", borderLeft: "3px solid var(--sp-accent, #2563eb)" }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
        <strong>{OP_LABELS[card.operation_type]}</strong>
        <span className="sp-badge" data-testid="confirmation-status-badge">{statusText}</span>
      </div>

      {renderProposedDetails()}

      {isPending && (
        <p style={{ margin: "0.5rem 0 0", fontSize: "0.82rem", opacity: 0.85 }} data-testid="confirmation-expiry">
          Expires in {formatRemaining(remainingMs)} (valid until {new Date(card.expires_at).toUTCString()})
        </p>
      )}

      {isPending && (
        <div style={{ display: "flex", gap: "0.5rem", marginTop: "0.75rem" }}>
          <button
            type="button"
            className="sp-button"
            disabled={controlsDisabled}
            onClick={() => onDecision(card, "confirm")}
            data-testid="confirmation-confirm-btn"
          >
            {submitting ? "Submitting…" : "Confirm"}
          </button>
          <button
            type="button"
            className="sp-button sp-button-secondary"
            disabled={controlsDisabled}
            onClick={() => onDecision(card, "cancel")}
            data-testid="confirmation-cancel-btn"
          >
            Cancel
          </button>
        </div>
      )}

      {renderReceipt()}
    </section>
  );
}
