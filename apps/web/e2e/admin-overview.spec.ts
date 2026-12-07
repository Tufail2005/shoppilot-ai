import { expect, test } from "@playwright/test";
import { unlink, writeFile } from "node:fs/promises";
import {
  AUTH_COOKIE_NAME,
  createTestUser,
  deleteTestUser,
  disposableCommerceStack,
  expiredSessionCookie,
  PUBLIC_SUPABASE_URL,
  signIn,
} from "./support";

const fixture = JSON.parse(process.env.E2E_OVERVIEW_FIXTURE ?? "null") as {
  ticket: string;
  escalation: string;
  open: number;
  subject: string;
} | null;

test.skip(!fixture || !disposableCommerceStack(), "Requires the disposable overview browser fixture");
test.use({ launchOptions: { ignoreDefaultArgs: ["--disable-back-forward-cache"] } });

test("renders persisted counts and integrates existing workspaces at narrow widths", async ({ page }) => {
  const admin = await createTestUser("admin");
  try {
    await page.setViewportSize({ width: 360, height: 780 });
    await page.goto("/dashboard");
    await signIn(page, admin);
    await expect(page.getByRole("heading", { name: "Operational overview" })).toBeVisible();
    const summary = page.getByLabel("Operational summary");
    await expect(summary.locator("dd")).toHaveText([`${fixture!.open}`, "1", "0", "0"]);
    await expect(page.getByText("No documents.", { exact: true })).toBeVisible();
    await expect(page.getByText(/Database snapshot:/)).toBeVisible();
    const openNav = page.getByRole("button", { name: "Open navigation" });
    await openNav.click();
    const nav = page.getByRole("navigation", { name: "Administrator workspace" });
    await expect(nav.getByRole("link", { name: "Overview" })).toHaveAttribute("aria-current", "page");
    const tickets = nav.getByRole("link", { name: "Tickets" });
    await tickets.focus();
    await expect(tickets).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("heading", { name: "Administrator tickets" })).toBeVisible();
    await expect(openNav).toBeFocused();
    await page.getByRole("link", { name: fixture!.subject, exact: true }).click();
    await openNav.click();
    await expect(tickets).toHaveAttribute("aria-current", "location");
    await page.keyboard.press("Escape");
    await expect(page.getByRole("heading", { name: fixture!.subject })).toBeVisible();
    await expect(page.getByText(/Customer details M+/)).toBeVisible();
    await openNav.click();
    await nav.getByRole("link", { name: "Escalations" }).click();
    await expect(page.getByRole("heading", { name: "Escalations", exact: true })).toBeVisible();
    await page.getByRole("link", { name: `View escalation ${fixture!.escalation}` }).click();
    await openNav.click();
    await expect(nav.getByRole("link", { name: "Escalations" })).toHaveAttribute("aria-current", "location");
    await nav.getByRole("link", { name: "Overview" }).click();
    await expect(summary).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
    const routes = [
      ["/dashboard", "Operational overview"],
      ["/dashboard/tickets", "Administrator tickets"],
      [`/dashboard/tickets/${fixture!.ticket}`, fixture!.subject],
      ["/dashboard/escalations", "Escalations"],
      [`/dashboard/escalations/${fixture!.escalation}`, "Verify facts"],
      ["/dashboard/knowledge-base", "Knowledge base"],
      ["/dashboard/ai-operations", "AI operations"],
    ];
    for (const width of [360, 768, 1280]) {
      await page.setViewportSize({ width, height: 780 });
      for (const [route, heading] of routes) {
        const response = await page.goto(route);
        expect(response?.headers()["cache-control"]).toContain("no-store");
        await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
        expect(await page.evaluate(() => document.documentElement.scrollWidth), `${route} at ${width}px`).toBeLessThanOrEqual(width);
      }
    }
  } finally {
    await deleteTestUser(admin);
  }
});

test("refreshes once and clears the snapshot on demotion, sign-out and account switch", async ({ page }) => {
  const admin = await createTestUser("admin");
  const secondAdmin = await createTestUser("admin");
  const customer = await createTestUser("customer");
  let nativeRestorations = 0;
  page.on("console", (message) => {
    if (message.text() === "phase16-native-pageshow") nativeRestorations++;
  });
  await page.addInitScript(() => {
    window.addEventListener("pageshow", (event) => {
      if (event.isTrusted && event.persisted) console.info("phase16-native-pageshow");
    });
  });
  try {
    await page.goto("/login?redirectTo=/dashboard");
    await signIn(page, admin);
    const summary = page.getByLabel("Operational summary");
    await expect(summary).toBeVisible();
    let requests = 0;
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    const overview = /\/dashboard(?:\?|$)/;
    await page.route(overview, async (route) => {
      requests++;
      await held;
      await route.continue();
    });
    const refresh = page.getByRole("button", { name: "Refresh", exact: true });
    const timestamp = page.locator("time").first();
    const first = await timestamp.getAttribute("datetime");
    try {
      await refresh.click();
      await expect(refresh).toBeDisabled();
      await expect(page.getByRole("status")).toContainText("previous snapshot");
      await refresh.dispatchEvent("click");
    } finally {
      release();
    }
    await expect(refresh).toBeEnabled();
    await expect(timestamp).not.toHaveAttribute("datetime", first!);
    expect(requests).toBe(1);
    await page.unroute(overview);
    const beforeSwitch = await timestamp.getAttribute("datetime");

    await page.evaluate(() => {
      window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }));
      window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
    });
    await expect(timestamp).not.toHaveAttribute("datetime", beforeSwitch!);
    const afterRestore = await timestamp.getAttribute("datetime");

    const otherTab = await page.context().newPage();
    await otherTab.goto("/login?redirectTo=/dashboard");
    await signIn(otherTab, secondAdmin);
    await expect(otherTab.getByLabel("Operational summary")).toBeVisible();
    await expect(timestamp).not.toHaveAttribute("datetime", afterRestore!);
    await expect(summary).toBeVisible();
    await otherTab.goto("/login?redirectTo=/dashboard");
    await signIn(otherTab, customer);
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    await expect(summary).toHaveCount(0);
    await otherTab.close();

    await page.goto("/login?redirectTo=/dashboard");
    await signIn(page, admin);
    await expect(summary).toBeVisible();
    const serviceKey = process.env.E2E_SERVICE_ROLE_KEY!;
    const result = await page.request.patch(`${PUBLIC_SUPABASE_URL}/rest/v1/profiles?id=eq.${admin.id}`, {
      data: { role: "customer" },
      headers: { apikey: serviceKey, Authorization: `Bearer ${serviceKey}` },
    });
    expect(result.ok()).toBeTruthy();
    await refresh.click();
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    await expect(summary).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    await expect(summary).toHaveCount(0);

    await page.goto("/login?redirectTo=/dashboard");
    await signIn(page, secondAdmin);
    await expect(summary).toBeVisible();
    // Keep a previously authorized document in history when sign-out replaces
    // the current entry. A soft navigation can reuse an earlier denied entry.
    await page.goto("/dashboard/tickets");
    await expect(page.getByRole("heading", { name: "Administrator tickets" })).toBeVisible();
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(page).toHaveURL(/\/login/);
    await page.goBack();
    await expect(page).toHaveURL(/\/login/);
    await expect(summary).toHaveCount(0);
    console.info(`Native persisted page restorations: ${nativeRestorations}; simulated handler checked separately.`);
    await page.context().addCookies([{
      name: AUTH_COOKIE_NAME, value: expiredSessionCookie(secondAdmin.id),
      url: new URL(page.url()).origin,
    }]);
    await page.goto("/dashboard");
    await expect(page).toHaveURL(/\/login/);
    await expect(summary).toHaveCount(0);
  } finally {
    for (const user of [customer, secondAdmin, admin]) await deleteTestUser(user);
  }
});

test("switches the account across all five workspaces and closes a top-layer modal", async ({ page }) => {
  const admin = await createTestUser("admin");
  const replacement = await createTestUser("admin");
  const customer = await createTestUser("customer");
  try {
    await page.goto("/login?redirectTo=/dashboard");
    await signIn(page, admin);
    await expect(page.getByLabel("Operational summary")).toBeVisible();
    const routes = ["/dashboard/tickets", "/dashboard/escalations", "/dashboard/knowledge-base", "/dashboard/ai-operations"];
    const tabs = [page];
    for (const route of routes) {
      const tab = await page.context().newPage();
      await tab.goto(route);
      tabs.push(tab);
    }
    const detail = await page.context().newPage();
    await detail.goto(`/dashboard/tickets/${fixture!.ticket}`);
    const takeover = detail.getByRole("button", { name: "Take over", exact: true });
    await takeover.click();
    await expect(detail.getByRole("dialog")).toBeVisible();
    const switcher = await page.context().newPage();
    await switcher.goto("/login?redirectTo=/dashboard");
    const replacementNavigation = detail.waitForEvent("framenavigated", (frame) => frame === detail.mainFrame());
    await signIn(switcher, replacement);
    await expect(switcher.getByLabel("Operational summary")).toBeVisible();
    await replacementNavigation;
    await detail.waitForLoadState("networkidle");
    await expect(detail.getByRole("dialog")).toHaveCount(0);
    await expect(takeover).toBeVisible();
    for (const tab of tabs) await expect(tab.getByRole("navigation", { name: "Administrator workspace" })).toBeVisible();

    await takeover.click();
    await expect(detail.getByRole("dialog")).toBeVisible();
    await switcher.goto("/login?redirectTo=/dashboard");
    await signIn(switcher, customer);
    for (const tab of [...tabs, detail]) {
      await expect(tab.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
      await expect(tab.getByRole("dialog")).toHaveCount(0);
    }

    await switcher.goto("/login?redirectTo=/dashboard");
    await signIn(switcher, replacement);
    await expect(switcher.getByLabel("Operational summary")).toBeVisible();
    await detail.goto(`/dashboard/tickets/${fixture!.ticket}`);
    await takeover.click();
    await expect(detail.getByRole("dialog")).toBeVisible();
    await switcher.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(detail).toHaveURL(/\/login/);
    await expect(detail.getByRole("dialog")).toHaveCount(0);
  } finally {
    for (const user of [customer, replacement, admin]) await deleteTestUser(user);
  }
});

test("replaces the snapshot on a database timeout and retries successfully", async ({ page }) => {
  const admin = await createTestUser("admin");
  const flag = process.env.E2E_OVERVIEW_FAILURE_FLAG!;
  try {
    await page.goto("/login?redirectTo=/dashboard");
    await signIn(page, admin);
    const summary = page.getByLabel("Operational summary");
    await expect(summary).toBeVisible();
    await writeFile(flag, "");
    try {
      await page.getByRole("button", { name: "Refresh", exact: true }).click();
      await expect(page.getByRole("main").getByRole("alert"))
        .toHaveText("Could not load the operational overview.");
      await expect(summary).toHaveCount(0);
    } finally {
      await unlink(flag);
    }
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(summary).toBeVisible();
  } finally {
    await deleteTestUser(admin);
  }
});
