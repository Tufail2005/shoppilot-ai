import { cache } from "react";
import { redirect } from "next/navigation";

import { ApiError, getMe, type Me } from "./api";
import { chatAccessFailure } from "./chat-access";
import { safeRedirect } from "./login-redirect";
import { createClient } from "./supabase/server";

export const verifiedAccount = cache(async () => {
  const supabase = await createClient();
  const { data: { session } } = await supabase.auth.getSession();
  if (!session) return null;
  return { me: await getMe(session.access_token), token: session.access_token };
});

export async function navigationAccount(): Promise<Me | null> {
  try {
    return (await verifiedAccount())?.me ?? null;
  } catch {
    return null;
  }
}

export async function requireCustomer(path: string): Promise<
  | { kind: "customer"; me: Me; token: string }
  | { kind: "denied" | "unavailable" }
> {
  let outcome: "login" | "denied" | "unavailable" = "login";
  try {
    const verified = await verifiedAccount();
    if (verified?.me.role === "customer") return { kind: "customer", ...verified };
    if (verified) outcome = "denied";
  } catch (error) {
    outcome = chatAccessFailure(error instanceof ApiError ? error.status : 0);
  }

  if (outcome === "login") {
    redirect(`/login?${new URLSearchParams({ redirectTo: safeRedirect(path) })}`);
  }
  return { kind: outcome };
}
