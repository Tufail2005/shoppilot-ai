import { expect, test } from "@playwright/test";
import { signIn, type TestUser } from "./support";

const fixture = process.env.E2E_PHASE13_ROLLBACK ? JSON.parse(process.env.E2E_PHASE13_ROLLBACK) as {
  customer: TestUser; admin: TestUser; owned: string; escalation: string;
} : null;
const handoffAvailable = process.env.E2E_ROLLBACK_PHASE === "reactivation" || process.env.E2E_PHASE14_ROLLBACK === "1";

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
      await expect(operator.getByText("Approved · Terminal")).toBeVisible();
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
