import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import {
  AUTH_COOKIE_NAME,
  commerceFixture,
  createTestUser,
  deleteCommerceUser,
  disposableCommerceStack,
  signIn,
  type TestUser,
} from "./support";

function psql(sql: string): string {
  return execFileSync(
    "docker",
    [
      "exec",
      `supabase_db_${process.env.E2E_DISPOSABLE_STACK}`,
      "psql",
      "-q",
      "-t",
      "-A",
      "-v",
      "ON_ERROR_STOP=1",
      "-U",
      "postgres",
      "-d",
      "postgres",
      "-c",
      sql,
    ],
    { timeout: 10_000, encoding: "utf8" },
  ).trim();
}

test.describe("Simulated payment checkout, retry, expiry, and isolation (T-24.4)", () => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");

  const users: TestUser[] = [];
  const productIds: string[] = [];
  const orderIds: string[] = [];

  async function customer() {
    const user = await createTestUser("customer");
    users.push(user);
    return user;
  }

  async function admin() {
    const user = await createTestUser("admin");
    users.push(user);
    return user;
  }

  async function product(name: string, price: string, stock: number) {
    const created = await commerceFixture<{ id: string; sku: string; name: string; price: string; stock: number }>(
      "products",
      "POST",
      {
        sku: `PAYE2E-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        name,
        description: "Payment E2E test product",
        price,
        stock,
        category: "Electronics",
      },
    );
    productIds.push(created.id);
    return created;
  }

  async function visitAs(page: Page, path: string, user: TestUser) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
    await signIn(page, user);
    await expect(page).toHaveURL(new URL(path, page.url()).href);
  }

  test.afterEach(async () => {
    for (const id of orderIds.splice(0)) {
      psql(`delete from public.payments where order_id = '${id}'`);
      psql(`delete from public.audit_logs where metadata->>'order_id' = '${id}'`);
      psql(`delete from public.orders where id = '${id}'`);
    }
    for (const user of users.splice(0)) await deleteCommerceUser(user);
    for (const id of productIds.splice(0)) await commerceFixture("products", "DELETE", `id=eq.${id}`);
  });

  test("Journey 1: add to cart -> checkout pending -> simulate payment -> confirmed -> reload -> admin fulfilment", async ({
    page,
    context,
  }) => {
    const cust = await customer();
    const adm = await admin();
    const item = await product("E2E Payment Headphones", "790.00", 5);

    await visitAs(page, "/cart", cust);
    await page.goto(`/products/${item.id}`);
    await page.getByLabel("Quantity", { exact: true }).fill("2");
    await page.getByRole("button", { name: "Add to Cart" }).click();
    await expect(page.getByText(/Added 2 items to cart/)).toBeVisible();

    await page.goto("/cart");
    await expect(page.getByText(item.name)).toBeVisible();
    await page.getByRole("button", { name: "Buy Now" }).click();
    await expect(page.getByRole("heading", { name: /Order summary/ })).toBeVisible();
    await page.getByRole("button", { name: "Confirm order" }).click();

    await expect(page.getByRole("heading", { name: "Order created" })).toBeVisible();
    await expect(page.getByTestId("payment-order-total")).toHaveText("₹1,580");
    await expect(page.getByTestId("expiry-countdown")).toBeVisible();

    const orderText = await page.getByText(/^Order [a-f0-9-]+$/).innerText();
    const orderId = orderText.replace("Order ", "").trim();
    orderIds.push(orderId);

    // Simulate successful payment from /cart checkout
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)\. Your order is now confirmed\./)).toBeVisible();
    await expect(page.getByRole("button", { name: "Pay Now (Simulated)" })).toHaveCount(0);

    // Navigate to /orders/[id] and reload to verify persisted payment history & confirmed status
    await page.getByRole("link", { name: "View order details" }).first().click();
    await expect(page).toHaveURL(`/orders/${orderId}`);
    await page.reload();
    await expect(page.getByText("Confirmed").first()).toBeVisible();
    await expect(page.getByTestId("payment-history-list")).toContainText("₹1,580");
    await expect(page.getByTestId("payment-history-list")).toContainText(/Succeeded/i);
    await expect(page.getByRole("button", { name: "Pay Now (Simulated)" })).toHaveCount(0);

    // Verify administrator fulfilment remains available
    await context.clearCookies();
    await page.addInitScript((name) => {
      window.localStorage.clear();
      document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
    }, AUTH_COOKIE_NAME);
    await visitAs(page, `/dashboard/orders/${orderId}`, adm);
    await expect(page.getByRole("button", { name: "Mark as Processing" })).toBeVisible();
  });

  test("Failed-payment retry: failed attempt keeps pending & stock, retry succeeds with 2 attempts and 1 order", async ({
    page,
  }) => {
    const cust = await customer();
    const item = await product("E2E Retry Speaker", "450.00", 6);

    await visitAs(page, "/cart", cust);
    await page.goto(`/products/${item.id}`);
    await page.getByLabel("Quantity", { exact: true }).fill("2");
    await page.getByRole("button", { name: "Buy Now" }).click();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);

    const orderId = page.url().split("/").pop()!;
    orderIds.push(orderId);

    const requestIds: string[] = [];
    page.on("request", (req) => {
      if (req.method() === "POST" && req.url().endsWith(`/orders/${orderId}/payments`)) {
        const body = req.postDataJSON() as { client_request_id?: string } | null;
        if (body?.client_request_id) requestIds.push(body.client_request_id);
      }
    });

    // 1. Simulate payment failure
    await page.getByRole("button", { name: "Simulate Payment Failure" }).click();
    await expect(page.getByText(/Simulated payment failed/)).toBeVisible();
    await expect(page.getByTestId("payment-history-list")).toContainText(/Failed/i);
    await expect(page.getByTestId("payment-history-list")).toContainText("Simulated payment failure");
    await expect(page.getByRole("button", { name: "Pay Now (Simulated)" })).toBeVisible();

    // Order remains pending and stock remains 4 (6 - 2)
    expect(psql(`select status::text from public.orders where id = '${orderId}'`)).toBe("pending");
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");

    // 2. Retry with Pay Now (Simulated) -> new request ID
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)/)).toBeVisible();
    await page.reload();

    await expect(page.getByText("Confirmed").first()).toBeVisible();
    await expect(page.getByTestId("payment-history-list").locator("li")).toHaveCount(2);
    expect(requestIds).toHaveLength(2);
    expect(requestIds[0]).not.toBe(requestIds[1]);
    expect(psql(`select count(*) from public.orders where customer_id = '${cust.id}'`)).toBe("1");
    expect(psql(`select count(*) from public.payments where order_id = '${orderId}' and status = 'succeeded'`)).toBe("1");
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");
  });

  test("Expired order disables payment, reconciles cancelled status, and restores stock", async ({
    page,
  }) => {
    const cust = await customer();
    const item = await product("E2E Expiry Watch", "600.00", 5);

    await visitAs(page, "/cart", cust);
    await page.goto(`/products/${item.id}`);
    await page.getByRole("button", { name: "Buy Now" }).click();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);

    const orderId = page.url().split("/").pop()!;
    orderIds.push(orderId);
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");

    // Expire the pending order via DB fixture instead of waiting 30 minutes
    psql(`update public.orders set expires_at = now() - interval '1 minute' where id = '${orderId}'`);
    await page.reload();

    // Countdown elapsed -> payment buttons disabled
    await expect(page.getByTestId("expiry-countdown")).toContainText(/Reservation window elapsed/);
    await expect(page.getByRole("button", { name: "Pay Now (Simulated)" })).toBeDisabled();

    // Trigger lazy expiry on backend and verify reconciled cancelled status + stock restoration
    psql(`select public.expire_stale_pending_orders(10)`);
    await page.getByRole("button", { name: "Refresh status" }).click();
    await expect(page.getByText("Cancelled").first()).toBeVisible();
    await expect(page.getByRole("button", { name: "Pay Now (Simulated)" })).toHaveCount(0);
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("5");
  });

  test("Duplicate-submit protection and uncertain response-interruption recovery reuse client_request_id", async ({
    page,
  }) => {
    const cust = await customer();
    const item = await product("E2E Recovery Keyboard", "990.00", 5);

    await visitAs(page, "/cart", cust);
    await page.goto(`/products/${item.id}`);
    await page.getByRole("button", { name: "Buy Now" }).click();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);

    const orderId = page.url().split("/").pop()!;
    orderIds.push(orderId);

    const seenRequestIds: string[] = [];
    let failFirst = true;
    await page.route(`**/orders/${orderId}/payments`, async (route) => {
      if (route.request().method() !== "POST") {
        await route.continue();
        return;
      }
      const body = route.request().postDataJSON() as { client_request_id?: string } | null;
      if (body?.client_request_id) seenRequestIds.push(body.client_request_id);

      if (failFirst) {
        failFirst = false;
        await route.abort("connectionreset");
        return;
      }
      await route.continue();
    });

    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Connection interrupted before payment confirmation/)).toBeVisible();
    await expect(page.getByRole("button", { name: "Retry last attempt" })).toBeVisible();

    await page.getByRole("button", { name: "Retry last attempt" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)/)).toBeVisible();

    expect(seenRequestIds).toHaveLength(2);
    expect(seenRequestIds[0]).toBe(seenRequestIds[1]);
    expect(psql(`select count(*) from public.payments where order_id = '${orderId}'`)).toBe("1");
  });

  test("Customer isolation: foreign customer cannot view or pay another customer's order", async ({
    page,
    context,
  }) => {
    const custA = await customer();
    const custB = await customer();
    const item = await product("E2E Isolated Lamp", "350.00", 5);

    await visitAs(page, "/cart", custA);
    await page.goto(`/products/${item.id}`);
    await page.getByRole("button", { name: "Buy Now" }).click();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);

    const orderId = page.url().split("/").pop()!;
    orderIds.push(orderId);

    await context.clearCookies();
    await page.addInitScript((name) => {
      window.localStorage.clear();
      document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
    }, AUTH_COOKIE_NAME);

    await visitAs(page, `/orders/${orderId}`, custB);
    await expect(page.getByText(/404|could not be found|not found|unavailable/i).first()).toBeVisible();
    await expect(page.getByRole("button", { name: "Pay Now (Simulated)" })).toHaveCount(0);
  });
});
