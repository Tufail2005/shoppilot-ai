import { createServerClient } from "@supabase/ssr";
import { isAuthRetryableFetchError } from "@supabase/supabase-js";
import { NextResponse, type NextRequest } from "next/server";

import { getSupabaseServerConfig } from "./lib/supabase/env";

const PROTECTED_PREFIXES = ["/account", "/cart", "/chat", "/dashboard", "/orders", "/tickets"];
export const AUTH_CHECK_TIMEOUT_MS = 5000;

class AuthCheckTimeoutError extends Error {
  readonly status = 503;
  constructor() {
    super("Auth check timed out");
    this.name = "AuthCheckTimeoutError";
  }
}

async function getUserBounded(
  getUser: () => Promise<{ data: { user: { id: string } | null }; error: unknown }>,
  timeoutMs: number,
) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      getUser(),
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => reject(new AuthCheckTimeoutError()), timeoutMs);
      }),
    ]);
  } catch (err) {
    if (err instanceof AuthCheckTimeoutError) {
      return { data: { user: null }, error: err };
    }
    throw err;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

export async function proxy(request: NextRequest) {
  const pathname = request.nextUrl.pathname;
  const { url, anonKey, cookieName } = getSupabaseServerConfig();

  let supabaseResponse = NextResponse.next({
    request,
  });
  const authHeaders = new Headers();

  const supabase = createServerClient(url, anonKey, {
    cookieOptions: { name: cookieName },
    cookies: {
      getAll() {
        return request.cookies.getAll();
      },
      setAll(cookiesToSet, headers) {
        for (const { name, value } of cookiesToSet) {
          request.cookies.set(name, value);
        }
        const next = NextResponse.next({
          request,
        });
        for (const cookie of supabaseResponse.cookies.getAll()) {
          next.cookies.set(cookie);
        }
        for (const { name, value, options } of cookiesToSet) {
          next.cookies.set(name, value, options);
        }
        for (const [name, value] of Object.entries(headers)) authHeaders.set(name, value);
        if (next.cookies.getAll().length && !authHeaders.has("cache-control")) {
          authHeaders.set("cache-control", "private, no-store");
        }
        supabaseResponse = next;
      },
    },
  });

  const {
    data: { user },
    error,
  } = await getUserBounded(() => supabase.auth.getUser(), AUTH_CHECK_TIMEOUT_MS);

  const isProtected = PROTECTED_PREFIXES.some((prefix) =>
    pathname === prefix || pathname.startsWith(`${prefix}/`),
  );

  if (isProtected && !user) {
    if (
      error &&
      (error instanceof AuthCheckTimeoutError ||
        isAuthRetryableFetchError(error) ||
        (typeof (error as { status?: unknown }).status === "undefined") ||
        (error as { status?: number }).status === 429 ||
        ((error as { status?: number }).status ?? 0) >= 500)
    ) {
      // Verification is inconclusive. Keep protected routes closed and let
      // the user retry without clearing their existing session.
      return new NextResponse(
        "Account check unavailable. Refresh the page to try again.",
        {
          status: 503,
          headers: {
            "Cache-Control": "no-store",
            "Content-Type": "text/plain; charset=utf-8",
          },
        },
      );
    }

    const loginUrl = request.nextUrl.clone();
    loginUrl.pathname = "/login";
    loginUrl.search = "";
    loginUrl.searchParams.set(
      "redirectTo",
      `${request.nextUrl.pathname}${request.nextUrl.search}`,
    );

    const redirect = NextResponse.redirect(loginUrl);

    // A failed getUser() may have refreshed or cleared the session; carry
    // those cookies so the browser does not keep a stale token.
    for (const cookie of supabaseResponse.cookies.getAll()) {
      redirect.cookies.set(cookie);
    }

    authHeaders.forEach((value, name) => redirect.headers.set(name, value));
    if (!redirect.headers.has("cache-control")) redirect.headers.set("Cache-Control", "private, no-store");
    return redirect;
  }

  authHeaders.forEach((value, name) => supabaseResponse.headers.set(name, value));
  if ((user || isProtected) && !supabaseResponse.headers.has("cache-control")) {
    supabaseResponse.headers.set("Cache-Control", "private, no-store");
  }
  return supabaseResponse;
}

export const config = {
  matcher: [
    /*
     * Run on all request paths except:
     * - _next/static (static files)
     * - _next/image (image optimization files)
     * - favicon.ico and other static assets
     */
    "/((?!_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp)$).*)",
  ],
};
