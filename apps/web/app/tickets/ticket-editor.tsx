"use client";

import Link from "next/link";
import { useEffect, useId, useLayoutEffect, useRef, useState, type FormEvent } from "react";

import { ApiError } from "@/lib/api";
import {
  createTicket, listOrders, prepareTicketAttempt, statusLabel, uuidParam, validateTicketFields,
  type OrderSummary, type Page, type Ticket, type TicketAttempt,
} from "@/lib/commerce";
import { createClient } from "@/lib/supabase/browser";

type OrderOption = Pick<OrderSummary, "id" | "status">;
type Submission = "idle" | "pending" | "uncertain" | "confirmed";

export function TicketEditor({ accountId, initialOrder, initialSubject = "", initialDescription = "",
  confirmLabel, onSuccess, onCancel, orderContextCleared = false }: {
  accountId: string;
  initialOrder: OrderOption | null;
  initialSubject?: string;
  initialDescription?: string;
  confirmLabel: string;
  onSuccess: (ticket: Ticket) => void;
  onCancel?: () => void;
  orderContextCleared?: boolean;
}) {
  const id = useId();
  const [subject, setSubject] = useState(initialSubject);
  const [description, setDescription] = useState(initialDescription);
  const [order, setOrder] = useState(initialOrder);
  const [selectedAfterClear, setSelectedAfterClear] = useState(false);
  const [chooseOrder, setChooseOrder] = useState(false);
  const [offset, setOffset] = useState(0);
  const [loadVersion, setLoadVersion] = useState(0);
  const [orderPage, setOrderPage] = useState<Page<OrderSummary> | null>(null);
  const [orderError, setOrderError] = useState(false);
  const [submission, setSubmission] = useState<Submission>("idle");
  const [error, setError] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null);
  const active = useRef(false);
  const attempt = useRef<TicketAttempt | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const orderRead = useRef<AbortController | null>(null);
  const locked = submission !== "idle";
  const selectedOrder = !locked && orderContextCleared && !selectedAfterClear && order?.id === initialOrder?.id
    ? null : order;

  useLayoutEffect(() => {
    active.current = true;
    const revoke = () => {
      active.current = false;
      mutation.current?.abort();
      orderRead.current?.abort();
    };
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) revoke();
    });
    return () => {
      revoke();
      data.subscription.unsubscribe();
    };
  }, [accountId]);

  useEffect(() => {
    if (!chooseOrder) return;
    const controller = new AbortController();
    orderRead.current = controller;
    const current = () => active.current && !controller.signal.aborted;
    void (async () => {
      try {
        const { data: { session } } = await createClient().auth.getSession();
        if (!current()) return;
        if (session?.user.id !== accountId) throw new ApiError(401);
        const page = await listOrders(session.access_token, offset, controller.signal);
        if (current()) setOrderPage(page);
      } catch {
        if (current()) setOrderError(true);
      }
    })();
    return () => {
      controller.abort();
      if (orderRead.current === controller) orderRead.current = null;
    };
  }, [accountId, chooseOrder, loadVersion, offset]);

  function loadOrders(nextOffset: number) {
    orderRead.current?.abort();
    setChooseOrder(true);
    setOffset(nextOffset);
    setOrderPage(null);
    setOrderError(false);
    setLoadVersion((version) => version + 1);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!active.current || mutation.current || submission === "confirmed") return;
    const fields = { subject, description, order_id: selectedOrder?.id ?? null };
    const validation = attempt.current ? null : validateTicketFields(fields);
    if (validation) {
      setError(validation);
      return;
    }

    const request = attempt.current ?? prepareTicketAttempt(fields, crypto.randomUUID());
    setOrder(selectedOrder);
    const controller = new AbortController();
    const current = () => active.current && !controller.signal.aborted;
    attempt.current = request;
    mutation.current = controller;
    setSubmission("pending");
    setError(null);
    setWarning(null);
    try {
      const { data: { session } } = await createClient().auth.getSession();
      if (!current()) return;
      if (session?.user.id !== accountId) throw new ApiError(401);
      const ticket = await createTicket(session.access_token, request, controller.signal);
      if (!current()) return;
      if (!uuidParam(ticket.id) || ticket.customer_id !== accountId) {
        throw new Error("Unconfirmed response");
      }
      setSubmission("confirmed");
      active.current = false;
      onSuccess(ticket);
    } catch (cause) {
      if (!current()) return;
      if (cause instanceof ApiError && [400, 401, 403, 404, 422].includes(cause.status) && submission !== "uncertain") {
        attempt.current = null;
        setSubmission("idle");
        setError(cause.status === 404 ? "That related order is unavailable. Remove it or choose another."
          : cause.status === 401 || cause.status === 403 ? "This session cannot create tickets. Sign in again."
          : "Check the ticket fields and try again.");
      } else {
        setSubmission("uncertain");
        setError("We could not confirm creation. This request may already have created a ticket.");
      }
    } finally {
      if (mutation.current === controller) mutation.current = null;
    }
  }

  return (
    <form onSubmit={submit} className="space-y-4 text-sm">
      <fieldset disabled={locked} className="grid min-w-0 items-start gap-4 disabled:opacity-80 md:grid-cols-2">
        <div className="min-w-0 space-y-1">
          <label htmlFor={`${id}-subject`} className="block font-medium">Subject</label>
          <input id={`${id}-subject`} value={subject} onChange={(event) => setSubject(event.target.value)}
            required placeholder="For example, an item arrived damaged" className="sp-input w-full" />
        </div>
        <div className="min-w-0 space-y-1">
          <p className="font-medium">Related order (optional)</p>
          <p className="sp-muted [overflow-wrap:anywhere]">{selectedOrder ? `Order ${selectedOrder.id} · ${statusLabel(selectedOrder.status)}` : "No related order"}</p>
          <div className="sp-actions">
            {selectedOrder && <button type="button" className="sp-button" onClick={() => setOrder(null)}>Remove order</button>}
            {!chooseOrder && <button type="button" className="sp-button" onClick={() => loadOrders(0)}>Choose an order</button>}
          </div>
          {chooseOrder && (
            <div className="space-y-2">
              {orderError ? <p role="alert">Could not load orders. <button type="button" className="underline" onClick={() => loadOrders(offset)}>Try again</button></p>
                : orderPage ? (
                  <>
                    {orderPage.items.length ? <select aria-label="Choose a related order" className="sp-input w-full"
                      value={orderPage.items.some(({ id }) => id === selectedOrder?.id) ? selectedOrder?.id : ""}
                      onChange={(event) => {
                        setSelectedAfterClear(orderContextCleared);
                        setOrder(orderPage.items.find((item) => item.id === event.target.value) ?? null);
                      }}>
                      <option value="">No order on this page selected</option>
                      {orderPage.items.map((item) => (
                        <option key={item.id} value={item.id}>Order {item.id} · {statusLabel(item.status)}</option>
                      ))}
                    </select> : <p>No orders on this page.</p>}
                    <div className="sp-actions">
                      {offset > 0 && <button type="button" className="sp-button" onClick={() => loadOrders(offset - orderPage.limit)}>Previous orders</button>}
                      {offset + orderPage.limit < orderPage.total && (
                        <button type="button" className="sp-button" onClick={() => loadOrders(offset + orderPage.limit)}>Next orders</button>
                      )}
                    </div>
                  </>
                ) : <p role="status">Loading orders…</p>}
              <button type="button" className="sp-button" onClick={() => setChooseOrder(false)}>Close order selector</button>
            </div>
          )}
        </div>
        <div className="min-w-0 space-y-1 md:col-span-2">
          <label htmlFor={`${id}-description`} className="block font-medium">Description (optional)</label>
          <textarea id={`${id}-description`} value={description} onChange={(event) => setDescription(event.target.value)}
            placeholder="Tell us what happened and how we can help" rows={5} className="sp-input w-full" />
        </div>
      </fieldset>
      {error && <p role="alert">{error}</p>}
      {warning && <p role="status">{warning}</p>}
      <div className="sp-actions justify-end border-t border-[var(--line)] pt-3">
        {submission === "idle" && onCancel && <button type="button" className="sp-button" onClick={onCancel}>Cancel</button>}
        <button type="submit" disabled={submission === "pending" || submission === "confirmed"}
          className="sp-primary">
          {submission === "pending" ? "Submitting…" : submission === "confirmed" ? "Ticket created"
            : submission === "uncertain" ? "Retry same request" : confirmLabel}
        </button>
        {submission === "uncertain" && (
          <>
            <Link href="/tickets" prefetch={false} className="sp-button">My Tickets</Link>
            <button type="button" className="sp-button" onClick={() => {
              attempt.current = null;
              setSubmission("idle");
              setError(null);
              setWarning("The abandoned request may already have created a ticket. Check My Tickets before submitting again.");
            }}>Abandon this attempt</button>
          </>
        )}
      </div>
    </form>
  );
}
