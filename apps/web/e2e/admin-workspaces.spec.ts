import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { AUTH_COOKIE_NAME, createTestUser, deleteTestUser, disposableCommerceStack, PUBLIC_SUPABASE_URL, signIn } from "./support";

const fixture = JSON.parse(process.env.E2E_WORKSPACES_FIXTURE ?? "null") as {
  document: string;
  title: string;
} | null;

function documentRow(page: Page, title: string) {
  return page.getByRole("row").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
}

test.skip(!fixture || !disposableCommerceStack(), "Requires the disposable workspaces browser fixture");

test("a late exact-ID reconciliation cannot replace a newer server snapshot", async ({ page }) => {
  const admin = await createTestUser("admin");
  const delayed = Promise.withResolvers<void>();
  const captured = Promise.withResolvers<void>();
  const api = process.env.NEXT_PUBLIC_API_URL!;
  try {
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    await expect(page.getByRole("heading", { name: fixture!.title })).toBeVisible();
    const cookie = (await page.context().cookies()).find(({ name }) => name === AUTH_COOKIE_NAME)!;
    const { access_token } = JSON.parse(Buffer.from(cookie.value.slice("base64-".length), "base64url").toString());
    await page.route(`**/admin/documents?**id=${fixture!.document}`, async (route) => {
      const response = await route.fetch();
      captured.resolve();
      await delayed.promise;
      await route.fulfill({ response });
    });
    await page.getByRole("button", { name: "Make public" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Make public" }).click();
    await captured.promise;

    const updated = await page.request.patch(`${api}/admin/documents/${fixture!.document}`, {
      headers: { Authorization: `Bearer ${access_token}` },
      data: { visibility: "internal" },
    });
    expect(updated.status()).toBe(200);
    const snapshot = page.locator("time").first();
    const previous = await snapshot.getAttribute("datetime");
    await page.getByRole("button", { name: "Refresh", exact: true }).click();
    await expect(snapshot).not.toHaveAttribute("datetime", previous!);
    delayed.resolve();
    await expect(page.getByText(/list changed while this action was being checked/)).toBeVisible();
    const row = documentRow(page, fixture!.title);
    await expect(row.locator('[data-status="internal"]')).toBeVisible();
    await expect(row.locator('[data-status="public"]')).toHaveCount(0);
  } finally {
    delayed.resolve();
    await deleteTestUser(admin);
  }
});

test("refresh replaces lifecycle state on the same document ID", async ({ page }) => {
  const admin = await createTestUser("admin");
  const { document, title } = fixture!;
  if (!/^[0-9a-f-]{36}$/.test(document)) throw new Error("Invalid disposable document fixture");
  function setStatus(status: "ready" | "failed") {
    const failure = status === "failed" ? "'text_extraction', 'private fixture failure'" : "null, null";
    execFileSync("docker", ["exec", `supabase_db_${process.env.E2E_DISPOSABLE_STACK}`,
      "psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres", "-c",
      `update public.documents set (status, failure_stage, failure_message) = ('${status}', ${failure}) where id='${document}'`],
    { timeout: 10_000 });
  }
  try {
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    const row = documentRow(page, title);
    await expect(row.locator('[data-status="ready"]')).toBeVisible();
    setStatus("failed");
    await page.getByRole("button", { name: "Refresh", exact: true }).click();
    await expect(row.locator('[data-status="failed"]')).toBeVisible();
    await expect(row).not.toContainText("private fixture failure");
  } finally {
    setStatus("ready");
    await deleteTestUser(admin);
  }
});

test("an old account's delayed document result is discarded on account switch", async ({ page }) => {
  const admin = await createTestUser("admin");
  const customer = await createTestUser("customer");
  const release = Promise.withResolvers<void>();
  const received = Promise.withResolvers<void>();
  const finished = Promise.withResolvers<void>();
  let token: string | undefined;
  try {
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    await expect(page.getByRole("heading", { name: fixture!.title })).toBeVisible();
    const cookie = (await page.context().cookies()).find(({ name }) => name === AUTH_COOKIE_NAME)!;
    token = JSON.parse(Buffer.from(cookie.value.slice("base64-".length), "base64url").toString()).access_token;
    await page.route(`**/admin/documents?**id=${fixture!.document}`, async (route) => {
      const response = await route.fetch();
      received.resolve();
      await release.promise;
      // Navigation may have cancelled the original browser request.
      await route.fulfill({ response }).catch(() => {});
      finished.resolve();
    });
    await page.getByRole("button", { name: "Make public" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Make public" }).click();
    await received.promise;
    const otherTab = await page.context().newPage();
    await otherTab.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(otherTab, customer);
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    release.resolve();
    await finished.promise;
    await expect(page.getByRole("heading", { name: fixture!.title })).toHaveCount(0);
    await expect(page.getByText(/Observed: the document/)).toHaveCount(0);
  } finally {
    release.resolve();
    if (token) {
      const response = await page.request.patch(`${process.env.NEXT_PUBLIC_API_URL}/admin/documents/${fixture!.document}`, {
        headers: { Authorization: `Bearer ${token}` }, data: { visibility: "internal" },
      });
      expect(response.status()).toBe(200);
    }
    await deleteTestUser(customer);
    await deleteTestUser(admin);
  }
});

test("revocation during an open document confirmation denies the actual mutation", async ({ page }) => {
  const admin = await createTestUser("admin");
  try {
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    await page.getByRole("button", { name: "Make public" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm public visibility" });
    await expect(dialog).toBeVisible();
    const key = process.env.E2E_SERVICE_ROLE_KEY!;
    const demotion = await page.request.patch(`${PUBLIC_SUPABASE_URL}/rest/v1/profiles?id=eq.${admin.id}`, {
      data: { role: "customer" }, headers: { apikey: key, Authorization: `Bearer ${key}` },
    });
    expect(demotion.ok()).toBeTruthy();
    const refusal = page.waitForResponse((response) => response.url().endsWith(`/admin/documents/${fixture!.document}`)
      && response.request().method() === "PATCH");
    await dialog.getByRole("button", { name: "Make public" }).click();
    expect((await refusal).status()).toBe(403);
    await expect(page.getByRole("heading", { name: "Administrator accounts only" })).toBeVisible();
    await expect(dialog).toHaveCount(0);
    await expect(page.getByRole("heading", { name: fixture!.title })).toHaveCount(0);
  } finally {
    await deleteTestUser(admin);
  }
});

test("lists, filters and reconciles document actions against observed state", async ({ page }) => {
  const admin = await createTestUser("admin");
  try {
    await page.setViewportSize({ width: 360, height: 780 });
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    await expect(page.getByRole("heading", { name: "Knowledge base" })).toBeVisible();
    await expect(page.getByRole("heading", { name: fixture!.title })).toBeVisible();
    await expect(page.getByText(/Database snapshot:/)).toBeVisible();

    const filters = page.getByRole("form", { name: "Document filters" });
    await filters.getByLabel("Status").selectOption("ready");
    await filters.getByLabel("Visibility").selectOption("internal");
    await filters.getByRole("button", { name: "Apply filters" }).click();
    await expect(page).toHaveURL(/status=ready/);
    await expect(page).toHaveURL(/visibility=internal/);
    await expect(page.getByRole("heading", { name: fixture!.title })).toBeVisible();

    const makePublic = page.getByRole("button", { name: "Make public" });
    await makePublic.click();
    const publicDialog = page.getByRole("dialog", { name: "Confirm public visibility" });
    await expect(publicDialog.getByRole("heading", { name: "Confirm public visibility" })).toBeVisible();
    await expect(publicDialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(publicDialog).toHaveCount(0);
    await expect(makePublic).toBeFocused();
    await makePublic.click();
    await publicDialog.getByRole("button", { name: "Make public" }).click();
    await expect(page.getByText("Observed: the document is now public.")).toBeVisible();
    await expect(documentRow(page, fixture!.title).locator('[data-status="public"]')).toBeVisible();

    await page.getByRole("button", { name: "Make internal" }).click();
    await expect(page.getByText("Observed: the document is now internal.")).toBeVisible();
    await expect(documentRow(page, fixture!.title).locator('[data-status="internal"]')).toBeVisible();

    await page.getByRole("button", { name: "Delete" }).click();
    const deleteDialog = page.getByRole("dialog");
    await expect(deleteDialog.getByRole("heading", { name: "Confirm deletion" })).toBeVisible();
    await deleteDialog.getByRole("button", { name: "Delete document" }).click();
    await expect(page.getByText(/Deleted\. The database record and chunks are gone/)).toBeVisible();
    await expect(page.getByText("This document is no longer in the list.")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);

    const openNavigation = () => page.getByRole("button", { name: "Open navigation" }).click();
    await openNavigation();
    const nav = page.getByRole("navigation", { name: "Administrator workspace" });
    await nav.getByRole("link", { name: "AI operations" }).click();
    await expect(page.getByRole("heading", { name: "AI operations" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Queue" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Generation budget" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Embedding budget" })).toBeVisible();
    await expect(page.getByText(/Worker health: unknown/)).toBeVisible();
    await expect(page.getByRole("heading", { name: "Serving-process metrics" })).toBeVisible();
    await expect(page.getByText(/Process snapshot:/)).toBeVisible();
    await openNavigation();
    await expect(nav.getByRole("link", { name: "AI operations" })).toHaveAttribute("aria-current", "page");
    await page.keyboard.press("Escape");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  } finally {
    await deleteTestUser(admin);
  }
});

test("uploads a real PDF to Ready and deletes its exact record", async ({ page }) => {
  const admin = await createTestUser("admin");
  const pdf = process.env.E2E_WORKSPACES_PDF!;
  const title = pdf.split(/[\\/]/).at(-1)!.replace(/\.pdf$/, "");
  try {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    await page.locator('input[type="file"]').setInputFiles(pdf);
    await page.getByRole("button", { name: "Upload internal document" }).click();
    await expect(page.getByText(/Ingestion completed and the document is ready/)).toBeVisible();
    const row = documentRow(page, title);
    await expect(row.locator('[data-status="ready"]')).toBeVisible();
    await expect(row.locator('[data-status="internal"]')).toBeVisible();
    await row.getByRole("button", { name: "Delete", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Delete document" }).click();
    await expect(page.getByText(/Deleted\. The database record and chunks are gone/)).toBeVisible();
    await expect(row).toHaveCount(0);
  } finally {
    await deleteTestUser(admin);
  }
});

test("reports a failed upload once without retrying it", async ({ page }) => {
  const admin = await createTestUser("admin");
  const title = `e2e-workspaces-${Date.now()}`;
  try {
    await page.goto("/login?redirectTo=/dashboard/knowledge-base");
    await signIn(page, admin);
    await page.locator('input[type="file"]').setInputFiles({
      name: `${title}.pdf`,
      mimeType: "application/pdf",
      buffer: Buffer.from("%PDF-1.4\nthis is not a readable pdf body"),
    });
    await page.getByRole("button", { name: "Upload internal document" }).click();
    await expect(page.getByRole("main").getByRole("alert"))
      .toContainText("The document was saved but ingestion failed");
    await expect(page.getByRole("main").getByRole("alert"))
      .toContainText("This upload was not retried.");
    await expect(page.getByRole("heading", { name: title })).toBeVisible();
  } finally {
    await deleteTestUser(admin);
  }
});
