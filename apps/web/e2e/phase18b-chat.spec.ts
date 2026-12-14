import { expect, test } from "@playwright/test";
import { createTestUser, deleteTestUser, disposableCommerceStack, signIn } from "./support";

test("an interrupted chat replays the same send and keeps one durable turn", async ({ page }) => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");
  const shopper = await createTestUser("customer");
  try {
    await page.goto("/chat");
    await signIn(page, shopper);
    await expect(page.getByRole("heading", { name: "Support chat" })).toBeVisible();
    await page.getByRole("button", { name: "New conversation", exact: true }).click();

    const attempts: { conversation: string; body: { message: string; client_message_id: string } }[] = [];
    await page.route("**/conversations/*/messages", async (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.continue();
      const conversation = new URL(request.url()).pathname.split("/").at(-2)!;
      const body = request.postDataJSON() as typeof attempts[number]["body"];
      attempts.push({ conversation, body });
      if (attempts.length > 1) return route.continue();
      // Complete the real request so the answer is committed, then drop only
      // the terminal frame before delivering the response to the browser.
      const response = await route.fetch({ maxRetries: 0 });
      expect(response.status()).toBe(200);
      const frames = await response.text();
      const terminal = frames.lastIndexOf("event: done");
      expect(terminal).toBeGreaterThan(0);
      await route.fulfill({
        contentType: "text/event-stream",
        headers: { "Access-Control-Allow-Origin": new URL(page.url()).origin },
        body: frames.slice(0, terminal),
      });
    });

    const question = "What is the return policy?";
    await page.getByRole("textbox", { name: "Message", exact: true }).fill(question);
    await page.getByRole("button", { name: "Send", exact: true }).click();
    const retry = page.getByRole("button", { name: "Retry", exact: true });
    await expect(retry).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`/chat\\?c=${attempts[0].conversation}$`));
    const answer = page.getByRole("button", { name: "Helpful answer", exact: true });
    await expect(answer).toHaveCount(1);
    await answer.click();
    await expect(answer).toHaveAttribute("aria-pressed", "true");
    await retry.click();

    await expect(page.getByText("Answer complete.", { exact: true })).toBeVisible();
    await expect(retry).toHaveCount(0);
    await expect(page.getByRole("article").getByText(question, { exact: true })).toHaveCount(1);
    await expect(answer).toHaveAttribute("aria-pressed", "true");
    expect(attempts).toHaveLength(1);
    await page.reload();
    await expect(page.getByRole("article")).toHaveCount(2);
    await expect(answer).toHaveAttribute("aria-pressed", "true");
  } finally {
    await deleteTestUser(shopper);
  }
});

test("J12 provider failure shows bounded error without fabricated answer and recovers on normal query", async ({ page }) => {
  test.skip(!disposableCommerceStack(), "Run through the disposable browser runner.");
  const shopper = await createTestUser("customer");
  try {
    await page.goto("/chat");
    await signIn(page, shopper);
    await expect(page.getByRole("heading", { name: "Support chat" })).toBeVisible();
    await page.getByRole("button", { name: "New conversation", exact: true }).click();

    await page.getByRole("textbox", { name: "Message", exact: true }).fill("Simulate provider failure");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Helpful answer", exact: true })).toHaveCount(0);

    await page.getByRole("textbox", { name: "Message", exact: true }).fill("What is the return policy?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await expect(page.getByText("Answer complete.", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Helpful answer", exact: true })).toHaveCount(1);
  } finally {
    await deleteTestUser(shopper);
  }
});
