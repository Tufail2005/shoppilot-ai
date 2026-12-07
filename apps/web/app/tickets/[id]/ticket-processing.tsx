"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { ApiError } from "@/lib/api";
import { getTicketProcessing, listOrders, submitTicketReply, type OrderSummary, type Page,
  type TicketProcessing, type TicketReply } from "@/lib/commerce";
import { createClient } from "@/lib/supabase/browser";
import { prepareReply, replyTarget } from "./ticket-reply";

const active = (state: TicketProcessing["state"] | undefined) => state === "queued" || state === "processing";
const labels = { idle: "", queued: "Queued for AI processing", processing: "AI processing in progress",
  paused: "AI processing paused" };

async function tokenFor(accountId: string) {
  const { data: { session } } = await createClient().auth.getSession();
  if (session?.user.id !== accountId) throw new ApiError(401);
  return session.access_token;
}

export function TicketProcessingPanel({ accountId, ticketId, initial }: {
  accountId: string;
  ticketId: string;
  initial: TicketProcessing | null;
}) {
  const router = useRouter();
  const [processing, setProcessing] = useState(initial);
  const [authorized, setAuthorized] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [text, setText] = useState("");
  const [order, setOrder] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [orders, setOrders] = useState<Page<OrderSummary> | null>(null);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState(initial ? "" : "Ticket status is temporarily unavailable.");
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const previous = useRef(initial?.state);
  const statusRequest = useRef<AbortController | null>(null);
  const orderRequest = useRef<AbortController | null>(null);
  const request = useRef<AbortController | null>(null);
  const saved = useRef<TicketReply | null>(null);
  const authorizedRef = useRef(true);

  const target = replyTarget(processing);
  const targetKey = target ? `${target.kind}:${target.id}` : null;
  const [draftTarget, setDraftTarget] = useState(targetKey);
  if (draftTarget !== targetKey) {
    setDraftTarget(targetKey);
    setText("");
    setOrder("");
    setConfirm(false);
    setOrders(null);
    setOffset(0);
  }

  useEffect(() => {
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) {
        authorizedRef.current = false;
        request.current?.abort();
        statusRequest.current?.abort();
        orderRequest.current?.abort();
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
    statusRequest.current = controller;
    const until = performance.now() + 90_000;
    let timer: ReturnType<typeof setTimeout>;
    let explicit = refresh > 0;
    const poll = async () => {
      if (controller.signal.aborted || !authorizedRef.current) return;
      if (explicit || document.visibilityState === "visible") {
        try {
          const token = await tokenFor(accountId);
          if (!authorizedRef.current || controller.signal.aborted) return;
          const next = await getTicketProcessing(token, ticketId, controller.signal);
          if (!authorizedRef.current || controller.signal.aborted) return;
          const finished = active(previous.current) && !active(next.state);
          previous.current = next.state;
          setProcessing(next);
          if (explicit || finished) router.refresh();
          explicit = false;
          setRefreshing(false);
          if (!active(next.state)) return;
        } catch {
          if (!controller.signal.aborted && authorizedRef.current) {
            setProcessing(null);
            setRefreshing(false);
            setError("Ticket status is temporarily unavailable.");
            if (explicit) router.refresh();
          }
          return;
        }
      }
      if (performance.now()+3000 <= until) timer = setTimeout(poll, 3000);
    };
    timer = setTimeout(poll, explicit ? 0 : 3000);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [accountId, authorized, refresh, router, ticketId]);

  useEffect(() => {
    if (!authorized || target?.kind !== "order") return;
    const controller = new AbortController();
    orderRequest.current = controller;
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
  }, [accountId, authorized, target?.kind, target?.id, offset]);

  function refreshTicket() {
    statusRequest.current?.abort();
    setRefreshing(true);
    setRefresh((value) => value + 1);
  }

  async function send(event: React.FormEvent) {
    event.preventDefault();
    if (request.current || refreshing || !authorizedRef.current) return;
    let draft = saved.current;
    if (!draft) {
      if (!target || (target.kind === "refund_confirmation" && !confirm) || (target.kind === "order" && !order)) return;
      draft = prepareReply(target, text, order, crypto.randomUUID());
      if (!draft.content || new TextEncoder().encode(draft.content).length > 3200) {
        setError("Enter a reply of at most 3,200 UTF-8 bytes."); return;
      }
    }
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
      setProcessing(null);
      refreshTicket();
    } catch (cause) {
      if (!authorizedRef.current || controller.signal.aborted) return;
      if (cause instanceof ApiError && cause.status < 500 && cause.status !== 408) {
        saved.current = null;
        setUncertain(false);
        if ([401, 403, 404, 409].includes(cause.status)) setProcessing(null);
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
  const label = !refreshing && processing && target?.kind !== "human" ? labels[processing.state] : "";
  return <div className="space-y-3 text-sm">
    <div className="sp-actions">
      <button type="button" className="sp-button" disabled={busy || refreshing} onClick={() => {
        setError(""); refreshTicket();
      }}>Refresh ticket</button>
      {refreshing ? <p role="status">Refreshing ticket…</p> : label && <p role="status">{label}</p>}
    </div>
    {target?.kind === "human" && <div className="space-y-1">
      <p className="font-semibold">An administrator requested a reply</p>
      <p className="whitespace-pre-wrap break-words">{target.content}</p>
    </div>}
    {(target || uncertain) && <form onSubmit={send} className="space-y-2">
      {!uncertain && (target?.kind === "refund_confirmation" ? (
        <label className="block">
          <input type="checkbox" checked={confirm} onChange={(event) => setConfirm(event.target.checked)}
            required disabled={busy || refreshing} /> Confirm a full refund request for the linked order
        </label>
      ) : (
        <label className="block">Your reply
          <textarea className="sp-input mt-1 block w-full" value={text} required maxLength={3200}
            disabled={busy || refreshing} onChange={(event) => setText(event.target.value)} />
        </label>
      ))}
      {!uncertain && target?.kind === "order" && <>
        <label className="block">Related order
          <select className="sp-input mt-1 block w-full" required value={order} disabled={busy || refreshing}
            onChange={(event) => setOrder(event.target.value)}>
            <option value="">Select your order</option>
            {orders?.items.map((item) => <option key={item.id} value={item.id}>{item.id} — {item.status}</option>)}
          </select>
        </label>
        {orders && offset > 0 && <button type="button" className="sp-button" disabled={busy || refreshing}
          onClick={() => { setOrder(""); setOffset(offset-orders.limit); }}>Previous orders</button>}
        {orders && offset+orders.limit < orders.total && <button type="button" className="sp-button" disabled={busy || refreshing}
          onClick={() => { setOrder(""); setOffset(offset+orders.limit); }}>More orders</button>}
      </>}
      <button type="submit" className="sp-primary" disabled={busy || refreshing}>{uncertain ? "Retry reply" : "Send reply"}</button>
    </form>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
