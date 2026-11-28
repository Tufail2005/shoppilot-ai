import type { Metadata } from "next";
import Link from "next/link";
import { redirect } from "next/navigation";

import { ApiError, getMe } from "@/lib/api";
import {
  chatAccessFailure,
  type ChatAccessFailure,
} from "@/lib/chat-access";
import { createClient } from "@/lib/supabase/server";
import { ChatClient } from "./chat-client";

export const metadata: Metadata = {
  title: "Support chat",
  description: "Ask the ShopPilot AI support assistant about your orders.",
};

function AccessDenied() {
  return (
    <main className="flex min-h-screen items-center justify-center bg-slate-950 p-6 text-slate-100">
      <div className="max-w-md rounded-2xl bg-slate-900 p-8 text-center">
        <h1 className="text-xl font-semibold">Customer accounts only</h1>
        <p className="mt-3 text-sm leading-6 text-slate-400">
          You are signed in, but support chat is available to customer
          accounts.
        </p>
        <Link
          href="/"
          className="mt-6 inline-block rounded-xl bg-indigo-500 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-400"
        >
          Back to home
        </Link>
      </div>
    </main>
  );
}

function VerificationUnavailable() {
  return (
    <main className="flex min-h-screen items-center justify-center bg-slate-950 p-6 text-slate-100">
      <div className="max-w-md rounded-2xl bg-slate-900 p-8 text-center">
        <h1 className="text-xl font-semibold">Account check unavailable</h1>
        <p className="mt-3 text-sm leading-6 text-slate-400">
          We could not verify your account right now. Your session has not
          been discarded. Refresh the page to try again.
        </p>
        <Link
          href="/"
          className="mt-6 inline-block rounded-xl bg-slate-800 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700"
        >
          Back to home
        </Link>
      </div>
    </main>
  );
}

export default async function ChatPage() {
  const supabase = await createClient();
  const {
    data: { session },
  } = await supabase.auth.getSession();

  if (!session) {
    redirect("/login?redirectTo=/chat");
  }

  let outcome: "customer" | ChatAccessFailure;

  try {
    const me = await getMe(session.access_token);
    outcome = me.role === "customer" ? "customer" : "denied";
  } catch (cause) {
    outcome = chatAccessFailure(
      cause instanceof ApiError ? cause.status : 0,
    );
  }

  if (outcome === "login") {
    redirect("/login?redirectTo=/chat");
  }

  if (outcome === "denied") {
    return <AccessDenied />;
  }

  if (outcome === "unavailable") {
    return <VerificationUnavailable />;
  }

  return <ChatClient />;
}
