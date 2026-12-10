import { expect, test, type Page } from "@playwright/test";
import { commerceFixture, createTestUser, deleteCommerceUser, disposableCommerceStack, signIn, type TestUser } from "./support";

test.describe("Shopping cart and customer order creation on the disposable stack", () => {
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
        sku: `E2E-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        name,
        description: "E2E test product",
        price,
        stock,
        category: "Clothing",
      },
    );
    productIds.push(created.id);
    return created;
  }

  async function visitAsCustomer(page: Page, path: string, user: TestUser) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
    await signIn(page, user);
    await expect(page).toHaveURL(new URL(path, page.url()).href);
  }

  test.afterEach(async () => {
    for (const user of users.splice(0)) await deleteCommerceUser(user);
    for (const id of productIds.splice(0)) await commerceFixture("products", "DELETE", `id=eq.${id}`);
  });

  test("product detail -> cart -> order confirmation -> order detail -> AI support & ticket", async ({ page }) => {
    const user = await customer();
    const itemA = await product("E2E Merino Sweater", "59.50", 4);
    const itemB = await product("E2E Leather Gloves", "24.00", 3);

    await visitAsCustomer(page, "/cart", user);
    await expect(page.getByText("Your cart is empty")).toBeVisible();

    // Add itemA from product detail
    await page.goto(`/products/${itemA.id}`);
    await expect(page.getByText("4 in stock")).toBeVisible();
    await page.getByLabel("Quantity", { exact: true }).fill("2");
    await page.getByRole("button", { name: "Add to Cart" }).click();
    await expect(page.getByText(/Added 2 items to cart/)).toBeVisible();

    // Direct Buy Now on itemB preserves itemA in cart
    await page.goto(`/products/${itemB.id}`);
    await page.getByRole("button", { name: "Buy Now" }).click();
    await expect(page.getByRole("heading", { name: /Order summary/ })).toBeVisible();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);
    await expect(page.getByText(itemB.name)).toBeVisible();

    // Navigate to cart, verify itemA is still there after reload, update qty, and Buy Now
    await page.goto("/cart");
    await page.reload();
    await expect(page.getByText(itemA.name)).toBeVisible();
    await page.getByRole("button", { name: `Increase quantity for ${itemA.name}` }).click();
    await expect(page.getByLabel(`Quantity for ${itemA.name}`, { exact: true })).toHaveText("3");
    await page.getByRole("button", { name: "Buy Now" }).click();
    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page.getByRole("heading", { name: "Order created" })).toBeVisible();
    await page.getByRole("link", { name: "View order details" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);

    const orderUrl = page.url();
    const orderId = orderUrl.split("/").pop()!;

    // Verify Ask AI about this order link and Create a support ticket link
    await expect(page.getByRole("link", { name: "Ask AI about this order" })).toHaveAttribute(
      "href",
      `/chat?order=${orderId}`,
    );
    await page.getByRole("link", { name: "Create a support ticket" }).click();
    await expect(page).toHaveURL(`/tickets/new?order=${orderId}`);
  });

  test("quantity-based INR pricing updates on product detail, Buy Now confirmation, and order detail", async ({ page }) => {
    const user = await customer();
    const item = await product("E2E INR Jacket", "790.00", 5);

    await visitAsCustomer(page, "/cart", user);
    await page.goto(`/products/${item.id}`);
    await expect(page.getByText("₹790").first()).toBeVisible();
    await expect(page.getByTestId("selected-subtotal")).toHaveText("Subtotal (1 unit): ₹790");

    await page.getByRole("button", { name: "Increase quantity" }).click();
    await page.getByRole("button", { name: "Increase quantity" }).click();
    await expect(page.getByLabel("Quantity", { exact: true })).toHaveValue("3");
    await expect(page.getByTestId("selected-subtotal")).toHaveText("Subtotal (3 units): ₹2,370");

    await page.getByRole("button", { name: "Buy Now" }).click();
    await expect(page.getByRole("heading", { name: /Order summary/ })).toBeVisible();
    await expect(page.getByText(/Unit price: ₹790 · Qty: 3/)).toBeVisible();
    await expect(page.getByText("Total order amount: ₹2,370")).toBeVisible();

    await page.getByRole("button", { name: "Confirm order" }).click();
    await expect(page).toHaveURL(/\/orders\/[a-f0-9-]+$/);
    await expect(page.getByText("Quantity: 3")).toBeVisible();
    await expect(page.getByText("Purchase price: ₹790")).toBeVisible();
    await expect(page.getByText("Line total: ₹2,370")).toBeVisible();
    await expect(page.getByText("Order total: ₹2,370")).toBeVisible();
  });
});
