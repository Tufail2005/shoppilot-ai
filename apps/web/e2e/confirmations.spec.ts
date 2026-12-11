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

async function visit(page: Page, path: string, user: TestUser) {
  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await signIn(page, user);
  await expect(page).toHaveURL(new URL(path, page.url()).href);
}

async function sendChatPrompt(page: Page, text: string) {
  const input = page.locator("#chat-message");
  await input.fill(text);
  await page.getByRole("button", { name: "Send", exact: true }).click();
}

test.describe("AI Inline Confirmation Cards & Gate 4 E2E (T-26.7)", () => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");

  const users: TestUser[] = [];
  const productIds: string[] = [];

  async function customer() {
    const user = await createTestUser("customer");
    users.push(user);
    return user;
  }

  async function product(name: string, price: string, stock: number) {
    const created = await commerceFixture<{ id: string; sku: string; name: string; price: string; stock: number }>(
      "products",
      "POST",
      {
        sku: `CF267-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        name,
        description: "T-26.7 E2E product",
        price,
        stock,
        category: "Electronics",
      },
    );
    productIds.push(created.id);
    return created;
  }

  test.afterAll(async () => {
    for (const user of users) {
      psql(`delete from shoppilot_ticket.jobs where ticket_id in (select id from public.tickets where customer_id = '${user.id}')`);
      psql(`delete from public.audit_logs where actor_id = '${user.id}'`);
      psql(`delete from public.pending_confirmations where customer_id = '${user.id}'`);
      psql(`delete from public.order_cancellations where actor_id = '${user.id}'`);
      psql(`delete from public.returns where customer_id = '${user.id}'`);
      psql(`delete from public.escalations where refund_decision_id in (select id from shoppilot_ticket.refund_decisions where order_id in (select id from public.orders where customer_id = '${user.id}'))`);
      psql(`delete from shoppilot_ticket.refund_decisions where order_id in (select id from public.orders where customer_id = '${user.id}')`);
      psql(`delete from public.payments where customer_id = '${user.id}'`);
      psql(`delete from public.tickets where customer_id = '${user.id}'`);
      psql(`delete from public.orders where customer_id = '${user.id}'`);
      psql(`delete from public.conversations where user_id = '${user.id}'`);
      await deleteCommerceUser(user).catch(() => undefined);
    }
    for (const pid of productIds) {
      psql(`delete from public.products where id = '${pid}'`);
    }
  });

  test("AI purchase via confirmation card -> payment handoff -> reload rehydration", async ({ page }) => {
    const user = await customer();
    const prod = await product("Confirm Kettle", "450.00", 5);

    await visit(page, "/chat", user);
    await sendChatPrompt(page, `Buy product ${prod.id}`);

    const card = page.locator('[data-confirmation-operation="create_order"]').first();
    await expect(card).toBeVisible({ timeout: 15_000 });
    await expect(card).toHaveAttribute("data-confirmation-status", "pending");
    await expect(card).toContainText("Confirm Kettle");
    await expect(card).toContainText("INR 450.00");

    await card.getByTestId("confirmation-confirm-btn").click();
    await expect(card).toHaveAttribute("data-confirmation-status", "executed", { timeout: 15_000 });
    await expect(card.getByTestId("confirmation-receipt")).toContainText("Order created");

    const orderId = psql(`select id from public.orders where customer_id = '${user.id}' order by created_at desc limit 1`);
    expect(orderId).toMatch(/^[0-9a-f-]{36}$/);
    expect(psql(`select status from public.orders where id = '${orderId}'`)).toBe("pending");
    expect(psql(`select stock from public.products where id = '${prod.id}'`)).toBe("4");

    // Reload /chat and verify terminal card rehydrates without executable controls
    await page.reload();
    const reloadedCard = page.locator('[data-confirmation-operation="create_order"]').first();
    await expect(reloadedCard).toBeVisible({ timeout: 15_000 });
    await expect(reloadedCard).toHaveAttribute("data-confirmation-status", "executed");
    await expect(reloadedCard.getByTestId("confirmation-confirm-btn")).toHaveCount(0);

    // Follow payment link and complete simulated payment
    await reloadedCard.getByRole("link", { name: "Complete Payment" }).click();
    await expect(page).toHaveURL(new RegExp(`/orders/${orderId}$`));
    await page.getByRole("button", { name: "Pay Now (Simulated)" }).click();
    await expect(page.getByText("Confirmed")).toBeVisible({ timeout: 15_000 });
    expect(psql(`select status from public.orders where id = '${orderId}'`)).toBe("confirmed");
  });

  test("AI cancellation, return, ticket creation, duplicate prevention, and negative card lifecycles", async ({ page }) => {
    const user = await customer();
    const cheapProd = await product("Cheap Mug", "300.00", 10);
    const expensiveProd = await product("Expensive Espresso", "900.00", 10);

    await visit(page, "/chat", user);

    // Generic "Yes" without pending confirmation -> clarifies, 0 mutations
    await sendChatPrompt(page, "Yes");
    await expect(page.getByText(/clarify/i).first()).toBeVisible({ timeout: 15_000 });

    // Create 3 orders via AI or service:
    // 1) Unpaid pending order -> cancel via card (and test explicit Cancel button first!)
    await sendChatPrompt(page, `Buy product ${cheapProd.id}`);
    const orderCard = page.locator('[data-confirmation-operation="create_order"]').last();
    await expect(orderCard).toBeVisible({ timeout: 15_000 });
    await orderCard.getByTestId("confirmation-confirm-btn").click();
    await expect(orderCard).toHaveAttribute("data-confirmation-status", "executed", { timeout: 15_000 });
    const unpaidOrderId = psql(`select id from public.orders where customer_id = '${user.id}' order by created_at desc limit 1`);

    // Propose cancel, then click Cancel button on the card
    await sendChatPrompt(page, `Cancel order ${unpaidOrderId} because Ordered by mistake`);
    const cancelCard1 = page.locator('[data-confirmation-operation="cancel_order"]').last();
    await expect(cancelCard1).toBeVisible({ timeout: 15_000 });
    await cancelCard1.getByTestId("confirmation-cancel-btn").click();
    await expect(cancelCard1).toHaveAttribute("data-confirmation-status", "cancelled", { timeout: 15_000 });
    expect(psql(`select status from public.orders where id = '${unpaidOrderId}'`)).toBe("pending");

    // Propose cancel again and confirm -> cancelled
    await sendChatPrompt(page, `Cancel order ${unpaidOrderId} because Ordered by mistake`);
    const cancelCard2 = page.locator('[data-confirmation-operation="cancel_order"]').last();
    await expect(cancelCard2).toBeVisible({ timeout: 15_000 });
    await cancelCard2.getByTestId("confirmation-confirm-btn").click();
    await expect(cancelCard2).toHaveAttribute("data-confirmation-status", "executed", { timeout: 15_000 });
    expect(psql(`select status from public.orders where id = '${unpaidOrderId}'`)).toBe("cancelled");

    // 2) Delivered order -> AI return initiation via card
    await sendChatPrompt(page, `Buy product ${expensiveProd.id}`);
    const orderCardExp = page.locator('[data-confirmation-operation="create_order"]').last();
    await expect(orderCardExp).toBeVisible({ timeout: 15_000 });
    await orderCardExp.getByTestId("confirmation-confirm-btn").click();
    await expect(orderCardExp).toHaveAttribute("data-confirmation-status", "executed", { timeout: 15_000 });
    const deliveredOrderId = psql(`select id from public.orders where customer_id = '${user.id}' order by created_at desc limit 1`);

    psql(`insert into public.payments (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) values ('${deliveredOrderId}', '${user.id}', 900.00, 'INR', 'succeeded', gen_random_uuid(), decode(repeat('01', 32), 'hex'))`);
    psql(`update public.orders set status = 'confirmed' where id = '${deliveredOrderId}'`);
    psql(`update public.orders set status = 'processing' where id = '${deliveredOrderId}'`);
    psql(`update public.orders set status = 'shipped' where id = '${deliveredOrderId}'`);
    psql(`update public.orders set status = 'delivered' where id = '${deliveredOrderId}'`);
    psql(`insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) values ('${user.id}', 'admin', 'order.fulfilment_updated', 'public.orders', jsonb_build_object('order_id', '${deliveredOrderId}', 'new_status', 'delivered'))`);

    await sendChatPrompt(page, `Return order ${deliveredOrderId} because Item defective`);
    const returnCard = page.locator('[data-confirmation-operation="initiate_return"]').last();
    await expect(returnCard).toBeVisible({ timeout: 15_000 });
    await returnCard.getByTestId("confirmation-confirm-btn").click();
    await expect(returnCard).toHaveAttribute("data-confirmation-status", "executed", { timeout: 15_000 });
    await expect(returnCard.getByTestId("confirmation-receipt")).toContainText("awaiting administrator approval");
    expect(psql(`select inventory_disposition from public.returns where order_id = '${deliveredOrderId}'`)).toBe("pending_inspection");
    expect(psql(`select stock from public.products where id = '${expensiveProd.id}'`)).toBe("9");

    // 3) AI ticket creation + duplicate prevention
    await sendChatPrompt(page, `My order ${deliveredOrderId} arrived damaged`);
    const ticketCard = page.locator('[data-confirmation-operation="create_ticket"]').last();
    await expect(ticketCard).toBeVisible({ timeout: 15_000 });
    await ticketCard.getByTestId("confirmation-confirm-btn").click();
    await expect(ticketCard).toHaveAttribute("data-confirmation-status", "executed", { timeout: 15_000 });
    await expect(ticketCard.getByTestId("confirmation-receipt")).toContainText("Ticket created");
    expect(psql(`select count(*) from public.tickets where customer_id = '${user.id}' and order_id = '${deliveredOrderId}'`)).toBe("1");
    expect(psql(`select assigned_to_type from public.tickets where customer_id = '${user.id}' and order_id = '${deliveredOrderId}'`)).toBe("ai");

    // Duplicate request for same order & issue -> prevented!
    await sendChatPrompt(page, `My order ${deliveredOrderId} arrived damaged`);
    await expect(page.getByText(/open support ticket already exists/i).last()).toBeVisible({ timeout: 15_000 });
    expect(psql(`select count(*) from public.tickets where customer_id = '${user.id}' and order_id = '${deliveredOrderId}'`)).toBe("1");
  });
});
