"use client";

import { Bot, BookOpen, Send } from "lucide-react";
import { useActionState, useRef, useState } from "react";
import { KNOWLEDGE_QUERY_MAX_BYTES } from "@/lib/knowledge-assistant";
import { submitKnowledge } from "./actions";

const suggestions = ["What is our returns policy?", "What guidance is available for handling a support escalation?"];

export function KnowledgeAssistant() {
  const [state, action, pending] = useActionState(submitKnowledge, {});
  const [query, setQuery] = useState("");
  const composer = useRef<HTMLTextAreaElement>(null);
  const tooLong = new TextEncoder().encode(query).length > KNOWLEDGE_QUERY_MAX_BYTES;

  return (
    <div className="rounded-xl border border-[var(--line)] bg-white">
      <div className="min-h-64 p-4 sm:p-6" aria-busy={pending}>
        {pending ? <p role="status" className="sp-muted text-sm">Checking the knowledge base…</p>
          : state.result ? (
            <div className="space-y-5">
              <p className="ml-auto max-w-prose rounded-xl bg-[var(--accent-soft)] p-3 text-sm whitespace-pre-wrap wrap-anywhere">{state.query}</p>
              <div className="flex items-start gap-3">
                <Bot className="shrink-0 text-[var(--accent)]" size={23} aria-hidden />
                <section className="min-w-0 space-y-3">
                  <h2 className="font-semibold">Knowledge Assistant</h2>
                  <p className="max-w-prose text-sm leading-6 whitespace-pre-wrap wrap-anywhere" role="status">{state.result.answer}</p>
                  {!!state.result.citations.length && <div><h3 className="mb-2 text-sm font-semibold">Sources</h3>
                    <ol className="sp-actions">{state.result.citations.map((source) => (
                      <li className="sp-badge gap-2 wrap-anywhere" key={source.chunk_id}>
                        <BookOpen size={14} className="shrink-0" aria-hidden />[{source.number}] {source.document_title}
                      </li>
                    ))}</ol></div>}
                </section>
              </div>
            </div>
          ) : state.error ? <p role="alert" className="rounded-lg bg-rose-50 p-3 text-sm text-rose-900">{state.error}</p>
            : <div className="grid min-h-56 content-center justify-items-center gap-3 text-center">
              <Bot className="text-[var(--accent)]" size={30} aria-hidden />
              <h2 className="text-xl font-semibold">Ask your knowledge base</h2>
              <p className="sp-muted max-w-sm text-sm">Get a cited answer from documents available to your administrator account.</p>
            </div>}
      </div>
      <form action={action} className="space-y-3 border-t border-[var(--line)] p-4">
        <div className="sp-actions">
          {suggestions.map((suggestion) => <button key={suggestion} type="button" className="sp-button" disabled={pending}
            onClick={() => { setQuery(suggestion); composer.current?.focus(); }}>{suggestion}</button>)}
        </div>
        <label className="grid gap-1 text-sm font-semibold">Question
          <textarea ref={composer} className="sp-input w-full" name="query" value={query} rows={2} required
            maxLength={KNOWLEDGE_QUERY_MAX_BYTES} readOnly={pending} onChange={(event) => setQuery(event.target.value)} />
        </label>
        {tooLong && <p role="alert" className="text-sm text-rose-900">Question exceeds 3,200 UTF-8 bytes.</p>}
        <button className="sp-primary" disabled={pending || tooLong || !query.trim()}><Send size={16} aria-hidden />
          {pending ? "Asking…" : "Ask Knowledge Assistant"}</button>
      </form>
    </div>
  );
}
