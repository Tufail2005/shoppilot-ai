import { AuthApiError, AuthRetryableFetchError, AuthSessionMissingError } from "@supabase/supabase-js";
import type { SetAllCookies } from "@supabase/ssr";
import { NextRequest } from "next/server";
import { afterEach, expect, it, vi } from "vitest";

import { AUTH_CHECK_TIMEOUT_MS, proxy } from "../../proxy";

const { getUser, captureCookies } = vi.hoisted(() => ({ getUser: vi.fn(), captureCookies: vi.fn() }));
vi.mock("@supabase/ssr", () => ({
  createServerClient: (_url: string, _key: string, options: { cookies: { setAll: SetAllCookies } }) => {
    captureCookies(options.cookies.setAll);
    return { auth: { getUser } };
  },
}));
vi.mock("./env", () => ({
  getSupabaseServerConfig: () => ({}),
}));

afterEach(() => {
  getUser.mockReset();
  captureCookies.mockReset();
});

const authHeaders = {
  "Cache-Control": "private, no-cache, no-store, must-revalidate, max-age=0",
  Expires: "0",
  Pragma: "no-cache",
};

function authCookieWrites() {
  const setAll: SetAllCookies = captureCookies.mock.lastCall![0];
  setAll([{ name: "auth.0", value: "test", options: { path: "/", httpOnly: true } }], authHeaders);
  setAll([{ name: "auth.1", value: "", options: { path: "/", maxAge: 0 } }], {});
}

it.each(["/products", "/account"])("keeps refreshed cookies and their cache policy on %s", async (path) => {
  getUser.mockImplementation(() => {
    authCookieWrites();
    return { data: { user: { id: "test-customer" } }, error: null };
  });
  const response = await proxy(new NextRequest(`http://localhost${path}`));
  expect(response.cookies.getAll().map(({ name }) => name)).toEqual(["auth.0", "auth.1"]);
  for (const [name, value] of Object.entries(authHeaders)) expect(response.headers.get(name)).toBe(value);
  getUser.mockResolvedValue({ data: { user: null }, error: new AuthSessionMissingError() });
  const anonymous = await proxy(new NextRequest("http://localhost/products"));
  expect(anonymous.cookies.getAll()).toEqual([]);
  expect(anonymous.headers.get("cache-control")).toBeNull();
});

it("keeps cleared cookies and cache headers on a replacement redirect", async () => {
  getUser.mockImplementation(() => {
    authCookieWrites();
    return { data: { user: null }, error: new AuthSessionMissingError() };
  });
  const response = await proxy(new NextRequest("http://localhost/chat"));
  expect(response.status).toBe(307);
  expect(response.cookies.get("auth.1")?.maxAge).toBe(0);
  expect(response.headers.get("pragma")).toBe("no-cache");
  expect(response.headers.get("cache-control")).toBe(authHeaders["Cache-Control"]);
});

it("does not forward staged cookie changes on a protected auth outage", async () => {
  getUser.mockImplementation(() => {
    authCookieWrites();
    return { data: { user: null }, error: new AuthRetryableFetchError("offline", 0) };
  });
  const response = await proxy(new NextRequest("http://localhost/chat"));
  expect(response.status).toBe(503);
  expect(response.cookies.getAll()).toEqual([]);
  expect(response.headers.get("cache-control")).toBe("no-store");
});

it.each(["/account", "/account/settings", "/orders/123", "/tickets/new", "/tickets/123"])(
  "protects %s and preserves the query in the login return path",
  async (pathname) => {
    getUser.mockResolvedValue({ data: { user: null }, error: new AuthSessionMissingError() });
    const response = await proxy(new NextRequest(`http://localhost${pathname}?offset=20`));
    expect(new URL(response.headers.get("location")!).searchParams.get("redirectTo"))
      .toBe(`${pathname}?offset=20`);
  },
);

it.each(["/account-public", "/orders-public", "/products", "/products/10000000-0000-0000-0000-000000000001"])("keeps %s public", async (path) => {
  getUser.mockResolvedValue({ data: { user: null }, error: new AuthSessionMissingError() });
  expect((await proxy(new NextRequest(`http://localhost${path}`))).status).toBe(200);
});

it("marks authenticated account responses private", async () => {
  getUser.mockResolvedValue({ data: { user: { id: "test-customer" } }, error: null });
  const response = await proxy(new NextRequest("http://localhost/account"));
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
});

it.each([
  new AuthSessionMissingError(),
  new AuthApiError("Invalid JWT", 401, "bad_jwt"),
  new AuthApiError("Invalid refresh token", 400, "refresh_token_not_found"),
])("redirects missing or rejected credentials: $name $status", async (error) => {
  getUser.mockResolvedValue({ data: { user: null }, error });

  const response = await proxy(new NextRequest("http://localhost/chat?order=1"));

  expect(response.status).toBe(307);
  expect(response.headers.get("location")).toBe(
    "http://localhost/login?redirectTo=%2Fchat%3Forder%3D1",
  );
});

it.each([
  new AuthRetryableFetchError("fetch failed", 0),
  new AuthApiError("Rate limited", 429, "over_request_rate_limit"),
  new AuthApiError("Unavailable", 503, "unexpected_failure"),
])("blocks protected routes during an auth outage: $name $status", async (error) => {
  getUser.mockResolvedValue({ data: { user: null }, error });

  const response = await proxy(new NextRequest("http://localhost/chat"));

  expect(response.status).toBe(503);
  expect(response.headers.get("location")).toBeNull();
  expect(response.headers.get("set-cookie")).toBeNull();
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(await response.text()).toContain("Account check unavailable");
});

it("bounds a stalled auth gateway check under 10s and returns 503 without clearing cookies", async () => {
  expect(AUTH_CHECK_TIMEOUT_MS).toBeLessThan(10_000);
  vi.useFakeTimers();
  try {
    getUser.mockImplementation(() => new Promise(() => {}));
    const pending = proxy(new NextRequest("http://localhost/chat"));
    await vi.advanceTimersByTimeAsync(AUTH_CHECK_TIMEOUT_MS + 50);
    const response = await pending;
    expect(response.status).toBe(503);
    expect(response.headers.get("location")).toBeNull();
    expect(response.headers.get("set-cookie")).toBeNull();
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(await response.text()).toContain("Account check unavailable");
  } finally {
    vi.useRealTimers();
  }
});
