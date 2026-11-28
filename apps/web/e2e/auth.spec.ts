import { expect, test } from "@playwright/test";

import {
  AUTH_COOKIE_NAME,
  authCookieNames,
  createTestUser,
  deleteTestUser,
  expiredSessionCookie,
  signIn,
  type TestUser,
} from "./support";

const BASE_URL = process.env.E2E_BASE_URL ?? "http://localhost:3000";
const ORIGIN = new URL(BASE_URL).origin;

function pathname(url: string): string {
  return new URL(url).pathname;
}

test.describe("Phase 7 authentication acceptance", () => {
  const created: TestUser[] = [];

  async function newUser(role: "customer" | "admin"): Promise<TestUser> {
    const user = await createTestUser(role);
    created.push(user);
    return user;
  }

  test.afterEach(async () => {
    // Deleting the auth user cascades to the profile and any chat data.
    for (const user of created.splice(0)) {
      await deleteTestUser(user);
    }
  });

  test("signed-out /chat redirects to login", async ({ page }) => {
    await page.goto("/chat");

    await expect(page).toHaveURL(/\/login\?redirectTo=%2Fchat$/);
    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
  });

  test("customer login lands on /chat and survives reload", async ({
    page,
  }) => {
    const user = await newUser("customer");

    await page.goto("/chat");
    await signIn(page, user);

    await expect(page).toHaveURL(/\/chat$/);
    await expect(
      page.getByRole("heading", { name: "Support chat" }),
    ).toBeVisible();

    await page.reload();

    await expect(page).toHaveURL(/\/chat$/);
    await expect(
      page.getByRole("heading", { name: "Support chat" }),
    ).toBeVisible();
  });

  test("customer message persists across a reload", async ({ page }) => {
    const user = await newUser("customer");
    const text = `E2E persistence check ${Date.now()}`;

    await page.goto("/chat");
    await signIn(page, user);
    await expect(page).toHaveURL(/\/chat$/);

    await page.locator("#chat-message").fill(text);

    const posted = page.waitForResponse(
      (response) =>
        response.url().includes("/messages") &&
        response.request().method() === "POST",
    );

    await page.getByRole("button", { name: "Send" }).click();

    // The API persists the user message before the stream starts.
    expect((await posted).status()).toBe(200);

    await page.reload();
    await expect(
      page.locator("article").filter({ hasText: text }).first(),
    ).toBeVisible();
  });

  test("admin login lands on the public home page", async ({ page }) => {
    const admin = await newUser("admin");

    await page.goto("/login?redirectTo=/chat");
    await signIn(page, admin);

    await expect.poll(() => pathname(page.url())).toBe("/");
  });

  test("admin direct /chat is denied without a redirect loop", async ({
    page,
  }) => {
    const admin = await newUser("admin");

    await page.goto("/login?redirectTo=/chat");
    await signIn(page, admin);
    await expect.poll(() => pathname(page.url())).toBe("/");

    await page.goto("/chat");

    await expect(
      page.getByRole("heading", { name: "Customer accounts only" }),
    ).toBeVisible();
    await expect(page).toHaveURL(/\/chat$/);
    await expect(page.locator("#chat-message")).toHaveCount(0);
    await expect(
      page.getByRole("link", { name: "Back to home" }),
    ).toBeVisible();
  });

  test("logout clears the session and /chat stays protected", async ({
    page,
  }) => {
    const user = await newUser("customer");

    await page.goto("/chat");
    await signIn(page, user);
    await expect(page).toHaveURL(/\/chat$/);

    await page.getByRole("button", { name: "Sign out" }).click();

    await expect(page).toHaveURL(/\/login$/);
    await expect.poll(async () => authCookieNames(page.context())).toEqual([]);

    await page.goto("/chat");
    await expect(page).toHaveURL(/\/login\?redirectTo=%2Fchat$/);

    // Back navigation must not restore a usable chat session.
    await page.goBack().catch(() => undefined);
    await page.waitForLoadState("domcontentloaded");

    if (pathname(page.url()) === "/chat") {
      await page.reload();
    }

    expect(pathname(page.url())).not.toBe("/chat");
    await expect(page.locator("#chat-message")).toHaveCount(0);
  });

  test("invalid and expired session cookies are treated as signed out", async ({
    page,
    context,
  }) => {
    const user = await newUser("customer");

    await context.addCookies([
      { name: AUTH_COOKIE_NAME, value: "not-a-session", url: ORIGIN },
    ]);
    await page.goto("/chat");
    await expect(page).toHaveURL(/\/login\?redirectTo=%2Fchat$/);

    await context.addCookies([
      {
        name: AUTH_COOKIE_NAME,
        value: expiredSessionCookie(user.id),
        url: ORIGIN,
      },
    ]);
    await page.goto("/chat");
    await expect(page).toHaveURL(/\/login\?redirectTo=%2Fchat$/);
  });

  test("a temporary /me failure keeps the session and can be retried", async ({
    page,
  }) => {
    const user = await newUser("customer");

    await page.route("**/me", (route) =>
      route.fulfill({
        status: 503,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": "*" },
        body: JSON.stringify({ detail: "Authentication service unavailable" }),
      }),
    );

    await page.goto("/login?redirectTo=/chat");
    await signIn(page, user);

    await expect(
      page.getByRole("alert").filter({ hasText: "We could not verify" }),
    ).toBeVisible();
    expect(pathname(page.url())).toBe("/login");
    // The Supabase session must survive the verification failure.
    expect(await authCookieNames(page.context())).toEqual([AUTH_COOKIE_NAME]);

    await page.unroute("**/me");
    await page.getByRole("button", { name: "Try again" }).click();

    await expect(page).toHaveURL(/\/chat$/);
  });

  test("unsafe redirectTo values stay on the same origin", async ({
    browser,
  }) => {
    for (const target of ["https://example.com", "//example.com"]) {
      const context = await browser.newContext({ baseURL: BASE_URL });
      const page = await context.newPage();
      const user = await newUser("customer");

      await page.goto(`/login?redirectTo=${encodeURIComponent(target)}`);
      await signIn(page, user);

      await expect.poll(() => pathname(page.url())).toBe("/");
      expect(new URL(page.url()).origin).toBe(ORIGIN);

      await context.close();
    }
  });

  test("browser and server share one auth cookie", async ({ page }) => {
    const user = await newUser("customer");

    await page.goto("/chat");
    await signIn(page, user);
    await expect(page).toHaveURL(/\/chat$/);

    expect(await authCookieNames(page.context())).toEqual([AUTH_COOKIE_NAME]);

    // A document request with the same cookie is not bounced to /login.
    const response = await page.request.get(`${BASE_URL}/chat`, {
      maxRedirects: 0,
    });

    expect(response.status()).toBe(200);
    expect(await response.text()).toContain("Support chat");
  });

  test("a signed-in user visiting /login is not redirected in a loop", async ({
    page,
  }) => {
    const user = await newUser("customer");

    await page.goto("/chat");
    await signIn(page, user);
    await expect(page).toHaveURL(/\/chat$/);

    await page.goto("/login");
    await page.waitForTimeout(500);

    expect(pathname(page.url())).toBe("/login");
    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
  });
});
