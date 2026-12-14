import { expect, test, type Page } from "@playwright/test";
import { commerceFixture, createTestUser, deleteCommerceUser, disposableCommerceStack, refreshDisposableSession, signIn, type TestUser } from "./support";

test.describe("Phase 8 customer commerce on the disposable stack", () => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");
  const users: TestUser[] = [];

  async function customer() {
    const user = await createTestUser("customer");
    users.push(user);
    return user;
  }

  async function order(user: TestUser, status = "delivered") {
    return commerceFixture<{ id: string }>("orders", "POST", {
      customer_id: user.id, status, total: "71.03",
    });
  }

  async function visit(page: Page, path: string, user: TestUser) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
    expect(new URL(page.url()).searchParams.get("redirectTo")).toBe(path);
    await signIn(page, user);
    await expect(page).toHaveURL(new URL(path, page.url()).href);
  }

  test.afterEach(async () => {
    for (const user of users.splice(0)) await deleteCommerceUser(user);
  });

  test("Phase 12 clarification retries a committed reply and resolves using the selected owned order", async ({ page }) => {
    test.skip(!process.env.E2E_TICKET_CUSTOMER, "Run with the disposable ticket worker.");
    const owner: TestUser = JSON.parse(process.env.E2E_TICKET_CUSTOMER!);
    const owned = await order(owner, "shipped");
    const foreign = await order(await customer());

    await visit(page, "/tickets/new", owner);
    await page.getByLabel("Subject").fill("What is the status of my order?");
    await page.getByRole("button", { name: "Create ticket", exact: true }).click();
    await expect(page.getByText("Please select the order you want me to check.")).toBeVisible();
    const picker = page.getByLabel("Related order");
    await expect(picker.locator(`option[value="${owned.id}"]`)).toHaveCount(1);
    await expect(picker.locator(`option[value="${foreign.id}"]`)).toHaveCount(0);
    await picker.selectOption(owned.id);
    await page.getByLabel("Your reply").fill("Please check this order.");

    const attempts: unknown[] = [];
    await page.route("**/tickets/*/messages", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      attempts.push(route.request().postDataJSON());
      if (attempts.length !== 1) return route.continue();
      const committed = await route.fetch({ maxRetries: 0 });
      expect(committed.status()).toBe(201);
      await route.abort("connectionreset");
    });
    await page.getByRole("button", { name: "Send reply" }).click();
    await page.getByRole("button", { name: "Retry reply" }).click();
    await expect(page.getByText("Your linked order status is: shipped.")).toHaveCount(1);
    expect(attempts).toHaveLength(2);
    expect(attempts[1]).toEqual(attempts[0]);
    await page.reload();
    await expect(page.getByText("Please check this order.", { exact: true })).toHaveCount(1);
    await expect(page.getByText("Your linked order status is: shipped.")).toHaveCount(1);
    await expect(page.getByText("Resolved", { exact: true })).toBeVisible();
  });

  test("chat keeps hostile text inert and retries temporary admission rejection with the same key", async ({ page }) => {
    await visit(page, "/chat", await customer());
    const attempts: unknown[] = [];
    await page.route("**/conversations/*/messages", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      attempts.push(route.request().postDataJSON());
      if (attempts.length > 1) return route.continue();
      return route.fulfill({
        status: 429,
        headers: { "Retry-After": "1", "Access-Control-Allow-Origin": new URL(page.url()).origin },
        json: { detail: "Too many requests. Try again shortly." },
      });
    });
    const hostile = '<img src=x onerror="window.__phase14Executed=true"><script>alert(1)</script> [click](javascript:alert(1)) \u202E [source 99]';
    await page.locator("#chat-message").fill(hostile);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText("Too many requests. Try again shortly.")).toBeVisible();
    await page.getByRole("button", { name: "Retry", exact: true }).click();
    const message = page.getByRole("article").filter({ hasText: hostile });
    await expect(message).toHaveCount(1);
    await expect(message.locator("img, script, a")).toHaveCount(0);
    expect(await page.evaluate(() => "__phase14Executed" in window)).toBe(false);
    expect(attempts).toHaveLength(2);
    expect(attempts[1]).toEqual(attempts[0]);
  });

  test("a follow-up uses committed conversation memory after reload", async ({ page }) => {
    const owner = await customer();
    const owned = await order(owner);
    const doc = await commerceFixture<{ id: string }>("documents", "POST", {
      title: "Synthetic return policy", storage_path: "phase9/browser.pdf",
      status: "ready", visibility: "public",
    });
    try {
      await commerceFixture("document_chunks", "POST", {
        document_id: doc.id, chunk_index: 0,
        content: "The return policy requires customers to request a return within 30 days.",
        embedding: `[1,${Array(767).fill(0).join(",")}]`,
      });
      await visit(page, "/chat", owner);
      const editor = page.locator("#chat-message");
      const send = page.getByRole("button", { name: "Send", exact: true });
      const initialAnswers = page.getByRole("article").filter({ hasText: "The return window is 30 days." });
      const followupAnswers = page.getByRole("article").filter({ hasText: /35 days/i }).filter({ hasText: /30-day/i });
      await editor.fill("What is the return policy?");
      await send.click();
      await expect(initialAnswers).toHaveCount(1);
      await expect(initialAnswers.first()).toContainText("[1]");
      await expect(page).toHaveURL(/\/chat\?c=[a-f0-9-]{36}$/);
      await page.reload();
      await expect(initialAnswers).toHaveCount(1);
      await editor.fill("What if it has been 35 days?");
      await send.click();
      await expect(followupAnswers).toHaveCount(1);
      await expect(followupAnswers.first()).toContainText(/outside|not eligible|no,/i);
      await expect(followupAnswers.first()).toContainText("[1]");
      await expect(followupAnswers.first()).not.toContainText(/your order|approved|submitted/i);
      await expect(initialAnswers).toHaveCount(1);
      await editor.fill("Show me my orders.");
      await send.click();
      await expect(page.getByRole("article").filter({
        hasText: "Here are your recent orders: 1. delivered order placed",
      }).filter({ hasText: "USD 71.03" })).toBeVisible();
      await expect(initialAnswers).toHaveCount(1);
      await expect(followupAnswers).toHaveCount(1);
      await page.reload();
      await editor.fill("Show me the first one.");
      await send.click();
      await expect(page.getByRole("article").filter({
        hasText: "currently delivered with a total of USD 71.03",
      })).toHaveCount(1);
      await page.getByRole("button", { name: "New conversation", exact: true }).click();
      await expect(initialAnswers).toHaveCount(0);
      await expect(followupAnswers).toHaveCount(0);
      await editor.fill("What if it has been 35 days?");
      await send.click();
      await expect(page.getByRole("article").filter({ hasText: "I don't have enough information." })).toBeVisible();
    } finally {
      await commerceFixture("documents", "DELETE", `id=eq.${doc.id}`);
    }
  });

  test("narrow order journey restores verified chat history and keeps a foreign order unavailable", async ({ page }) => {
    const owner = await customer();
    const other = await customer();
    const ownOrder = await order(owner);
    const cancelled = await order(owner, "cancelled");
    const foreign = await order(other);
    await commerceFixture("order_items", "POST", {
      order_id: ownOrder.id,
      product_id: "10000000-0000-0000-0000-000000000001",
      quantity: 2,
      price: "3.01",
    });
    await page.setViewportSize({ width: 390, height: 800 });
    await visit(page, "/orders", owner);
    await expect(page.getByRole("heading", { name: "My orders" })).toBeVisible();
    await expect(page.getByText(foreign.id)).toHaveCount(0);
    await page.getByRole("link", { name: `Order ${ownOrder.id}` }).click();
    await expect(page.getByText("Purchase price: USD 3.01", { exact: false })).toBeVisible();
    await expect(page.getByText("Line total: USD 6.02", { exact: false })).toBeVisible();
    await expect(page.getByText("Order total: USD 71.03")).toBeVisible();
    await expect(page.locator("ol time")).toHaveCount(0);
    await page.getByRole("link", { name: "Ask AI about this order" }).click();
    const card = page.getByRole("region", { name: "Selected order" });
    await expect(card).toContainText(ownOrder.id);
    await expect(card).toContainText("Actions that change your orders require confirmation.");
    await expect(card).toContainText("Real-time shipment tracking is not available.");
    // MA-07: Shift+Enter inserts a newline without submitting; Enter submits.
    await page.locator("#chat-message").fill("Line 1");
    await page.locator("#chat-message").press("Shift+Enter");
    await page.locator("#chat-message").type("Line 2");
    await expect(page.locator("#chat-message")).toHaveValue("Line 1\nLine 2");
    await page.locator("#chat-message").fill("What is the return policy?");
    await page.locator("#chat-message").press("Enter");
    await expect(page.getByText("Answer complete.")).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`order=${ownOrder.id}&c=[a-f0-9-]{36}$`));
    const restoredUrl = page.url();
    const helpful = page.getByRole("button", { name: "Helpful answer", exact: true });
    await helpful.click();
    await expect(helpful).toHaveAttribute("aria-pressed", "true");
    await page.reload();
    await expect(page.getByRole("article").filter({ hasText: "What is the return policy?" })).toBeVisible();
    await expect(helpful).toHaveAttribute("aria-pressed", "true");
    await expect(card).toContainText(ownOrder.id);
    await page.getByRole("button", { name: "Clear order" }).click();
    await expect(card).toHaveCount(0);
    expect(new URL(page.url()).searchParams.has("order")).toBe(false);
    await page.goto(`/chat?order=${foreign.id}&c=${new URL(restoredUrl).searchParams.get("c")}`);
    await expect(page.getByText("That order is unavailable.")).toBeVisible();
    await expect(card).toHaveCount(0);
    await expect(page.getByRole("article").filter({ hasText: "What is the return policy?" })).toBeVisible();
    await page.goto("/chat?order=not-a-uuid");
    await expect(page.getByText("Invalid order selection.")).toBeVisible();
    await page.goto(`/orders/${cancelled.id}`);
    await expect(page.getByText("This order has no recorded items.")).toBeVisible();
    await expect(page.getByRole("heading", { name: "Order progress" })).toHaveCount(0);
    await page.goto(`/orders/${foreign.id}`);
    await expect(page.getByRole("heading", { name: "Order details" })).toHaveCount(0);
    await expect(page.getByText("This page could not be found.")).toBeVisible();
  });

  test("confirms a linked ticket after a lost response, then creates a general ticket", async ({ page }) => {
    const owner = await customer();
    const ownOrder = await order(owner);
    await visit(page, `/tickets/new?order=${ownOrder.id}`, owner);
    await expect(page.getByText(`Order ${ownOrder.id}`, { exact: false })).toBeVisible();
    await page.getByLabel("Subject").fill("no");
    const submit = page.getByRole("button", { name: "Create ticket", exact: true });
    await submit.click();
    await expect(page.getByRole("alert").filter({ hasText: "3 to 200" })).toBeVisible();
    await page.getByLabel("Subject").fill("A linked ticket");
    await page.getByLabel("Description (optional)").fill("<b>Keep as plain text</b>");
    const attempts: unknown[] = [];
    await page.route("**/tickets", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      attempts.push(route.request().postDataJSON());
      if (attempts.length === 1) {
        const committed = await route.fetch({ maxRetries: 0 });
        expect(committed.status()).toBe(201);
        await route.abort("connectionreset");
      } else {
        await route.continue();
      }
    });
    await submit.click();
    await expect(page.getByRole("alert").filter({ hasText: "could not confirm" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Abandon this attempt" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Ticket created" })).toHaveCount(0);
    await page.getByRole("button", { name: "Retry same request" }).click();
    await expect(page.getByRole("heading", { name: "A linked ticket" })).toBeVisible();
    expect(attempts).toHaveLength(2);
    expect(attempts[1]).toEqual(attempts[0]);
    await expect(page.getByText("<b>Keep as plain text</b>")).toBeVisible();
    await expect(page.getByText("Assigned to AI", { exact: true })).toBeVisible();
    await expect(page.getByText("No messages yet.")).toBeVisible();
    await page.getByRole("link", { name: "Back to tickets" }).click();
    await expect(page.getByRole("link", { name: "A linked ticket", exact: true })).toHaveCount(1);
    await page.getByRole("link", { name: "Create ticket" }).click();
    await page.getByLabel("Subject").fill("General question");
    await page.getByRole("button", { name: "Create ticket", exact: true }).click();
    await expect(page.getByRole("heading", { name: "General question" })).toBeVisible();
    await expect(page.getByText("Related order", { exact: true })).toHaveCount(0);
  });

  test("chat drafts require confirmation, can be cancelled, and return the real ticket link", async ({ page }) => {
    const owner = await customer();
    const ownOrder = await order(owner);
    await visit(page, `/chat?order=${ownOrder.id}`, owner);
    let writes = 0;
    const orders: (string | null)[] = [];
    page.on("request", (request) => {
      if (request.method() === "POST" && new URL(request.url()).pathname === "/tickets") {
        writes++;
        orders.push(request.postDataJSON().order_id);
      }
    });
    const send = page.getByRole("button", { name: "Send", exact: true });
    const draft = page.getByRole("region", { name: "Ticket draft" });
    await page.locator("#chat-message").fill("Please open a ticket: The item arrived broken");
    await send.click();
    await expect(draft).toHaveCount(0);
    await expect(page.locator('[data-confirmation-operation="create_ticket"]').first()).toBeVisible({ timeout: 15_000 });
    expect(writes).toBe(0);
    await page.getByRole("button", { name: "Create ticket", exact: true }).click();
    await expect(draft.getByLabel("Subject")).toHaveValue("");
    await draft.getByLabel("Subject").fill("Cancelled draft");
    await draft.getByRole("button", { name: "Cancel" }).click();
    await expect(draft).toHaveCount(0);
    expect(writes).toBe(0);
    await page.getByRole("button", { name: "Create ticket", exact: true }).click();
    await expect(draft.getByLabel("Subject")).toHaveValue("");
    await draft.getByLabel("Subject").fill("Edited from chat");
    const confirm = draft.getByRole("button", { name: "Confirm and create ticket" });
    await confirm.evaluate((button: HTMLButtonElement) => { button.click(); button.click(); });
    const created = page.getByRole("link", { name: /View ticket [a-f0-9-]{36}/ });
    await expect(created).toBeVisible();
    const ticketPath = await created.getAttribute("href");
    expect(writes).toBe(1);
    expect(orders).toEqual([ownOrder.id]);
    expect(ticketPath).toMatch(/^\/tickets\/[a-f0-9-]{36}$/);
    await created.click();
    await expect(page.getByRole("heading", { name: "Edited from chat" })).toBeVisible();
    await expect(page.getByRole("link", { name: ownOrder.id })).toBeVisible();
    await page.getByRole("link", { name: "Back to tickets" }).click();
    await expect(page.getByRole("link", { name: "Edited from chat" })).toBeVisible();
  });

  test("clears a chat draft association and isolates tickets when the account changes", async ({ page, context }) => {
    const owner = await customer();
    const other = await customer();
    const ownOrder = await order(owner);
    await visit(page, `/chat?order=${ownOrder.id}`, owner);
    await page.getByRole("button", { name: "Create ticket", exact: true }).click();
    const draft = page.getByRole("region", { name: "Ticket draft" });
    await draft.getByLabel("Subject").fill("Private draft");
    await refreshDisposableSession(page, owner);
    await page.getByRole("button", { name: "Clear order" }).click();
    await expect(draft.getByText("No related order", { exact: true })).toBeVisible();
    await expect(draft.getByLabel("Subject")).toHaveValue("Private draft");
    const ownerTicket = await commerceFixture<{ id: string }>("tickets", "POST", {
      customer_id: owner.id, subject: "Private ticket", order_id: ownOrder.id,
    });
    const tab = await context.newPage();
    await tab.goto("/login");
    await signIn(tab, other);
    await expect(tab).toHaveURL(new URL("/", tab.url()).href);
    await expect(draft).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Selected order" })).toHaveCount(0);
    await page.goto(`/tickets/${ownerTicket.id}`);
    await expect(page.getByText("This page could not be found.")).toBeVisible();
    await expect(page.getByText("Private ticket")).toHaveCount(0);
  });

  test("customer pagination and messages never include another account or internal evidence", async ({ page }, testInfo) => {
    const owner = await customer();
    const foreign = await customer();
    const orders = await Promise.all(Array.from({ length: 21 }, () => order(owner)));
    const foreignOrder = await order(foreign);
    const ticket = await commerceFixture<{ id: string }>("tickets", "POST", {
      customer_id: owner.id, subject: "Visible message test", status: "waiting_customer",
    });
    await commerceFixture("ticket_messages", "POST", {
      ticket_id: ticket.id, sender_type: "ai", content: "Visible test message",
    });
    await commerceFixture("ticket_messages", "POST", {
      ticket_id: ticket.id, sender_type: "ai", content: "Internal test evidence", is_internal: true,
    });
    await visit(page, "/orders", owner);
    await expect(page.getByRole("navigation", { name: "Pagination" })).toContainText("1–20 of 21");
    await page.getByRole("link", { name: "Next", exact: true }).click();
    await expect(page.getByRole("navigation", { name: "Pagination" })).toContainText("21–21 of 21");
    await expect(page.getByText(foreignOrder.id, { exact: false })).toHaveCount(0);
    await page.goto("/tickets/new");
    await page.getByRole("button", { name: "Choose an order" }).click();
    await page.getByRole("button", { name: "Next orders" }).click();
    const selector = page.getByRole("combobox", { name: "Choose a related order" });
    await expect(selector.locator("option")).toHaveCount(2);
    const option = await selector.locator("option").last().getAttribute("value");
    expect(orders.some(({ id }) => id === option)).toBe(true);
    const started = performance.now();
    const checkpoints: { step: string; elapsedMs: number }[] = [];
    const record = (step: string) => checkpoints.push({ step, elapsedMs: Math.round(performance.now() - started) });
    try {
      record("picker-ready");
      await refreshDisposableSession(page, owner);
      record("same-account-refresh-delivered");
      await expect(page.getByRole("heading", { name: "Welcome back" })).toHaveCount(0);
      await selector.selectOption(option!, { timeout: 5_000 });
      record("order-selected");
    } catch (error) {
      record(new URL(page.url()).pathname === "/login" ? "login-visible" : "picker-interrupted");
      await testInfo.attach("session-checkpoints", { body: JSON.stringify(checkpoints), contentType: "application/json" });
      throw error;
    }
    await expect(page.getByRole("button", { name: "Remove order" })).toBeVisible();
    await page.goto(`/tickets/${ticket.id}`);
    await expect(page.getByText("Waiting customer", { exact: true })).toBeVisible();
    await expect(page.getByText("Visible test message", { exact: true })).toBeVisible();
    await expect(page.getByText("Internal test evidence", { exact: true })).toHaveCount(0);
    await expect(page.getByRole("navigation", { name: "Pagination" })).toContainText("1–1 of 1");
  });

  test("late order and ticket responses cannot populate the new account", async ({ page, context }) => {
    const owner = await customer();
    const other = await customer();
    const ownOrder = await order(owner);
    await visit(page, "/tickets/new", owner);
    let release = () => {};
    const hold = new Promise<void>((resolve) => { release = resolve; });
    let oldRead = false;
    let oldWrite = false;
    await page.route("**/orders?**", async (route) => {
      const response = await route.fetch();
      oldRead = true;
      await hold;
      await route.fulfill({ response }).catch(() => {});
    });
    await page.route("**/tickets", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      const response = await route.fetch();
      expect(response.status()).toBe(201);
      oldWrite = true;
      await hold;
      await route.fulfill({ response }).catch(() => {});
    });
    try {
      await page.getByRole("button", { name: "Choose an order" }).click();
      await expect.poll(() => oldRead).toBe(true);
      await page.getByLabel("Subject").fill("Committed under the old account");
      await page.getByRole("button", { name: "Create ticket", exact: true }).click();
      await expect.poll(() => oldWrite).toBe(true);
      const tab = await context.newPage();
      await tab.goto("/login");
      await signIn(tab, other);
      await expect(tab).toHaveURL(new URL("/", tab.url()).href);
      await expect(page.getByLabel("Subject")).toHaveValue("");
      release();
      await expect(page.getByRole("heading", { name: "Create a support ticket" })).toBeVisible();
      await expect(page.getByText(ownOrder.id, { exact: false })).toHaveCount(0);
      await expect(page.getByText("Committed under the old account", { exact: true })).toHaveCount(0);
      await page.goto("/tickets");
      await expect(page.getByText("You have no tickets yet.")).toBeVisible();
    } finally {
      release();
    }
  });
});
