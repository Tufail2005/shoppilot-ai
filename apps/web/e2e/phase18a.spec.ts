import { expect, test, type Page } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import { isAbsolute, join, relative, resolve } from "node:path";
import { commerceFixture, createTestUser, deleteCommerceUser, deleteTestUser, disposableCommerceStack, signIn } from "./support";

const fixture = process.env.E2E_PHASE18A_FIXTURE
  ? JSON.parse(process.env.E2E_PHASE18A_FIXTURE) as { ticket: string; escalation: string; product: string; internalTitle: string }
  : null;
const viewports = [360, 390, 768, 1024, 1440, 1920];
const capture = process.env.E2E_PHASE18A_CAPTURE_DIR;

function screenshotDirectory() {
  if (!capture) return;
  const fromRepo = relative(resolve("../.."), resolve(capture));
  if (!isAbsolute(capture) || (!isAbsolute(fromRepo) && !fromRepo.startsWith(".."))) {
    throw new Error("Set E2E_PHASE18A_CAPTURE_DIR to an absolute path outside the repository");
  }
  return capture;
}

test("renders and exercises all Phase 18A routes with disposable data", async ({ browser }) => {
  test.skip(!fixture || !disposableCommerceStack(), "Run with the disposable Phase 18A browser fixtures.");
  test.setTimeout(300_000);
  const { ticket, escalation, product, internalTitle } = fixture!;
  const directory = screenshotDirectory();
  if (directory) await mkdir(directory, { recursive: true });
  const customer = await createTestUser("customer");
  const admin = await createTestUser("admin");
  const pages: Page[] = [];

  async function open() {
    const page = await browser.newPage({
      baseURL: test.info().project.use.baseURL,
      viewport: { width: 1440, height: 960 },
      reducedMotion: "reduce",
    });
    pages.push(page);
    return page;
  }

  async function capturePage(page: Page, name: string, route: string) {
    const response = await page.goto(route);
    expect(response?.status(), route).toBe(200);
    expect(new URL(page.url()).pathname).toBe(route.split("?")[0]);
    await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
    for (const width of viewports) {
      await page.setViewportSize({ width, height: width < 768 ? 844 : 960 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth), `${route} at ${width}px`).toBeLessThanOrEqual(width);
      if (directory && (width === 390 || width === 1440)) {
        await page.screenshot({ path: join(directory, `${name}-${width}.png`), fullPage: true, animations: "disabled" });
      }
    }
    await page.setViewportSize({ width: 1440, height: 960 });
  }

  try {
    const order = await commerceFixture<{ id: string }>("orders", "POST", { customer_id: customer.id, status: "shipped", total: "59.90" });
    const customerTicket = await commerceFixture<{ id: string }>("tickets", "POST", {
      customer_id: customer.id, subject: "Order delivery question", description: "Please check my order details.",
      order_id: order.id, status: "open", priority: "low",
    });
    await commerceFixture("order_items", "POST", { order_id: order.id, product_id: product, quantity: 2, price: "29.95" });

    const publicPage = await open();
    for (const [name, route] of [
      ["01-landing", "/"], ["02-login", "/login"], ["03-signup", "/signup"],
      ["04-catalog", "/products"], ["05-product-detail", `/products/${product}`],
    ]) await capturePage(publicPage, name, route);
    await publicPage.goto("/login");
    const password = publicPage.getByLabel("Password", { exact: true });
    await expect(password).toHaveAttribute("type", "password");
    await publicPage.getByRole("button", { name: "Show password" }).click();
    await expect(password).toHaveAttribute("type", "text");
    await publicPage.getByRole("button", { name: "Hide password" }).click();
    await expect(password).toHaveAttribute("type", "password");

    const shopper = await open();
    await shopper.goto("/account");
    await signIn(shopper, customer);
    await expect(shopper).toHaveURL(/\/account$/);
    for (const [name, route] of [
      ["06-account", "/account"], ["07-chat", "/chat"], ["08-orders", "/orders"], ["09-order-detail", `/orders/${order.id}`],
      ["10-tickets", "/tickets"], ["11-ticket-detail", `/tickets/${customerTicket.id}`], ["12-new-ticket", `/tickets/new?order=${order.id}`],
    ]) await capturePage(shopper, name, route);
    await shopper.setViewportSize({ width: 390, height: 844 });
    const navigation = shopper.getByRole("button", { name: "Open navigation" });
    await expect(navigation).toHaveAttribute("aria-expanded", "false");
    await navigation.click();
    await expect(navigation).toHaveAttribute("aria-expanded", "true");
    await expect(shopper.getByRole("dialog", { name: "Customer workspace" })).toHaveAttribute(
      "id", (await navigation.getAttribute("aria-controls"))!,
    );
    await expect(shopper.getByRole("navigation", { name: "Customer workspace" })).toBeVisible();
    if (directory) await shopper.screenshot({ path: join(directory, "state-customer-drawer-390.png") });
    await shopper.keyboard.press("Escape");
    await expect(navigation).toHaveAttribute("aria-expanded", "false");
    await expect(navigation).toBeFocused();
    await navigation.click();
    await shopper.mouse.click(386, 40);
    await expect(navigation).toBeFocused();
    await shopper.goto(`/orders?order_id=${order.id}&status=pending`);
    await expect(shopper.getByText(/no (?:matching )?orders/i).first()).toBeVisible();

    await shopper.goto(`/chat?order=${order.id}`);
    await expect(shopper.getByRole("link", { name: `Order ${order.id}` })).toBeVisible();
    await shopper.getByRole("textbox", { name: /message/i }).fill("What is the return policy?");
    await shopper.getByRole("button", { name: "Send", exact: true }).click();
    await expect(shopper.getByText(/return window is 30 days/i).first()).toBeVisible({ timeout: 25_000 });
    await expect(shopper.getByText(internalTitle)).toHaveCount(0);
    if (directory) await shopper.screenshot({ path: join(directory, "state-customer-chat-answer-390.png"), fullPage: true });

    const operator = await open();
    await operator.goto("/dashboard");
    await signIn(operator, admin);
    await expect(operator).toHaveURL(/\/dashboard$/);
    for (const [name, route] of [
      ["13-admin-overview", "/dashboard"], ["14-admin-orders", `/dashboard/orders?order_id=${order.id}`],
      ["15-admin-order-detail", `/dashboard/orders/${order.id}`], ["16-admin-tickets", "/dashboard/tickets"],
      ["17-admin-ticket-detail", `/dashboard/tickets/${ticket}`], ["18-escalations", "/dashboard/escalations"],
      ["19-escalation-detail", `/dashboard/escalations/${escalation}`], ["20-knowledge-base", "/dashboard/knowledge-base"],
      ["21-ai-operations", "/dashboard/ai-operations"], ["22-knowledge-assistant", "/dashboard/knowledge-assistant"],
    ]) await capturePage(operator, name, route);

    await operator.getByRole("button", { name: "Collapse sidebar" }).click();
    await expect(operator.getByRole("link", { name: "Knowledge Assistant" })).toHaveAttribute("aria-current", "page");
    await operator.getByRole("button", { name: "Expand sidebar" }).click();
    await operator.getByRole("button", { name: "What is our returns policy?" }).click();
    await expect(operator.getByRole("textbox", { name: "Question" })).toHaveValue("What is our returns policy?");
    await expect(operator.getByRole("textbox", { name: "Question" })).toBeFocused();
    await expect(operator.getByText(internalTitle)).toHaveCount(0);
    await operator.getByRole("button", { name: "Ask Knowledge Assistant" }).click();
    await expect(operator.getByText(/return window is 30 days/i)).toBeVisible({ timeout: 25_000 });
    await expect(operator.getByText(internalTitle)).toBeVisible();
    if (directory) await operator.screenshot({ path: join(directory, "state-admin-knowledge-answer-1440.png"), fullPage: true });
    await operator.reload();
    await expect(operator).toHaveURL(/\/dashboard\/knowledge-assistant$/);
    await expect(operator.getByText(internalTitle)).toHaveCount(0);

    await operator.goto("/dashboard/orders");
    await expect(operator).toHaveURL(/\/dashboard\/orders$/);
    await expect(operator.getByRole("heading", { name: "All Orders" })).toBeVisible();
    await operator.getByLabel("Exact order ID").fill(order.id);
    await expect(operator.getByLabel("Status")).toBeAttached();
    await operator.getByLabel("Status").selectOption("shipped");
    await operator.getByRole("button", { name: "Apply filters" }).click();
    await expect(operator).toHaveURL(/status=shipped&order_id=|order_id=.*&status=shipped/);
    await operator.getByRole("link", { name: `View order ${order.id}` }).click();
    await operator.getByRole("link", { name: "View related tickets" }).click();
    await expect(operator).toHaveURL(new RegExp(`/dashboard/tickets\\?order_id=${order.id}`));
    await expect(operator.getByText("Order delivery question")).toBeVisible();
    await operator.goto(`/dashboard/tickets/${ticket}`);
    await operator.getByRole("button", { name: "Take over", exact: true }).click();
    const confirmation = operator.getByRole("dialog");
    await expect(confirmation.getByRole("button", { name: "Cancel" })).toBeFocused();
    if (directory) await operator.screenshot({ path: join(directory, "state-admin-takeover-dialog-1440.png") });
    await operator.keyboard.press("Escape");
    await expect(confirmation).toHaveCount(0);
    await expect(operator.getByRole("button", { name: "Take over", exact: true })).toBeFocused();
    await shopper.goto("/dashboard/knowledge-assistant");
    await expect(shopper.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
  } finally {
    await Promise.all(pages.map((page) => page.close()));
    await deleteCommerceUser(customer);
    await deleteTestUser(admin);
  }
});
