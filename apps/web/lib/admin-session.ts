import { redirect } from "next/navigation";

import { ApiError, type Me } from "./api";
import { chatAccessFailure } from "./chat-access";
import { verifiedAccount } from "./customer-session";
import { safeRedirect } from "./login-redirect";

export async function requireAdmin(path: string): Promise<
  | { kind: "admin"; me: Me; token: string }
  | { kind: "denied" | "unavailable" }
> {
  let outcome: "login" | "denied" | "unavailable" = "login";
  try {
    const account = await verifiedAccount();
    if (account?.me.role === "admin") return { kind: "admin", ...account };
    if (account) outcome = "denied";
  } catch (error) {
    outcome = chatAccessFailure(error instanceof ApiError ? error.status : 0);
  }
  if (outcome === "login") {
    redirect(`/login?${new URLSearchParams({ redirectTo: safeRedirect(path) })}`);
  }
  return { kind: outcome };
}
