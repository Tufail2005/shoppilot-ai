import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import {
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

test.describe("Cancellation, Return, Refund & Inspection Journeys (T-25.5)", () => {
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
        sku: `CR255-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        name,
        description: "T-25.5 E2E product",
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

  async function createPendingOrderViaUi(page: Page, item: { id: string; name: string }, qty = "1"): Promise<string> {
    await page.goto(`/products/${item.id}`);
    await page.getByLabel("Quantity", { exact: true }).fill(qty);
    await page.getByRole("button", { name: "Add to Cart" }).click();
    await expect(page.getByText(new RegExp(`Added ${qty} `))).toBeVisible();

    await page.goto("/cart");
    await expect(page.getByText(item.name)).toBeVisible();
    await page.getByRole("button", { name: "Buy Now" }).click();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page.getByRole("heading", { name: "Order created" })).toBeVisible();

    const orderText = await page.getByText(/^Order [a-f0-9-]+$/).innerText();
    const orderId = orderText.replace("Order ", "").trim();
    orderIds.push(orderId);
    return orderId;
  }

  test.afterEach(async () => {
    for (const id of orderIds.splice(0)) {
      psql(`
        delete from public.order_cancellations where order_id = '${id}';
        delete from public.returns where order_id = '${id}';
        delete from shoppilot_ticket.escalation_decisions where escalation_id in (
          select e.id from public.escalations e
          join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id
          where d.order_id = '${id}'
        );
        delete from public.escalations where refund_decision_id in (
          select id from shoppilot_ticket.refund_decisions where order_id = '${id}'
        );
        delete from shoppilot_ticket.refund_decisions where order_id = '${id}';
        delete from public.payments where order_id = '${id}';
        delete from public.audit_logs where metadata->>'order_id' = '${id}';
        delete from public.orders where id = '${id}';
      `);
    }
    for (const user of users.splice(0)) await deleteCommerceUser(user);
    for (const id of productIds.splice(0)) await commerceFixture("products", "DELETE", `id=eq.${id}`);
  });

  test("Unpaid cancellation restores stock with no refund", async ({ page }) => {
    const cust = await customer();
    const item = await product("Unpaid Cancel Mouse", "300.00", 5);

    await visitAs(page, "/cart", cust);
    const orderId = await createPendingOrderViaUi(page, item, "2");
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("3");

    await page.goto(`/orders/${orderId}`);
    await page.getByRole("button", { name: "Cancel Order" }).click();
    await page.getByLabel(/Cancellation reason/).fill("Ordered by mistake");
    await page.getByRole("button", { name: "Confirm Cancel Order" }).click();

    await expect(page.getByText(/Order cancelled\. Reserved stock has been restored with no payment to refund\./)).toBeVisible();
    await expect(page.getByRole("button", { name: "Cancel Order" })).toHaveCount(0);
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("5");
    expect(psql(`select count(*) from shoppilot_ticket.refund_decisions where order_id = '${orderId}'`)).toBe("0");

    await page.reload();
    await expect(page.getByText("Ordered by mistake")).toBeVisible();
  });

  test("Auto-approved paid cancellation at exact ₹500 threshold settles refund and restores stock once", async ({
    page,
  }) => {
    const cust = await customer();
    const item = await product("Exact Threshold Cable", "500.00", 4);

    await visitAs(page, "/cart", cust);
    const orderId = await createPendingOrderViaUi(page, item, "1");
    await page.goto(`/orders/${orderId}`);
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)/)).toBeVisible();
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("3");

    await page.getByRole("button", { name: "Cancel Order" }).click();
    await page.getByRole("button", { name: "Confirm Cancel Order" }).click();
    await expect(page.getByText(/simulated refund of ₹500 settled/i)).toBeVisible();

    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");
    expect(psql(`select status from public.orders where id = '${orderId}'`)).toBe("refunded");
    expect(psql(`select settlement from shoppilot_ticket.refund_decisions where order_id = '${orderId}'`)).toBe("settled");

    await page.reload();
    await expect(page.getByText(/Settlement: Settled/)).toBeVisible();
  });

  test("Admin-approved paid cancellation above threshold settles via escalation page with reject unavailable", async ({
    page,
    browser,
  }) => {
    const cust = await customer();
    const adm = await admin();
    const item = await product("Above Threshold Monitor", "650.00", 3);

    await visitAs(page, "/cart", cust);
    const orderId = await createPendingOrderViaUi(page, item, "1");
    await page.goto(`/orders/${orderId}`);
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)/)).toBeVisible();

    await page.getByRole("button", { name: "Cancel Order" }).click();
    await page.getByRole("button", { name: "Confirm Cancel Order" }).click();
    await expect(page.getByText(/pending administrator review/i)).toBeVisible();
    await expect(page.getByText(/Settlement: Not settled/)).toBeVisible();
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("3");

    const escId = psql(`
      select e.id from public.escalations e
      join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id
      where d.order_id = '${orderId}'
    `);
    expect(escId).not.toBe("");

    const adminContext = await browser.newContext();
    const adminPage = await adminContext.newPage();
    await visitAs(adminPage, `/dashboard/escalations/${escId}`, adm);
    await expect(adminPage.getByRole("button", { name: "Approve" })).toBeVisible();
    await expect(adminPage.getByRole("button", { name: "Reject" })).toHaveCount(0);

    await adminPage.getByRole("button", { name: "Approve" }).click();
    await adminPage.getByRole("button", { name: "Confirm approval" }).click();
    await expect(adminPage.getByText("Operation recorded.")).toBeVisible();
    await adminContext.close();

    await page.reload();
    await expect(page.getByText(/Settlement: Settled/)).toBeVisible();
    expect(psql(`select status from public.orders where id = '${orderId}'`)).toBe("refunded");
  });

  test("Return and restocking: stock unchanged until admin marks restocked, duplicate disposition rejected", async ({
    page,
    browser,
  }) => {
    const cust = await customer();
    const adm = await admin();
    const item = await product("Returnable Keyboard", "400.00", 6);

    await visitAs(page, "/cart", cust);
    const orderId = await createPendingOrderViaUi(page, item, "2");
    await page.goto(`/orders/${orderId}`);
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)/)).toBeVisible();
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");

    // Admin advances fulfilment to delivered
    const adminContext = await browser.newContext();
    const adminPage = await adminContext.newPage();
    await visitAs(adminPage, `/dashboard/orders/${orderId}`, adm);
    for (const label of ["Mark as Processing", "Mark as Shipped", "Mark as Delivered"]) {
      await adminPage.getByRole("button", { name: label }).click();
      await adminPage.getByRole("dialog").getByRole("button", { name: label }).click();
      await expect(adminPage.getByText(/Order status updated/)).toBeVisible();
    }

    // Customer requests return (> ₹500 total = ₹800 -> pending review)
    await page.reload();
    await page.getByRole("button", { name: "Request Return" }).click();
    await page.getByLabel(/Return reason/).fill("Keys stick on arrival");
    await page.getByRole("button", { name: "Confirm Request Return" }).click();
    await expect(page.getByText(/pending administrator review/i)).toBeVisible();
    // Stock MUST remain 4 before inspection
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");

    // Admin approves escalation, then marks restocked
    const escId = psql(`
      select e.id from public.escalations e
      join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id
      where d.order_id = '${orderId}'
    `);
    await adminPage.goto(`/dashboard/escalations/${escId}`);
    await adminPage.getByRole("button", { name: "Approve" }).click();
    await adminPage.getByRole("button", { name: "Confirm approval" }).click();
    await expect(adminPage.getByText("Operation recorded.")).toBeVisible();

    await adminPage.goto(`/dashboard/orders/${orderId}`);
    await adminPage.getByRole("button", { name: "Mark Restocked" }).click();
    await adminPage.getByRole("dialog").getByRole("button", { name: "Mark Restocked" }).click();
    await expect(adminPage.getByText(/Return marked restocked and inventory incremented once\./)).toBeVisible();
    await expect(adminPage.getByRole("button", { name: "Mark Restocked" })).toHaveCount(0);
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("6");
    await adminContext.close();

    await page.reload();
    await expect(page.getByText(/Inspection: Restocked/)).toBeVisible();
    await expect(page.getByText(/Settlement: Settled/)).toBeVisible();
  });

  test("Damaged return keeps stock unchanged and foreign customer is isolated", async ({
    page,
    browser,
  }) => {
    const cust = await customer();
    const otherCust = await customer();
    const adm = await admin();
    const item = await product("Damaged Return Lamp", "350.00", 5);

    await visitAs(page, "/cart", cust);
    const orderId = await createPendingOrderViaUi(page, item, "1");
    await page.goto(`/orders/${orderId}`);
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText(/Payment succeeded \(simulated\)/)).toBeVisible();
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");

    const adminContext = await browser.newContext();
    const adminPage = await adminContext.newPage();
    await visitAs(adminPage, `/dashboard/orders/${orderId}`, adm);
    for (const label of ["Mark as Processing", "Mark as Shipped", "Mark as Delivered"]) {
      await adminPage.getByRole("button", { name: label }).click();
      await adminPage.getByRole("dialog").getByRole("button", { name: label }).click();
      await expect(adminPage.getByText(/Order status updated/)).toBeVisible();
    }

    await page.reload();
    await page.getByRole("button", { name: "Request Return" }).click();
    await page.getByLabel(/Return reason/).fill("Shattered shade");
    await page.getByRole("button", { name: "Confirm Request Return" }).click();
    await expect(page.getByText(/settled/i)).toBeVisible();

    await adminPage.reload();
    await adminPage.getByRole("button", { name: "Mark Damaged / Discarded" }).click();
    await adminPage.getByRole("dialog").getByRole("button", { name: "Mark Damaged / Discarded" }).click();
    await expect(adminPage.getByText(/damaged \/ discarded with no inventory change/i)).toBeVisible();
    expect(psql(`select stock from public.products where id = '${item.id}'`)).toBe("4");
    await adminContext.close();

    // Foreign customer cannot view order
    const otherContext = await browser.newContext();
    const otherPage = await otherContext.newPage();
    await visitAs(otherPage, `/orders/${orderId}`, otherCust);
    await expect(otherPage.getByText(/404|could not be found|not found|unavailable/i).first()).toBeVisible();
    await otherContext.close();
  });
});
