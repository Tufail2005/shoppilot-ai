import { AuthApiError, AuthRetryableFetchError, AuthSessionMissingError } from "@supabase/supabase-js";
import { NextRequest } from "next/server";
import { afterEach, expect, it, vi } from "vitest";

import { proxy } from "../../proxy";

const { getUser } = vi.hoisted(() => ({ getUser: vi.fn() }));
vi.mock("@supabase/ssr", () => ({
  createServerClient: () => ({ auth: { getUser } }),
}));
vi.mock("./env", () => ({
  getSupabaseServerConfig: () => ({}),
}));

afterEach(() => getUser.mockReset());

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
