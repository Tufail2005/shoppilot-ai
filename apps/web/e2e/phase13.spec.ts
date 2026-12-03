import { expect, test, type Page } from "@playwright/test";
import { disposableCommerceStack, signIn, type TestUser } from "./support";

const fixture = process.env.E2E_PHASE13_FIXTURE ? JSON.parse(process.env.E2E_PHASE13_FIXTURE) as {
  admin: TestUser; reviewer: TestUser; customer: TestUser; ticket: string; escalation: string;
  reviewTicket: string; pending: string; invalid: string; stale: string; legacy: string;
} : null;

async function visitAs(page: Page, path: string, user: TestUser) {
  await page.goto(path);
  expect(new URL(page.url()).searchParams.get("redirectTo")).toBe(path);
  await signIn(page, user);
  await expect(page).toHaveURL(new URL(path, page.url()).href);
}

async function dropCommittedResponse(page: Page, path: string, status: number) {
  const attempts: (string | null)[] = [];
  await page.route(`**${path}`, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    attempts.push(route.request().postData());
    const response = await route.fetch({ maxRetries: 0 });
    expect(response.status()).toBe(status);
    if (attempts.length === 1) return route.abort("connectionreset");
    expect((await response.json()).replayed).toBe(true);
    return route.fulfill({ response });
  });
  return async () => {
    await page.getByRole("button", { name: "Retry same request" }).click();
    await expect(page.getByRole("button", { name: "Retry same request" })).toHaveCount(0);
    expect(attempts).toHaveLength(2);
    expect(attempts[1]).toBe(attempts[0]);
    await page.unroute(`**${path}`);
  };
}

test.describe("Phase 13 administrator workflows", () => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");

  test("acknowledges a fulfillment review without implying money moved", async ({ page }) => {
    test.skip(!process.env.E2E_PHASE13_ACK, "Run with the disposable acknowledgement fixture.");
    const { admin, escalation } = JSON.parse(process.env.E2E_PHASE13_ACK!) as { admin: TestUser; escalation: string };
    await visitAs(page, `/dashboard/escalations/${escalation}`, admin);
    await page.getByRole("button", { name: "Acknowledge", exact: true }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("does not approve a new refund");
    await expect(dialog).toContainText("create another reservation, settle payment, or complete fulfillment");
    await dialog.getByRole("button", { name: "Confirm acknowledgement" }).click();
    await expect(page.getByText("Escalation status: Acknowledged", { exact: true })).toBeVisible();
    await expect(page.getByText("Review state: Terminal", { exact: true })).toBeVisible();
  });

  test("uses real decision and handoff receipts after response loss", async ({ browser, page }) => {
    test.skip(!fixture, "Run with the disposable handoff fixtures.");
    const { admin, reviewer, customer, ticket, escalation, pending, reviewTicket, invalid, stale, legacy } = fixture!;
    const unhydrated = await browser.newPage({ baseURL: process.env.E2E_BASE_URL, javaScriptEnabled: false });
    try {
      await unhydrated.goto("/login");
      await expect(unhydrated.locator("form")).toHaveAttribute("method", "post");
      await expect(unhydrated.getByRole("button", { name: "Sign in" })).toBeDisabled();
    } finally {
      await unhydrated.close();
    }
    const detail = `/dashboard/escalations/${escalation}`;
    await page.setViewportSize({ width: 380, height: 820 });
    await visitAs(page, detail, admin);
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    const decision = page.getByRole("dialog");
    await expect(decision).toContainText("USD 50.01");
    await expect(decision).toContainText("synthetic internal reservation");
    await expect(decision).toContainText("No payment will be sent or settled.");
    const replayApproval = await dropCommittedResponse(page, `/admin/escalations/${escalation}/approve`, 200);
    await decision.getByRole("button", { name: "Confirm approval" }).click();
    await expect(page.getByText("Escalation status: Approved", { exact: true })).toBeVisible();
    await expect(page.getByText("Review state: Terminal", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
    await replayApproval();

    await page.goto("/dashboard/escalations");
    await page.getByRole("link", { name: "Next" }).click();
    await expect(page).toHaveURL(/offset=20/);
    await page.getByLabel("Status").selectOption("approved");
    await page.getByLabel("Escalation type").selectOption("refund_decision");
    await page.getByRole("button", { name: "Apply filters" }).click();
    await expect(page.getByText("1 matching escalation", { exact: true })).toBeVisible();
    await page.goto(`/dashboard/escalations/${invalid}`);
    await expect(page.getByText("Escalation status: Pending", { exact: true })).toBeVisible();
    await expect(page.getByText("Review state: Invalid", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Reject" })).toHaveCount(0);
    for (const [id, lifecycle, state] of [[stale, "Pending", "Stale"], [legacy, "Legacy resolved", "Legacy"]]) {
      await page.goto(`/dashboard/escalations/${id}`);
      await expect(page.getByText(`Escalation status: ${lifecycle}`, { exact: true })).toBeVisible();
      await expect(page.getByText(`Review state: ${state}`, { exact: true })).toBeVisible();
      await expect(page.getByRole("button", { name: "Reject" })).toHaveCount(0);
    }
    await page.goto(`/dashboard/escalations/${pending}`);
    await page.getByRole("button", { name: "Reject", exact: true }).click();
    await page.getByLabel(/Private rejection reason/).fill("  x  ");
    await expect(page.getByRole("button", { name: "Confirm rejection" })).toBeDisabled();
    await page.getByRole("button", { name: "Cancel" }).click();
    const stalePath = `**/admin/escalations/${pending}/reject`;
    let staleAttempts = 0;
    await page.route(stalePath, async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      staleAttempts++;
      const response = await route.fetch({ postData: { ...route.request().postDataJSON(), expected_fingerprint: "0".repeat(64) } });
      expect(response.status()).toBe(409);
      return route.fulfill({ response });
    });
    await page.getByRole("button", { name: "Reject", exact: true }).click();
    await page.getByLabel(/Private rejection reason/).fill("Reviewed evidence is incomplete.");
    await page.getByRole("button", { name: "Confirm rejection" }).click();
    await expect(page.getByText("This escalation changed since it was reviewed. Reload it.")).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Retry same request" })).toHaveCount(0);
    expect(staleAttempts).toBe(1);
    await page.unroute(stalePath);
    await page.goto(`/dashboard/tickets/${reviewTicket}`);
    await expect(page.getByRole("link", { name: "Open pending reviews" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Take over" })).toHaveCount(0);

    await page.goto(`/dashboard/tickets/${ticket}`);
    await expect(page.getByText("AI processing observation: Queued")).toBeVisible();
    await page.getByRole("button", { name: "Take over" }).click();
    await expect(page.getByRole("dialog")).toContainText("invalidates existing AI work");
    await expect(page.getByRole("dialog")).toContainText("An already dispatched provider call may continue");
    const replayTakeover = await dropCommittedResponse(page, `/admin/tickets/${ticket}/takeover`, 200);
    await page.getByRole("button", { name: "Confirm takeover" }).click();
    await expect(page.getByText("Assigned to you", { exact: true })).toBeVisible();
    await replayTakeover();
    await expect(page.getByRole("button", { name: "Return to AI", exact: true })).toHaveCount(0);

    const reviewerPage = await browser.newPage({ baseURL: new URL(page.url()).origin });
    try {
      await visitAs(reviewerPage, `/dashboard/tickets/${ticket}`, reviewer);
      await expect(reviewerPage.getByText("Assigned to another administrator", { exact: true })).toBeVisible();
      await expect(reviewerPage.getByRole("button", { name: "Reply to customer" })).toHaveCount(0);
      await expect(reviewerPage.getByRole("button", { name: "Resolve ticket" })).toHaveCount(0);
    } finally {
      await reviewerPage.close();
    }

    await page.getByRole("button", { name: "Reply to customer", exact: true }).click();
    await page.getByLabel("Customer-visible reply").fill("A replacement package is on the way.");
    await page.getByRole("button", { name: "Send customer reply" }).click();
    await expect(page.getByText("A replacement package is on the way.", { exact: true })).toBeVisible();

    await page.getByRole("button", { name: "Request customer clarification" }).click();
    await page.getByLabel("Customer-visible clarification").fill("What color was the package?");
    const replayMessage = await dropCommittedResponse(page, `/admin/tickets/${ticket}/messages`, 201);
    await page.getByRole("button", { name: "Send clarification request" }).click();
    await expect(page.getByText("What color was the package?", { exact: true })).toHaveCount(1);
    await expect(page.getByRole("button", { name: "Request customer clarification" })).toHaveCount(0);
    await replayMessage();
    await page.getByRole("button", { name: "Add internal note" }).click();
    await page.getByLabel("Internal note (administrators only)").fill("<b>Internal note only</b>");
    await page.getByRole("button", { name: "Save internal note" }).click();
    await expect(page.getByText("<b>Internal note only</b>", { exact: true })).toBeVisible();

    const customerPage = await browser.newPage({ baseURL: new URL(page.url()).origin });
    try {
      await visitAs(customerPage, `/dashboard/tickets/${ticket}`, customer);
      await expect(customerPage.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
      await expect(customerPage.getByText("Browser handoff")).toHaveCount(0);
      await customerPage.goto(`/tickets/${ticket}`);
      await expect(customerPage.getByText("A replacement package is on the way.", { exact: true })).toBeVisible();
      await customerPage.goto(`/tickets/${ticket}?messages=20`);
      await expect(customerPage.getByText("An administrator requested a reply")).toBeVisible();
      await expect(customerPage.getByText("What color was the package?", { exact: true })).toHaveCount(1);
      await expect(customerPage.getByText("Internal note only", { exact: false })).toHaveCount(0);
      await expect(customerPage.getByLabel("Related order")).toHaveCount(0);
      await expect(customerPage.getByLabel(/Confirm a full refund/)).toHaveCount(0);
      await customerPage.getByLabel("Your reply").fill("The package was blue.");
      await customerPage.getByRole("button", { name: "Send reply" }).click();
      await expect(customerPage.getByText("An administrator requested a reply")).toHaveCount(0);
      await expect(customerPage.getByText("Queued for AI processing")).toHaveCount(0);
    } finally {
      await customerPage.close();
    }

    await page.getByRole("button", { name: "Refresh ticket" }).click();
    await page.getByRole("button", { name: "Return to AI", exact: true }).click();
    await expect(page.getByRole("dialog")).toContainText("new generation for approved nonfinancial investigation");
    const replayReturn = await dropCommittedResponse(page, `/admin/tickets/${ticket}/return-to-ai`, 200);
    await page.getByRole("button", { name: "Confirm return to AI" }).click();
    await expect(page.getByText(/Generation 2 · Queued/)).toBeVisible();
    await replayReturn();
    await expect(page.getByText("AI assigned")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(380);

    await page.goto(`/dashboard/escalations/${pending}`);
    await page.route(stalePath, (route) => route.request().method() === "POST" ? route.abort() : route.continue());
    await page.getByRole("button", { name: "Reject", exact: true }).click();
    await page.getByLabel(/Private rejection reason/).fill("Private attempt of the previous account.");
    await page.getByRole("button", { name: "Confirm rejection" }).click();
    await expect(page.getByRole("button", { name: "Retry same request" })).toBeVisible();
    const switched = await page.context().newPage();
    try {
      await switched.goto(`/login?redirectTo=/dashboard/escalations/${pending}`);
      await signIn(switched, customer);
      await expect(switched.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Retry same request" })).toHaveCount(0);
      await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    } finally {
      await switched.close();
    }
  });
});
