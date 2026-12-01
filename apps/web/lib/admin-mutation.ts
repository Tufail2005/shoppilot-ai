"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, useTransition } from "react";

import { ApiError, authenticatedJson } from "./api";
import { prepareAdminAttempt } from "./admin-support";
import { createClient } from "./supabase/browser";

const refusals = new Set([
  "This escalation has already been decided.",
  "This escalation changed since it was reviewed. Reload it.",
  "This proposal cannot be decided in its current state.",
  "This action is not allowed for this proposal.",
  "This request ID was already used for a different decision.",
  "This ticket changed since it was loaded. Reload it.",
  "You already own this ticket.",
  "This ticket is assigned to another administrator.",
  "A pending review must be decided before takeover.",
  "This ticket cannot be taken over in its current state.",
  "This request ID was already used for a different operation.",
  "A customer clarification is already pending.",
  "This ticket has no previous processing generation.",
  "Ticket processing is already active.",
  "A pending review must be decided before returning this ticket to AI.",
  "The linked order has a refund proposal awaiting a decision.",
  "The selected customer message predates the last AI generation.",
  "A newer customer message exists. Reload and select it.",
]);

type Attempt = ReturnType<typeof prepareAdminAttempt>;
type DecisionFields = { expected_fingerprint: string; reason?: string };
type TicketFields = { expected_state: string };
type Submission =
  | [path: `/admin/escalations/${string}/${"approve" | "reject" | "acknowledge"}`, fields: DecisionFields]
  | [path: `/admin/tickets/${string}/takeover`, fields: TicketFields & { reason?: string }]
  | [path: `/admin/tickets/${string}/messages`, fields: TicketFields & {
      visibility: "customer" | "internal"; content: string; request_reply: boolean;
    }]
  | [path: `/admin/tickets/${string}/return-to-ai`, fields: TicketFields & {
      reason_code: "customer_followup" | "previous_processing_failed" | "handoff_complete";
      input_message_id: string; note?: string;
    }];

// One mounted workspace owns the exact wire payload. A refresh must not
// remount it on a marker change: a historical receipt can still be replayed.
export function useAdminMutation(accountId: string) {
  const router = useRouter();
  const saved = useRef<Attempt | null>(null);
  const active = useRef<AbortController | null>(null);
  const authorized = useRef(true);
  const [busy, setBusy] = useState(false);
  const [refreshing, startRefresh] = useTransition();
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    authorized.current = true;
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if (session?.user.id === accountId) return;
      authorized.current = false;
      active.current?.abort();
      saved.current = null;
      setBusy(false);
      setPending(false);
      setNotice("");
    });
    return () => {
      authorized.current = false;
      active.current?.abort();
      data.subscription.unsubscribe();
    };
  }, [accountId]);

  async function send(attempt: Attempt) {
    if (active.current || !authorized.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setNotice("");
    try {
      const { data: { session } } = await createClient().auth.getSession();
      if (controller.signal.aborted) return;
      if (session?.user.id !== accountId) throw new ApiError(401);
      const receipt = await authenticatedJson<{ client_request_id?: string; replayed?: boolean }>(attempt.path, session.access_token, {
        method: "POST",
        body: attempt.body,
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
      }, true, true);
      if (controller.signal.aborted) return;
      if (receipt?.client_request_id !== attempt.key || typeof receipt.replayed !== "boolean") {
        throw new Error("The response did not confirm this request.");
      }
      saved.current = null;
      setPending(false);
      setNotice("Operation recorded.");
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status < 500 && error.status !== 408) {
        saved.current = null;
        setPending(false);
        setNotice(error.detail && refusals.has(error.detail) ? error.detail :
          error.status === 401 || error.status === 403 ? "Administrator access is no longer available." :
            "The operation was not accepted. Review the current information before trying again.");
      } else {
        setPending(true);
        setNotice("The operation may have committed. Retry the same request to confirm its outcome.");
      }
    } finally {
      if (active.current === controller) active.current = null;
      if (!controller.signal.aborted) {
        setBusy(false);
        startRefresh(() => router.refresh());
      }
    }
  }

  return {
    submit(...[path, fields]: Submission) {
      if (saved.current || active.current || !authorized.current) return;
      saved.current = prepareAdminAttempt(path, fields, crypto.randomUUID());
      void send(saved.current);
    },
    retry() {
      if (saved.current) void send(saved.current);
    },
    busy: busy || refreshing, pending, notice,
  };
}
