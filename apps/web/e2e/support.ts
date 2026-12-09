/**
 * Shared helpers for the browser acceptance suite.
 *
 * Everything talks to the local stack only. Test users are created
 * through the GoTrue admin API and deleted afterwards; deleting the auth
 * user cascades to the profile, conversations and messages. No token or
 * key is ever logged.
 */
import { createHmac } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";

import type { BrowserContext, Page } from "@playwright/test";
import { createClient } from "@supabase/supabase-js";

// Documented Supabase CLI local demo keys (`supabase status`). Local
// stack only; CI can override them with E2E_* variables.
const LOCAL_SERVICE_ROLE_KEY =
  "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." +
  "eyJpc3MiOiJzdXBhYmFzZS1kZW1vIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIs" +
  "ImV4cCI6MTk4MzgxMjk5Nn0." +
  "EGIM96RAZx35lJzdJsyH-qQwv8Hdp7fsn3W0YpN81IU";

const LOCAL_JWT_SECRET =
  "super-secret-jwt-token-with-at-least-32-characters-long";

function readLocalEnv(): Record<string, string> {
  try {
    const text = readFileSync(path.join(__dirname, "..", ".env"), "utf8");
    const entries: [string, string][] = [];

    for (const raw of text.split(/\r?\n/)) {
      const match = /^([A-Z0-9_]+)=(.*)$/.exec(raw.trim());
      if (match) {
        entries.push([match[1], match[2]]);
      }
    }

    return Object.fromEntries(entries);
  } catch {
    return {};
  }
}

const localEnv = readLocalEnv();

export const PUBLIC_SUPABASE_URL =
  process.env.E2E_PUBLIC_SUPABASE_URL ??
  localEnv.NEXT_PUBLIC_SUPABASE_URL ??
  "http://127.0.0.1:54321";

/** Supabase's derived auth cookie: `sb-<first hostname label>-auth-token`. */
export const AUTH_COOKIE_NAME = `sb-${
  new URL(PUBLIC_SUPABASE_URL).hostname.split(".")[0]
}-auth-token`;

function serviceHeaders(): Record<string, string> {
  const key =
    process.env.E2E_SERVICE_ROLE_KEY ?? LOCAL_SERVICE_ROLE_KEY;

  return {
    apikey: key,
    Authorization: `Bearer ${key}`,
    "Content-Type": "application/json",
  };
}

export type TestRole = "customer" | "admin";

export type TestUser = {
  id: string;
  email: string;
  password: string;
};

function adminUrl(pathname: string): string {
  return `${PUBLIC_SUPABASE_URL}/auth/v1/admin${pathname}`;
}

/** Create a confirmed user with an isolated email and a fresh password. */
export async function createTestUser(role: TestRole): Promise<TestUser> {
  const email = `e2e+${Date.now()}-${Math.random()
    .toString(16)
    .slice(2)}@example.test`;
  const password = `E2e-${Math.random().toString(36).slice(2)}-Aa1!`;

  const created = await fetch(adminUrl("/users"), {
    method: "POST",
    headers: serviceHeaders(),
    body: JSON.stringify({ email, password, email_confirm: true }),
  });

  if (!created.ok) {
    throw new Error(`Test user creation failed (${created.status})`);
  }

  const user = (await created.json()) as { id: string };

  if (role !== "customer") {
    const patched = await fetch(
      `${PUBLIC_SUPABASE_URL}/rest/v1/profiles?id=eq.${user.id}`,
      {
        method: "PATCH",
        headers: {
          ...serviceHeaders(),
          Prefer: "return=representation",
        },
        body: JSON.stringify({ role }),
      },
    );

    if (!patched.ok) {
      throw new Error(`Test role update failed (${patched.status})`);
    }

    const rows = (await patched.json()) as unknown[];

    if (rows.length !== 1) {
      throw new Error("Test role update touched no profile row");
    }
  }

  return { id: user.id, email, password };
}

export async function deleteTestUser(user: TestUser): Promise<void> {
  const response = await fetch(adminUrl(`/users/${user.id}`), {
    method: "DELETE",
    headers: serviceHeaders(),
  });
  if (!response.ok) throw new Error(`Auth fixture cleanup failed (${response.status})`);
}

export function disposableCommerceStack(): boolean {
  const url = new URL(PUBLIC_SUPABASE_URL);
  return /^shoppilot_phase610_[0-9a-f]{12}$/.test(process.env.E2E_DISPOSABLE_STACK ?? "") &&
    url.hostname === "127.0.0.1" && Number(url.port) > 54322 &&
    Boolean(process.env.E2E_SERVICE_ROLE_KEY);
}

export async function commerceFixture<T>(
  resource: "products" | "cart_items" | "orders" | "order_items" | "tickets" | "ticket_messages" | "audit_logs" | "documents" | "document_chunks",
  method: "POST" | "DELETE",
  data: string | Record<string, unknown>,
): Promise<T> {
  if (!disposableCommerceStack()) throw new Error("Commerce fixtures require the disposable stack");
  const target = `${PUBLIC_SUPABASE_URL}/rest/v1/${resource}${typeof data === "string" ? `?${data}` : ""}`;
  const response = await fetch(target, {
    method,
    headers: { ...serviceHeaders(), Prefer: "return=representation" },
    body: typeof data === "string" ? undefined : JSON.stringify(data),
  });
  if (!response.ok) throw new Error(`Commerce fixture ${method} ${resource} failed (${response.status})`);
  const rows = await response.json() as T[];
  return rows[0];
}

export async function deleteCommerceUser(user: TestUser) {
  await commerceFixture("audit_logs", "DELETE", `actor_id=eq.${user.id}`);
  await commerceFixture("cart_items", "DELETE", `customer_id=eq.${user.id}`);
  await commerceFixture("tickets", "DELETE", `customer_id=eq.${user.id}`);
  await commerceFixture("orders", "DELETE", `customer_id=eq.${user.id}`);
  await deleteTestUser(user);
}

export async function refreshDisposableSession(page: Page, user: TestUser) {
  if (!disposableCommerceStack()) throw new Error("Session refresh requires the disposable stack");
  const cookie = (await page.context().cookies()).find(({ name }) => name === AUTH_COOKIE_NAME);
  if (!cookie?.value.startsWith("base64-")) throw new Error("Test session cookie is missing");
  const session: { refresh_token: string } = JSON.parse(
    Buffer.from(cookie.value.slice("base64-".length), "base64url").toString(),
  );
  const anonKey = process.env.E2E_ANON_KEY;
  if (!anonKey) throw new Error("Disposable anon key is missing");
  const supabase = createClient(PUBLIC_SUPABASE_URL, anonKey, {
    auth: { persistSession: false, autoRefreshToken: false },
  });
  const { data, error } = await supabase.auth.refreshSession({ refresh_token: session.refresh_token });
  if (error || !data.session || data.session.user.id !== user.id) {
    throw new Error("Disposable session refresh failed");
  }
  await page.context().addCookies([{
    ...cookie, value: `base64-${Buffer.from(JSON.stringify(data.session)).toString("base64url")}`,
  }]);
  // Deliver the same event the Supabase client broadcasts across tabs.
  await page.evaluate(({ name, session }) => {
    const channel = new BroadcastChannel(name);
    channel.postMessage({ event: "TOKEN_REFRESHED", session });
    channel.close();
  }, { name: cookie.name, session: data.session });
}

export async function signIn(
  page: Page,
  user: TestUser,
): Promise<void> {
  await page.getByLabel("Email").fill(user.email);
  await page.getByLabel("Password", { exact: true }).fill(user.password);
  await page.getByRole("button", { name: "Sign in" }).click();
}

function base64url(value: string | Buffer): string {
  return Buffer.from(value)
    .toString("base64")
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

/**
 * A structurally valid session cookie whose access token is signed with
 * the local JWT secret but already expired.
 */
export function expiredSessionCookie(userId: string): string {
  const now = Math.floor(Date.now() / 1000);
  const header = base64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payload = base64url(
    JSON.stringify({
      sub: userId,
      aud: "authenticated",
      role: "authenticated",
      iat: now - 7200,
      exp: now - 3600,
    }),
  );
  const secret = process.env.E2E_JWT_SECRET ?? LOCAL_JWT_SECRET;
  const signature = createHmac("sha256", secret)
    .update(`${header}.${payload}`)
    .digest("base64url");

  return `base64-${base64url(
    JSON.stringify({
      access_token: `${header}.${payload}.${signature}`,
      token_type: "bearer",
      expires_in: 3600,
      expires_at: now - 3600,
      refresh_token: "e2e-invalid-refresh-token",
      user: { id: userId, aud: "authenticated", role: "authenticated" },
    }),
  )}`;
}

export async function authCookieNames(
  context: BrowserContext,
): Promise<string[]> {
  return (await context.cookies())
    .map((cookie) => cookie.name)
    .filter((name) => /^sb-.*-auth-token$/.test(name))
    .sort();
}
