import { expect, test } from "@playwright/test";
import { createTestUser, deleteTestUser, disposableCommerceStack, signIn } from "./support";

const fixture: { date: string } | null = JSON.parse(process.env.E2E_ANALYTICS_FIXTURE ?? "null");
test.skip(!fixture || !disposableCommerceStack(), "Requires disposable historical analytics fixture");

const analytics = "**/api/admin/analytics*";

test("renders persisted analytics after an explicit request and enforces the server cooldown", async ({ page }) => {
  const admin = await createTestUser("admin");
  const customer = await createTestUser("customer");
  let requests = 0;
  page.on("request", (request) => { if (request.url().includes("/api/admin/analytics")) requests += 1; });
  try {
    await page.setViewportSize({ width: 360, height: 780 });
    // The protected redirect preserves the query; page entry itself must not
    // execute the aggregate.
    await page.goto("/dashboard/analytics?range=1d");
    await expect(page).toHaveURL(/\/login/);
    await signIn(page, admin);
    await expect(page.getByRole("navigation", { name: "Administrator workspace" }).getByRole("link", { name: "Analytics" }))
      .toHaveAttribute("aria-current", "page");
    await expect(page.getByRole("button", { name: "Last 1 day" })).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByRole("button", { name: "Last 90 days" })).toHaveCount(0);
    await expect(page.locator('input[type="date"]')).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Generate report" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toHaveCount(0);
    expect(requests).toBe(0);

    const generated = page.waitForResponse(/\/api\/admin\/analytics/);
    await page.getByRole("button", { name: "Generate report" }).click();
    expect((await generated).status()).toBe(200);
    await expect(page.getByRole("table", { name: "Daily ticket activity (UTC)" }).getByRole("row").last())
      .toContainText(`${fixture!.date}11100`);
    await expect(page.getByText(/Reporting timezone: UTC/)).toBeVisible();
    await expect(page.getByText(/Last successful refresh:/)).toBeVisible();
    await expect(page.getByText(/Next report available in \d+s/)).toBeVisible();
    await expect(page.getByRole("button", { name: "Refresh" })).toBeDisabled();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);

    // A reload loses the client countdown. The server remains authoritative and
    // rejects the second aggregate with a Retry-After.
    await page.reload();
    await expect(page.getByRole("button", { name: "Generate report" })).toBeEnabled();
    const denied = page.waitForResponse(/\/api\/admin\/analytics/);
    await page.getByRole("button", { name: "Generate report" }).click();
    const rejected = await denied;
    expect(rejected.status()).toBe(429);
    expect(Number(rejected.headers()["retry-after"])).toBeGreaterThanOrEqual(1);
    await expect(page.getByRole("alert").filter({ hasText: "refreshed recently" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Generate report" })).toBeDisabled();
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toHaveCount(0);

    await page.getByRole("button", { name: "Sign out", exact: false }).click();
    await expect(page).toHaveURL(/\/login/);
    await page.goto("/dashboard/analytics");
    await signIn(page, customer);
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toHaveCount(0);
    expect((await page.request.get("/api/admin/analytics")).status()).toBe(403);
  } finally {
    await deleteTestUser(customer);
    await deleteTestUser(admin);
  }
});

test("supersedes obsolete date requests without generating on selection", async ({ page }) => {
  const admin = await createTestUser("admin");
  const received = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  try {
    await page.goto("/dashboard/analytics");
    await signIn(page, admin);
    await expect(page.getByRole("button", { name: "Last 30 days" })).toHaveAttribute("aria-pressed", "true");
    let requests = 0;
    page.on("request", (request) => { if (request.url().includes("/api/admin/analytics")) requests += 1; });

    await page.route("**/api/admin/analytics?range=7d", async (route) => {
      received.resolve();
      await release.promise;
      await route.abort().catch(() => {});
    });
    await page.getByRole("button", { name: "Last 7 days" }).click();
    await expect(page).toHaveURL(/range=7d$/);
    await page.getByRole("button", { name: "Generate report" }).click();
    await received.promise;

    // Changing the range aborts the held request and clears its place in the UI.
    await page.getByRole("button", { name: "Last 1 day" }).click();
    await expect(page).toHaveURL(/range=1d$/);
    release.resolve();
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Generate report" })).toBeEnabled();
    expect(requests).toBe(1);
  } finally {
    await deleteTestUser(admin);
  }
});

test("does not disclose a delayed response after an account switch", async ({ page }) => {
  const admin = await createTestUser("admin");
  const customer = await createTestUser("customer");
  const received = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  const finished = Promise.withResolvers<void>();
  try {
    await page.goto("/dashboard/analytics");
    await signIn(page, admin);
    await expect(page.getByRole("button", { name: "Generate report" })).toBeVisible();
    await page.route(analytics, async (route) => {
      received.resolve();
      await release.promise;
      await route.abort().catch(() => {});
      finished.resolve();
    });
    await page.getByRole("button", { name: "Generate report" }).click();
    await received.promise;
    const other = await page.context().newPage();
    await other.goto("/login?redirectTo=/dashboard/analytics");
    await signIn(other, customer);
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    release.resolve();
    await finished.promise;
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toHaveCount(0);
    await other.close();
  } finally {
    release.resolve();
    await deleteTestUser(customer);
    await deleteTestUser(admin);
  }
});

test("shows a reduced-motion loading state that follows the real request", async ({ page }) => {
  const admin = await createTestUser("admin");
  const release = Promise.withResolvers<void>();
  try {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/dashboard/analytics");
    await signIn(page, admin);
    await page.clock.install();
    await page.route("**/api/admin/analytics?range=30d", async (route) => {
      await release.promise;
      await route.continue().catch(() => {});
    });
    await page.getByRole("button", { name: "Generate report" }).click();
    await expect(page.getByRole("status")).toContainText("Generating report");
    await expect(page.getByTestId("analytics-skeleton")).toBeVisible();
    await expect(page.getByRole("button", { name: /Generating report/ })).toBeDisabled();
    const animation = await page.getByTestId("analytics-skeleton").evaluate(
      (element) => getComputedStyle(element.firstElementChild as Element).animationName,
    );
    expect(animation).toBe("none");
    release.resolve();
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toBeVisible();
    await expect(page.getByTestId("analytics-skeleton")).toHaveCount(0);
    const refresh = page.getByRole("button", { name: "Refresh" });
    await expect(refresh).toBeDisabled();
    await page.unrouteAll();
    await page.clock.fastForward(31_000);
    await expect(refresh).toBeEnabled();
    const response = page.waitForResponse(/\/api\/admin\/analytics\?range=30d$/);
    await refresh.click();
    // Only the browser clock moved; the real refresh reaches server cooldown.
    expect((await response).status()).toBe(429);
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toBeVisible();
  } finally {
    release.resolve();
    await deleteTestUser(admin);
  }
});

test("reports cooldown and request failures without retrying automatically", async ({ page }) => {
  const admin = await createTestUser("admin");
  try {
    await page.goto("/dashboard/analytics");
    await signIn(page, admin);

    await page.route(analytics, (route) => route.fulfill({
      status: 429, headers: { "Retry-After": "5" }, json: {},
    }));
    await page.getByRole("button", { name: "Generate report" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "refreshed recently" })).toContainText("5s");
    await expect(page.getByRole("button", { name: "Generate report" })).toBeDisabled();
    await expect(page.getByText(/Next report available in \d+s/)).toBeVisible();

    const statuses: [number, string][] = [
      [503, "currently busy handling customer requests"],
      [504, "timed out"],
      [422, "Choose the last 1, 7, or 30 completed UTC days"],
    ];
    for (const [status, message] of statuses) {
      await page.unroute(analytics);
      await page.reload();
      await page.route(analytics, (route) => route.fulfill({ status, json: {} }));
      await page.getByRole("button", { name: "Generate report" }).click();
      await expect(page.getByRole("alert").filter({ hasText: message })).toBeVisible();
      await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toHaveCount(0);
    }
  } finally {
    await deleteTestUser(admin);
  }
});
