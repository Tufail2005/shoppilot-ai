"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";

import { StatusBadge, Timestamp } from "@/app/components/commerce";
import { ApiError } from "@/lib/api";
import {
  deleteAdminDocument,
  findAdminDocument,
  updateAdminDocumentVisibility,
  type AdminDocument,
  type DocumentVisibility,
} from "@/lib/admin-workspaces";
import { createClient } from "@/lib/supabase/browser";
import { ConfirmationDialog } from "../confirmation-dialog";

const button = "sp-button";

type Action = "public" | "internal" | "delete";

const claimText = {
  live: "Ingestion claim is live.",
  expired: "The ingestion claim has expired.",
  unclaimed: "Processing has no active ingestion claim.",
} as const;

export function DocumentRow({ accountId, document, snapshot }: {
  accountId: string; document: AdminDocument; snapshot: string;
}) {
  const router = useRouter();
  const request = useRef<AbortController | null>(null);
  const latestSnapshot = useRef(snapshot);
  const [observed, setObserved] = useState<{ snapshot: string; document: AdminDocument | null }>();
  const [denied, setDenied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<{ action: "public" | "delete"; visibility: DocumentVisibility } | null>(null);
  const shown = denied ? null : observed?.snapshot === snapshot ? observed.document : document;
  const stale = pending !== null && pending.visibility !== shown?.visibility;

  useLayoutEffect(() => { latestSnapshot.current = snapshot; }, [snapshot]);
  useEffect(() => {
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id !== accountId) request.current?.abort();
    });
    return () => {
      data.subscription.unsubscribe();
      request.current?.abort();
    };
  }, [accountId]);

  async function run(action: Action) {
    if (busy || request.current || !shown) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setNotice("");
    let requestError: unknown = null;
    let deletionConfirmed = false;
    const authorizationLost = (error: unknown) =>
      error instanceof ApiError && (error.status === 401 || error.status === 403);
    try {
      const { data: { session } } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (session?.user.id !== accountId) throw new ApiError(401);
      const token = session.access_token;
      try {
        if (action === "delete") {
          deletionConfirmed =
            await deleteAdminDocument(token, shown.id, controller.signal) === "deleted";
        } else {
          await updateAdminDocumentVisibility(token, shown.id, action, controller.signal);
        }
      } catch (error) {
        if (authorizationLost(error)) throw error;
        requestError = error;
      }
      if (controller.signal.aborted) return;
      const found = await findAdminDocument(token, shown.id, controller.signal);
      if (controller.signal.aborted) return;
      if (latestSnapshot.current !== snapshot) {
        setNotice(deletionConfirmed
          ? "The database delete returned success; stored file cleanup is best effort. Refreshing the list."
          : "The list changed while this action was being checked. Refreshing the current state.");
        router.refresh();
        return;
      }
      setObserved({ snapshot, document: found });
      if (action === "delete") {
        setNotice(found
          ? "Observed: the document record still exists."
          : deletionConfirmed
            ? "Deleted. The database record and chunks are gone; stored file cleanup is best effort."
            : "Observed: the document no longer exists.");
      } else if (!found) {
        setNotice("Observed: the document no longer exists.");
      } else {
        setNotice(`Observed: the document is now ${found.visibility}.`);
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (authorizationLost(error)) {
        setDenied(true);
        setNotice("Administrator access is no longer available.");
        router.refresh();
        return;
      }
      setNotice(deletionConfirmed
          ? "The database delete returned success; stored file cleanup is best effort. The current state could not be re-read."
          : requestError instanceof ApiError && requestError.status < 500 &&
              requestError.status !== 408 && requestError.detail
            ? requestError.detail
            : "The change was not confirmed. Refresh the page to check the current state.");
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  function ask(action: Action) {
    if (action === "internal") {
      void run(action);
      return;
    }
    if (shown) setPending({ action, visibility: shown.visibility });
  }

  return (
    <tr>
      {shown ? <>
        <td>
          <h3 className="wrap-anywhere font-semibold">{shown.title}</h3>
          <p className="sp-muted text-xs">Document ID: {shown.id}</p>
        </td>
        <td><StatusBadge value={shown.visibility} /></td>
        <td className="tabular-nums">{shown.version}</td>
        <td>
          <StatusBadge value={shown.status} />
          {shown.failure_message && <p role="status" className="mt-1">Failure: {shown.failure_message}
            {shown.failure_stage && <> (stage: {shown.failure_stage})</>}.</p>}
          {shown.ingestion_claim && <p className="sp-muted mt-1 text-xs">{claimText[shown.ingestion_claim]}</p>}
        </td>
        <td className="whitespace-nowrap text-xs">
          <p>Created <Timestamp value={shown.created_at} /></p>
          <p className="sp-muted">Updated <Timestamp value={shown.updated_at} /></p>
        </td>
      </> : <td colSpan={5}>{!denied && <p role="status">This document is no longer in the list. Refresh to reconcile the page.</p>}</td>}
      <td className="relative">
        {shown && <div className="sp-actions">
          {shown.visibility === "internal"
            ? <button className={button} type="button" disabled={busy}
                onClick={() => ask("public")}>Make public</button>
            : <button className={button} type="button" disabled={busy}
                onClick={() => ask("internal")}>Make internal</button>}
          <button className={button} type="button" disabled={busy}
            onClick={() => ask("delete")}>Delete</button>
        </div>}
      <p role="status" className={!busy && !notice ? "sr-only" : undefined}>
        {busy ? "Updating the document and checking its current state…" : notice}
      </p>
      {pending && <ConfirmationDialog
        title={pending.action === "public" ? "Confirm public visibility" : "Confirm deletion"}
        confirmLabel={pending.action === "public" ? "Make public" : "Delete document"}
        disabled={busy || stale} onCancel={() => setPending(null)}
        onSubmit={(event) => {
          event.preventDefault();
          if (busy || stale) return;
          void run(pending.action);
          setPending(null);
        }}>
        {stale ? <p role="alert">The document changed. Review its current state before proceeding.</p> :
          <p>{pending.action === "public"
            ? "This makes the document readable by customers."
            : "This deletes the document record and its chunks. Stored file cleanup is best effort."}</p>}
      </ConfirmationDialog>}
      </td>
    </tr>
  );
}
