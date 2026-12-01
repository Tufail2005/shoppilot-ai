"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { ApiError } from "@/lib/api";
import { getTicketProcessing, listOrders, submitTicketReply, type OrderSummary, type Page,
  type TicketProcessing, type TicketReply } from "@/lib/commerce";
import { createClient } from "@/lib/supabase/browser";

const active = (state: TicketProcessing["state"]) => state === "queued" || state === "processing";
const labels = { idle: "", queued: "Queued for AI processing", processing: "AI processing in progress",
  paused: "Processing paused" };

async function tokenFor(accountId: string) {
  const { data: { session } } = await createClient().auth.getSession();
  if (session?.user.id !== accountId) throw new ApiError(401);
  return session.access_token;
}

export function TicketProcessingPanel({ accountId, ticketId, initial }: {
  accountId: string;
  ticketId: string;
  initial: TicketProcessing;
}) {
  const router = useRouter();
  const [processing, setProcessing] = useState(initial);
  const [authorized, setAuthorized] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [text, setText] = useState("");
  const [order, setOrder] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [orders, setOrders] = useState<Page<OrderSummary> | null>(null);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const previous = useRef(initial.state);
  const request = useRef<AbortController | null>(null);
  const saved = useRef<TicketReply | null>(null);
  const authorizedRef = useRef(true);

  useEffect(() => {
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) {
        authorizedRef.current = false;
        request.current?.abort();
        saved.current = null;
        setUncertain(false);
        setAuthorized(false);
        setText("");
        setOrders(null);
      }
    });
    return () => { data.subscription.unsubscribe(); request.current?.abort(); };
  }, [accountId]);

  useEffect(() => {
    if (!authorized || (!active(previous.current) && refresh === 0)) return;
    const controller = new AbortController();
    const until = performance.now() + 90_000;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (controller.signal.aborted || !authorizedRef.current) return;
      if (document.visibilityState === "visible") {
        try {
          const token = await tokenFor(accountId);
          if (!authorizedRef.current || controller.signal.aborted) return;
          const next = await getTicketProcessing(token, ticketId, controller.signal);
          if (!authorizedRef.current || controller.signal.aborted) return;
          const changed = next.state !== previous.current;
          previous.current = next.state;
          setProcessing(next);
          if (changed && !active(next.state)) router.refresh();
          if (!active(next.state)) return;
        } catch {
          if (!controller.signal.aborted && authorizedRef.current) setError("Ticket status is temporarily unavailable.");
          return;
        }
      }
      if (performance.now()+3000 <= until) timer = setTimeout(poll, 3000);
    };
    timer = setTimeout(poll, 3000);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [accountId, authorized, refresh, router, ticketId]);

  useEffect(() => {
    if (!authorized || processing.reply_kind !== "order") return;
    const controller = new AbortController();
    void (async () => {
      try {
        const token = await tokenFor(accountId);
        if (!authorizedRef.current || controller.signal.aborted) return;
        const page = await listOrders(token, offset, controller.signal);
        if (authorizedRef.current && !controller.signal.aborted) setOrders(page);
      } catch {
        if (authorizedRef.current && !controller.signal.aborted) setError("Could not load your orders.");
      }
    })();
    return () => controller.abort();
  }, [accountId, authorized, processing.reply_kind, offset]);

  async function send(event: React.FormEvent) {
    event.preventDefault();
    if (request.current || !authorizedRef.current || !processing.clarification_id) return;
    const body = processing.reply_kind === "refund_confirmation" ? "I confirm the full-order refund request" : text.trim();
    if (!body || new TextEncoder().encode(body).length > 3200) {
      setError("Enter a reply of at most 3,200 UTF-8 bytes."); return;
    }
    const draft = saved.current ?? { client_message_id: crypto.randomUUID(),
      in_reply_to_message_id: processing.clarification_id, content: body,
      order_id: processing.reply_kind === "order" ? order : null, confirm_whole_refund: confirm };
    saved.current = draft;
    setBusy(true);
    setError("");
    const controller = new AbortController();
    request.current = controller;
    try {
      const token = await tokenFor(accountId);
      if (!authorizedRef.current || controller.signal.aborted) return;
      await submitTicketReply(token, ticketId, draft, controller.signal);
      if (!authorizedRef.current || controller.signal.aborted) return;
      saved.current = null;
      setUncertain(false);
      previous.current = "queued";
      setProcessing({ state: "queued", clarification_id: null, reply_kind: null });
      setText("");
      setConfirm(false);
      setRefresh((value) => value+1);
      router.refresh();
    } catch (cause) {
      if (!authorizedRef.current || controller.signal.aborted) return;
      if (cause instanceof ApiError && cause.status < 500) {
        saved.current = null;
        setUncertain(false);
        setError("The reply was not accepted. Refresh the ticket and check the requested details.");
      } else {
        setUncertain(true);
        setError("The reply could not be confirmed. Retry this submission.");
      }
    } finally {
      if (request.current === controller) request.current = null;
      if (authorizedRef.current) setBusy(false);
    }
  }

  if (!authorized) return null;
  return <div className="space-y-3">
    {labels[processing.state] && <p role="status">{labels[processing.state]}</p>}
    <button type="button" className="underline" onClick={() => {
      setError(""); router.refresh(); setRefresh((value) => value+1);
    }}>Refresh ticket</button>
    {processing.clarification_id && <form onSubmit={send} className="space-y-2">
      {processing.reply_kind === "refund_confirmation" ? (
        <label className="block">
          <input type="checkbox" checked={confirm} onChange={(event) => setConfirm(event.target.checked)}
            required disabled={busy || uncertain} /> Confirm a full refund request for the linked order
        </label>
      ) : (
        <label className="block">Your reply
          <textarea className="block w-full rounded border p-2" value={text} required maxLength={3200}
            disabled={busy || uncertain} onChange={(event) => setText(event.target.value)} />
        </label>
      )}
      {processing.reply_kind === "order" && <>
        <label className="block">Related order
          <select className="block rounded border p-2" required value={order} disabled={busy || uncertain}
            onChange={(event) => setOrder(event.target.value)}>
            <option value="">Select your order</option>
            {orders?.items.map((item) => <option key={item.id} value={item.id}>{item.id} — {item.status}</option>)}
          </select>
        </label>
        {orders && offset > 0 && <button type="button" disabled={busy || uncertain}
          onClick={() => { setOrder(""); setOffset(offset-orders.limit); }}>Previous orders</button>}
        {orders && offset+orders.limit < orders.total && <button type="button" disabled={busy || uncertain}
          onClick={() => { setOrder(""); setOffset(offset+orders.limit); }}>More orders</button>}
      </>}
      <button type="submit" disabled={busy}>{uncertain ? "Retry reply" : "Send reply"}</button>
    </form>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
