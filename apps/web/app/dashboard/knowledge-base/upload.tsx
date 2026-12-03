"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, useTransition, type FormEvent } from "react";

import { ApiError } from "@/lib/api";
import { uploadAdminDocument, type DocumentVisibility } from "@/lib/admin-workspaces";
import { createClient } from "@/lib/supabase/browser";

const button = "rounded border px-3 py-2 disabled:opacity-50";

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

  function reset(nextFile: File | null) {
    setFile(nextFile);
    setResult({ kind: "idle" });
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
    <section className="space-y-3 rounded-xl border border-black/10 bg-white p-5">
      <h2 className="text-xl font-semibold">Upload a document</h2>
      <form className="space-y-3" onSubmit={submit}>
        <label className="grid gap-1">PDF file (required, up to 20 MiB)
          <input type="file" accept="application/pdf" required disabled={uploading}
            onChange={(event) => reset(event.target.files?.[0] ?? null)} />
        </label>
        <p className="text-sm">The document title is derived from the file name.</p>
        <label className="grid gap-1">Visibility
          <select className="rounded border p-1" value={visibility} disabled={uploading}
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
        <button className={button} type="submit" disabled={!canSubmit}>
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
