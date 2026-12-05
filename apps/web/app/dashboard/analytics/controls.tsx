"use client";

import { useEffect, useRef, useState } from "react";
import { presets, type AdminAnalytics, type Preset } from "@/lib/admin-analytics";
import { createClient } from "@/lib/supabase/browser";
import { AnalyticsReport } from "./report";

const path = "/dashboard/analytics";
const cooldownMs = 30_000;
const messages: Record<number, string> = {
  401: "Your administrator session is no longer authorized.",
  403: "Your administrator session is no longer authorized.",
  422: "Choose the last 1, 7, or 30 completed UTC days.",
  500: "Analytics could not be generated. Try again after the cooldown.",
  503: "The system is currently busy handling customer requests. Please try generating the report again shortly.",
  504: "The analytics request timed out. Use Refresh to try again.",
};

function Skeleton() {
  return <div className="grid gap-4 sm:grid-cols-2" aria-hidden="true" data-testid="analytics-skeleton">
    {[0, 1, 2, 3].map((card) => <div key={card}
      className="space-y-3 rounded border border-black/15 bg-white p-4 sm:p-5 motion-safe:animate-pulse motion-reduce:animate-none">
      <div className="h-4 w-1/3 rounded bg-black/15" />
      <div className="h-7 w-1/2 rounded bg-black/15" />
      <div className="h-3 w-2/3 rounded bg-black/10" />
    </div>)}
    {[0, 1].map((chart) => <div key={`chart-${chart}`}
      className="h-40 rounded border border-black/15 bg-white p-4 motion-safe:animate-pulse motion-reduce:animate-none">
      <div className="h-4 w-1/3 rounded bg-black/15" />
      <div className="mt-4 flex h-24 items-end gap-1">
        {Array.from({ length: 14 }, (_, bar) => <div key={bar} className="flex-1 rounded-t bg-black/10"
          style={{ height: `${25 + ((bar * 37) % 70)}%` }} />)}
      </div>
    </div>)}
  </div>;
}

export function AnalyticsControls({ accountId, initialPreset }: {
  accountId: string; initialPreset: Preset;
}) {
  const [selection, setSelection] = useState(initialPreset);
  const [data, setData] = useState<AdminAnalytics | null>(null);
  const [generatedAt, setGeneratedAt] = useState<number | null>(null);
  const [pending, setPending] = useState<"generate" | "refresh" | null>(null);
  const [failure, setFailure] = useState<{ status: number; retryAfter?: number } | null>(null);
  const [cooldownUntil, setCooldownUntil] = useState(0);
  const [now, setNow] = useState(new Date().getTime());
  const request = useRef<AbortController | null>(null);
  const active = useRef(true);
  const remaining = cooldownUntil > now ? Math.ceil((cooldownUntil - now) / 1000) : 0;
  const denied = failure?.status === 401 || failure?.status === 403;
  const refreshing = pending === "refresh" && data !== null;

  useEffect(() => {
    active.current = true;
    const clear = () => {
      active.current = false;
      request.current?.abort();
      request.current = null;
      setData(null);
      setGeneratedAt(null);
      setPending(null);
      setFailure({ status: 403 });
    };
    const { data: subscription } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) clear();
    });
    window.addEventListener("pagehide", clear);
    return () => {
      active.current = false;
      request.current?.abort();
      request.current = null;
      subscription.subscription.unsubscribe();
      window.removeEventListener("pagehide", clear);
    };
  }, [accountId]);

  useEffect(() => {
    if (!cooldownUntil || cooldownUntil <= new Date().getTime()) return;
    const timer = setInterval(() => {
      if (new Date().getTime() >= cooldownUntil) clearInterval(timer);
      setNow(new Date().getTime());
    }, 500);
    return () => clearInterval(timer);
  }, [cooldownUntil]);

  function select(next: Preset) {
    // Changing the range never queries. Drop an obsolete in-flight response and
    // any report from a different interval so it cannot be read as the new one.
    const held = request.current;
    request.current = null;
    held?.abort();
    setPending(null);
    setSelection(next);
    setFailure(null);
    setData(null);
    setGeneratedAt(null);
    window.history.replaceState(null, "", `${path}?range=${next}`);
  }

  async function run() {
    if (!active.current) return;
    const refresh = data !== null;
    request.current?.abort();
    const current = new AbortController();
    request.current = current;
    const signal = AbortSignal.any([current.signal, AbortSignal.timeout(20_000)]);
    setPending(refresh ? "refresh" : "generate");
    setFailure(null);
    const currentRead = () => active.current && request.current === current;
    try {
      const response = await fetch(`/api/admin/analytics?range=${selection}`, {
        signal, cache: "no-store", headers: { "X-ShopPilot-Account": accountId },
      });
      const retryAfter = Number(response.headers.get("Retry-After") ?? 0) || undefined;
      if (!currentRead()) return;
      signal.throwIfAborted();
      if (response.ok) {
        const result = await response.json() as AdminAnalytics;
        if (!currentRead()) return;
        setData(result);
        setGeneratedAt(new Date().getTime());
        setCooldownUntil(new Date().getTime() + cooldownMs);
        setNow(new Date().getTime());
      } else {
        if (response.status === 401 || response.status === 403) {
          setData(null);
          setGeneratedAt(null);
        }
        if (retryAfter) {
          setCooldownUntil(new Date().getTime() + retryAfter * 1000);
          setNow(new Date().getTime());
        }
        setFailure({ status: response.status, retryAfter });
      }
    } catch {
      if (currentRead()) setFailure({ status: signal.aborted ? 504 : 503 });
    } finally {
      if (currentRead()) {
        request.current = null;
        setPending(null);
      }
    }
  }

  const disabled = pending !== null || remaining > 0;

  return <main className="mx-auto max-w-5xl space-y-6 px-5 py-8 sm:px-8" aria-busy={pending !== null}>
    <header>
      <h1 className="text-3xl font-semibold">Analytics</h1>
      <p className="mt-1 text-sm">Historical activity and recorded support outcomes · UTC</p>
    </header>
    {!denied && <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); void run(); }}>
      <fieldset className="flex flex-wrap items-end gap-2">
        <legend className="mb-2 text-sm font-semibold">Completed UTC days</legend>
        {presets.map((preset) => <button key={preset} type="button"
          aria-pressed={selection === preset}
          className="rounded border border-black/30 px-3 py-2 aria-pressed:bg-black aria-pressed:text-white"
          onClick={() => select(preset)}>{preset === "1d" ? "Last 1 day" : `Last ${preset.slice(0, -1)} days`}</button>)}
      </fieldset>
      <div className="flex flex-wrap items-end gap-2">
        <button type="submit" disabled={disabled}
          className="rounded bg-black px-4 py-2 text-white disabled:cursor-not-allowed disabled:opacity-50">
          {pending === "generate" ? <span className="inline-flex items-center gap-2">
            <span aria-hidden="true" className="inline-block size-4 animate-spin rounded-full border-2 border-current border-t-transparent motion-reduce:animate-none" />
            Generating report…
          </span> : "Generate report"}
        </button>
        {data && <button type="button" disabled={disabled}
          className="rounded border border-black/30 px-3 py-2 disabled:cursor-not-allowed disabled:opacity-50"
          onClick={() => void run()}>
          {pending === "refresh" ? "Refreshing…" : "Refresh"}
        </button>}
      </div>
    </form>}
    {failure && <p role="alert">{failure.status === 429
      ? `Analytics was refreshed recently. Try again in ${remaining || failure.retryAfter || 0}s.`
      : messages[failure.status] ?? "Analytics could not be loaded."}</p>}
    <p role="status" aria-live="polite">
      {pending === "refresh" ? "Refreshing report. The previous snapshot remains visible until it is replaced."
        : pending === "generate" ? "Generating report…"
          : remaining > 0 ? `Next report available in ${remaining}s.` : ""}
    </p>
    {pending === "generate" && <Skeleton />}
    {refreshing && <p className="text-sm">Refreshing. Showing the last successful snapshot
      {data ? <> from <time>{data.range.as_of}</time></> : null} until the new result arrives.</p>}
    {data && <AnalyticsReport data={data} refreshedAt={generatedAt} />}
  </main>;
}
