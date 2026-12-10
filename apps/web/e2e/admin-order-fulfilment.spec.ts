import { expect, test } from "@playwright/test";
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

function psql(sql: string) {
  execFileSync(
    "docker",
    [
      "exec",
      `supabase_db_${process.env.E2E_DISPOSABLE_STACK}`,
      "psql",
      "-q",
      "-v",
      "ON_ERROR_STOP=1",
      "-U",
      "postgres",
      "-d",
      "postgres",
      "-c",
      sql,
    ],
    { timeout: 10_000 },
  );
}

test.describe("Administrator order fulfilment on /dashboard/orders/[id]", () => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");

  const users: TestUser[] = [];
  const productIds: string[] = [];
  const orderIds: string[] = [];

  test.afterEach(async () => {
    for (const id of orderIds.splice(0)) {
      psql(`delete from public.audit_logs where metadata->>'order_id' = '${id}'`);
      psql(`delete from public.orders where id = '${id}'`);
    }
    for (const user of users.splice(0)) await deleteCommerceUser(user);
    for (const id of productIds.splice(0)) await commerceFixture("products", "DELETE", `id=eq.${id}`);
  });

  async function seedOrder(customerId: string, status: string) {
    const prod = await commerceFixture<{ id: string }>("products", "POST", {
      sku: `FULFIL-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
      name: "E2E Fulfilment Jacket",
      description: "Test product",
      price: "499.00",
      stock: 5,
      category: "Clothing",
    });
    productIds.push(prod.id);

    const orderId = crypto.randomUUID();
    orderIds.push(orderId);
    psql(
      `insert into public.orders (id, customer_id, status, total, currency) values ('${orderId}', '${customerId}', '${status}', 499.00, 'INR'); ` +
        `insert into public.order_items (order_id, product_id, quantity, price) values ('${orderId}', '${prod.id}', 1, 499.00);`,
    );
    return orderId;
  }

  test("admin advances confirmed order through delivered, customer sees updated status, and non-fulfillable statuses hide actions", async ({
    page,
  }) => {
    const customer = await createTestUser("customer");
    const admin = await createTestUser("admin");
    users.push(customer, admin);

    const confirmedOrderId = await seedOrder(customer.id, "confirmed");
    const pendingOrderId = await seedOrder(customer.id, "pending");
    const cancelledOrderId = await seedOrder(customer.id, "cancelled");
    const refundedOrderId = await seedOrder(customer.id, "refunded");

    // Sign in as admin.
    await page.goto(`/login?redirectTo=/dashboard/orders/${confirmedOrderId}`);
    await signIn(page, admin);
    await expect(page).toHaveURL(new RegExp(`/dashboard/orders/${confirmedOrderId}`));

    const fulfilmentSection = page.getByRole("region", { name: "Order Fulfilment" });
    await expect(fulfilmentSection.locator('[data-status="confirmed"]')).toBeVisible();

    // 1. confirmed -> processing (with loading / duplicate-submit protection)
    const delayed = Promise.withResolvers<void>();
    const hit = Promise.withResolvers<void>();
    await page.route(`**/admin/orders/${confirmedOrderId}/status`, async (route) => {
      const response = await route.fetch();
      hit.resolve();
      await delayed.promise;
      await route.fulfill({ response });
    });

    await fulfilmentSection.getByRole("button", { name: "Mark as Processing" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    // Keyboard interaction: confirm button works via Enter/click, disabled while pending.
    await dialog.getByRole("button", { name: "Mark as Processing" }).click();
    await hit.promise;
    await expect(dialog.getByRole("button", { name: "Updating…" })).toBeDisabled();
    // Status must not optimistically flip before server responds.
    await expect(fulfilmentSection.locator('[data-status="confirmed"]')).toBeVisible();

    delayed.resolve();
    await expect(fulfilmentSection.locator('[data-status="processing"]')).toBeVisible();
    await page.unroute(`**/admin/orders/${confirmedOrderId}/status`);
    await expect(fulfilmentSection.getByRole("status")).toContainText("Order status updated to Processing.");

    // 2. processing -> shipped
    await fulfilmentSection.getByRole("button", { name: "Mark as Shipped" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Mark as Shipped" }).click();
    await expect(fulfilmentSection.locator('[data-status="shipped"]')).toBeVisible();

    // 3. shipped -> delivered
    await fulfilmentSection.getByRole("button", { name: "Mark as Delivered" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Mark as Delivered" }).click();
    await expect(fulfilmentSection.locator('[data-status="delivered"]')).toBeVisible();
    await expect(fulfilmentSection.getByRole("button", { name: /Mark as/ })).toHaveCount(0);

    // 4. pending, cancelled, refunded expose no fulfilment actions
    for (const [oid, st] of [
      [pendingOrderId, "pending"],
      [cancelledOrderId, "cancelled"],
      [refundedOrderId, "refunded"],
    ] as const) {
      await page.goto(`/dashboard/orders/${oid}`);
      await expect(fulfilmentSection.locator(`[data-status="${st}"]`)).toBeVisible();
      await expect(fulfilmentSection.getByRole("button", { name: /Mark as/ })).toHaveCount(0);
    }

    // 5. Verify customer order history and detail reflect "delivered"
    await page.context().clearCookies();
    await page.goto(`/login?redirectTo=/orders/${confirmedOrderId}`);
    await signIn(page, customer);
    await expect(page.locator('[data-status="delivered"]')).toBeVisible();
    await page.goto("/orders");
    await expect(
      page
        .getByRole("row")
        .filter({ has: page.locator(`a[href="/orders/${confirmedOrderId}"]`) })
        .locator('[data-status="delivered"]'),
    ).toBeVisible();
  });

  test("reconciles stale order state on 409 conflict", async ({ page }) => {
    const customer = await createTestUser("customer");
    const admin = await createTestUser("admin");
    users.push(customer, admin);

    const orderId = await seedOrder(customer.id, "confirmed");
    await page.goto(`/login?redirectTo=/dashboard/orders/${orderId}`);
    await signIn(page, admin);

    const fulfilmentSection = page.getByRole("region", { name: "Order Fulfilment" });
    await expect(fulfilmentSection.locator('[data-status="confirmed"]')).toBeVisible();

    // Open confirmation dialog while UI still sees "confirmed".
    await fulfilmentSection.getByRole("button", { name: "Mark as Processing" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();

    // Advance out-of-band via API so the UI's transition becomes stale (409).
    const cookie = (await page.context().cookies()).find(({ name }) => name === AUTH_COOKIE_NAME)!;
    const { access_token } = JSON.parse(Buffer.from(cookie.value.slice("base64-".length), "base64url").toString());
    const api = process.env.NEXT_PUBLIC_API_URL!;
    const outOfBand = await page.request.post(`${api}/admin/orders/${orderId}/status`, {
      headers: { Authorization: `Bearer ${access_token}` },
      data: { status: "processing" },
    });
    expect(outOfBand.status()).toBe(200);

    // Submitting stale confirmation triggers 409 and reconciles UI to "processing" -> "Mark as Shipped".
    await dialog.getByRole("button", { name: "Mark as Processing" }).click();
    await expect(fulfilmentSection.getByRole("alert")).toBeVisible();
    await expect(fulfilmentSection.locator('[data-status="processing"]')).toBeVisible();
    await expect(fulfilmentSection.getByRole("button", { name: "Mark as Shipped" })).toBeVisible();
  });
});
