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
  await fetch(adminUrl(`/users/${user.id}`), {
    method: "DELETE",
    headers: serviceHeaders(),
  });
}

export async function signIn(
  page: Page,
  user: TestUser,
): Promise<void> {
  await page.getByLabel("Email").fill(user.email);
  await page.getByLabel("Password").fill(user.password);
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
