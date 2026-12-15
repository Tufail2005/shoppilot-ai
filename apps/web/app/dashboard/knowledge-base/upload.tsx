"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, useTransition, type FormEvent } from "react";

import { ApiError } from "@/lib/api";
import { uploadAdminDocument, type DocumentVisibility } from "@/lib/admin-workspaces";
import { createClient } from "@/lib/supabase/browser";
import { maxPdfLabel, pdfSelectionError } from "./pdf-selection";

const button = "sp-button";

type Result =
  | { kind: "idle" }
  | { kind: "uploading" }
  | { kind: "ready"; title: string }
  | { kind: "failed"; title: string; message: string }
  | { kind: "accepted"; message: string }
  | { kind: "refused"; message: string }
  | { kind: "unknown"; message: string; checked: boolean };

export function DocumentUpload({ accountId }: { accountId: string }) {
  const router = useRouter();
  const request = useRef<AbortController | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [visibility, setVisibility] = useState<DocumentVisibility>("internal");
  const [publicConfirmed, setPublicConfirmed] = useState(false);
  const [result, setResult] = useState<Result>({ kind: "idle" });
  const [checking, startCheck] = useTransition();
  const uploading = result.kind === "uploading";
  const needsConfirmation = visibility === "public";
  const canSubmit = !!file && !uploading && (!needsConfirmation || publicConfirmed);
  const status = result.kind === "uploading" ? "Uploading. Ingestion progress is not measurable here." : "";

  useEffect(() => {
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) request.current?.abort();
    });
    return () => {
      data.subscription.unsubscribe();
      request.current?.abort();
    };
  }, [accountId]);

  function selectFiles(files: FileList, dropped = false) {
    if (uploading || request.current) return;
    const error = files.length || dropped ? pdfSelectionError(files) : null;
    setFile(error ? null : files[0] ?? null);
    setPublicConfirmed(false);
    setResult(error ? { kind: "refused", message: error } : { kind: "idle" });
    if (!input.current) return;
    if (error) input.current.value = "";
    else if (dropped) input.current.files = files;
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || !file || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setResult({ kind: "uploading" });
    try {
      const { data: { session } } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (session?.user.id !== accountId) throw new ApiError(401);
      const document = await uploadAdminDocument(
        session.access_token, file, visibility, controller.signal,
      );
      if (controller.signal.aborted) return;
      if (document.status === "ready") {
        setResult({ kind: "ready", title: document.title });
        router.refresh();
      } else if (document.status === "failed") {
        setResult({
          kind: "failed",
          title: document.title,
          message: document.failure_message ?? "Document ingestion failed.",
        });
        router.refresh();
      } else {
        setResult({
          kind: "accepted",
          message: "The upload was accepted but has not finished. Refresh the document list to check its status.",
        });
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status < 500 && error.status !== 408) {
        if (error.status === 401 || error.status === 403) router.refresh();
        setResult({
          kind: "refused",
          message: error.detail && error.status !== 429
            ? error.detail : "The upload was not accepted. Review the file and try again.",
        });
      } else {
        setResult({
          kind: "unknown",
          message: "The upload may have completed. Refresh the document list to check its title before uploading again.",
          checked: false,
        });
      }
    } finally {
      if (request.current === controller) request.current = null;
    }
  }

  return (
    <section id="upload-document" className="sp-card scroll-mt-4 space-y-3" tabIndex={-1}>
      <h2 className="text-xl font-semibold">Upload a document</h2>
      <p className="sp-muted text-sm">The document title is derived from the file name. Ingestion starts on upload.</p>
      <form className="space-y-3" onSubmit={submit}>
        <div className="grid grid-cols-1 justify-items-center gap-2 rounded-lg border-2 border-dashed border-[var(--line)] bg-[var(--canvas)] px-3 py-5 text-center focus-within:border-[var(--accent)]"
          onDragOver={(event) => {
            if (!event.dataTransfer.types.includes("Files")) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = uploading ? "none" : "copy";
          }}
          onDrop={(event) => {
            if (!event.dataTransfer.types.includes("Files")) return;
            event.preventDefault();
            selectFiles(event.dataTransfer.files, true);
          }}>
          <svg className="size-7 text-[var(--accent)]" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
            <path d="M12 16V4m-4 4 4-4 4 4M4 15v5h16v-5" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          <label htmlFor="document-pdf" className="font-semibold">Drop a PDF or choose a file</label>
          <p className="sp-muted text-sm" id="document-pdf-limit">One PDF, up to {maxPdfLabel}</p>
          <input ref={input} id="document-pdf" className="max-w-full text-sm file:mr-2 file:rounded-md file:border-0 file:bg-[var(--surface)] file:px-3 file:py-1.5 file:font-semibold file:text-[var(--accent)]"
            type="file" accept="application/pdf,.pdf" aria-describedby="document-pdf-limit" required disabled={uploading}
            onChange={(event) => { if (event.target.files) selectFiles(event.target.files); }} />
        </div>
        <label className="grid max-w-sm gap-1 text-sm">Visibility
          <select className="sp-input" value={visibility} disabled={uploading}
            onChange={(event) => {
              setVisibility(event.target.value as DocumentVisibility);
              setPublicConfirmed(false);
            }}>
            <option value="internal">Internal (administrators only)</option>
            <option value="public">Public (readable by customers)</option>
          </select>
        </label>
        {needsConfirmation && <label className="flex items-start gap-2">
          <input type="checkbox" checked={publicConfirmed} disabled={uploading}
            onChange={(event) => setPublicConfirmed(event.target.checked)} />
          <span>I confirm this document will be readable by customers.</span>
        </label>}
        <button className={`${button} sp-primary`} type="submit" disabled={!canSubmit}>
          {uploading ? "Uploading…" : needsConfirmation ? "Upload public document" : "Upload internal document"}
        </button>
      </form>
      <p role="status" aria-busy={uploading} className={status ? undefined : "sr-only"}>{status}</p>
      {result.kind === "ready" && <p role="status">
        Ingestion completed and the document is ready: <strong>{result.title}</strong>.
      </p>}
      {result.kind === "failed" && <div role="alert">
        <p>The document was saved but ingestion failed: <strong>{result.title}</strong>.</p>
        <p>{result.message}</p>
        <p>This upload was not retried. Select a new file to start another upload.</p>
      </div>}
      {result.kind === "accepted" && <p role="status">{result.message}</p>}
      {result.kind === "refused" && <p role="alert">{result.message}</p>}
      {result.kind === "unknown" && <div role="alert">
        <p>{result.message}</p>
        <button className={button} type="button" disabled={result.checked}
          onClick={() => {
            setResult({ ...result, checked: true });
            startCheck(() => router.refresh());
          }}>Check the document list</button>
      </div>}
      <p role="status" className={result.kind === "unknown" && result.checked ? undefined : "sr-only"}>
        {result.kind === "unknown" && result.checked && (checking
          ? "Checking the document list…"
          : "Check the current list or its error before uploading again. A matching title does not confirm this upload.")}
      </p>
    </section>
  );
}
