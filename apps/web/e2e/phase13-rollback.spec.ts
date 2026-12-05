import { expect, test } from "@playwright/test";
import { signIn, type TestUser } from "./support";

const fixture = process.env.E2E_PHASE13_ROLLBACK ? JSON.parse(process.env.E2E_PHASE13_ROLLBACK) as {
  customer: TestUser; admin: TestUser; owned: string; escalation: string;
} : null;
const handoffAvailable = process.env.E2E_ROLLBACK_PHASE === "reactivation" || process.env.E2E_PHASE14_ROLLBACK === "1";

test("Phase 17 adds Analytics only after reactivation", async ({ page }) => {
  const account = process.env.E2E_PHASE17_ROLLBACK;
  test.skip(!account, "Run through the disposable Phase 17 rollback runner.");
  await page.goto("/dashboard");
  await signIn(page, JSON.parse(account!) as TestUser);
  const nav = page.getByRole("navigation", { name: "Administrator workspace" });
  for (const name of ["Overview", "Tickets", "Escalations", "Knowledge base", "AI operations"]) {
    await expect(nav.getByRole("link", { name, exact: true })).toBeVisible();
  }
  const analytics = nav.getByRole("link", { name: "Analytics", exact: true });
  if (process.env.E2E_ROLLBACK_PHASE === "rollback") {
    await expect(analytics).toHaveCount(0);
    expect((await page.goto("/dashboard/analytics"))?.status()).toBe(404);
  } else {
    await analytics.click();
    await expect(page.getByRole("button", { name: "Generate report" })).toBeVisible();
    await page.getByRole("button", { name: "Generate report" }).click();
    await expect(page.getByRole("heading", { name: "Ticket activity", exact: true })).toBeVisible({ timeout: 20000 });
  }
});

test("Phase 13 rollback and reactivation keep the exact customer visibility boundary", async ({ browser, page }) => {
  test.skip(!fixture, "Run through the disposable Phase 13 rollback runner.");
  const { customer, admin, owned, escalation } = fixture!;
  await page.goto(`/tickets/${owned}`);
  if (!handoffAvailable) await page.waitForLoadState("networkidle");
  await signIn(page, customer);
  await expect(page.getByRole("heading", { name: "Rollback retained human ticket" })).toBeVisible();
  await expect(page.getByText("Rollback retained clarification", { exact: true })).toHaveCount(handoffAvailable ? 2 : 1);
  await expect(page.getByText("Rollback private note")).toHaveCount(0);
  if (handoffAvailable) {
    await expect(page.getByRole("button", { name: "Send reply" })).toBeVisible();
    const operator = await browser.newPage({ baseURL: new URL(page.url()).origin });
    try {
      await operator.goto(`/dashboard/escalations/${escalation}`);
      await signIn(operator, admin);
      if (process.env.E2E_ROLLBACK_PHASE === "reactivation") {
        await expect(operator.getByText("Escalation status: Approved")).toBeVisible();
        await expect(operator.getByText("Review state: Terminal")).toBeVisible();
      } else {
        await expect(operator.getByText("Approved · Terminal")).toBeVisible();
      }
      await operator.getByRole("link", { name: "Back to escalations" }).click();
      await expect(operator.getByRole("heading", { name: "Escalations" })).toBeVisible();
      await operator.goto(`/dashboard/tickets/${owned}`);
      await expect(operator.getByText("Rollback private note")).toBeVisible();
      await expect(operator.getByText("Assigned to you")).toBeVisible();
    } finally {
      await operator.close();
    }
  } else {
    await expect(page.getByRole("button", { name: "Send reply" })).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Escalations" })).toHaveCount(0);
  }
});

test("Phase 16 serves the exact Phase 15 dashboard before reactivation", async ({ page }) => {
  const account = process.env.E2E_PHASE16_ROLLBACK;
  test.skip(!account, "Run through the disposable Phase 16 rollback runner.");
  await page.goto("/dashboard");
  await signIn(page, JSON.parse(account!) as TestUser);
  if (process.env.E2E_ROLLBACK_PHASE === "rollback") {
    await expect(page).toHaveURL(/\/dashboard\/escalations/);
    await expect(page.getByRole("heading", { name: "Escalations" })).toBeVisible();
    return;
  }
  await expect(page.getByRole("heading", { name: "Operational overview" })).toBeVisible();
  const nav = page.getByRole("navigation", { name: "Administrator workspace" });
  for (const name of ["Knowledge base", "AI operations", "Tickets", "Escalations"]) {
    await nav.getByRole("link", { name, exact: true }).click();
    await expect(page.getByRole("heading", { name: name === "Tickets" ? "Administrator tickets" : name })).toBeVisible();
  }
});
