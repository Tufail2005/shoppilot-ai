import { expect, test } from "@playwright/test";

const sections = [
  ["How it works", "workflow"],
  ["Architecture", "architecture"],
] as const;

test("catalog navigation lands on products and each restored home section", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 960 });
  await page.goto("/");
  const productsLink = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Products", exact: true });
  await expect(productsLink).toHaveAttribute("href", "/products");
  await productsLink.click();
  await expect(page).toHaveURL(/\/products$/);
  await expect(page.getByRole("heading", { name: "Products", level: 1 })).toBeVisible();

  for (const [label, id] of sections) {
    await page.goto("/products");
    const link = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: label, exact: true });
    await expect(link).toHaveAttribute("href", `/#${id}`);
    await link.click();
    await expect(page).toHaveURL(new RegExp(`/#${id}$`));
    await expect(page.locator(`#${id}`).getByRole("heading").first()).toBeInViewport();
  }
});

for (const [width, height] of [[1440, 960], [390, 844]]) {
  test(`public pages and account forms work at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.goto("/");
    await expect(page.getByRole("heading", { level: 1 })).toContainText("resolution.");
    const preview = page.getByRole("img", { name: /illustrative dashboard preview/i });
    await expect(preview).toBeVisible();
    await expect(preview.locator("[inert]")).toBeAttached();
    await expect(page.getByRole("button", { name: "Track Order" })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    await page.getByRole("link", { name: "See how it works" }).click();
    await expect(page).toHaveURL(/\/#workflow$/);

    await page.locator("#product").getByRole("link", { name: "Get started" }).click();
    await expect(page).toHaveURL(/\/signup$/);
    await expect(page.getByRole("heading", { name: "Create your account", level: 1 })).toBeVisible();
    const password = page.getByLabel("Password", { exact: true });
    await expect(password).toHaveAttribute("minlength", "6");
    await expect(password).toHaveAttribute("type", "password");
    await password.pressSequentially("short");
    expect(await password.evaluate((input: HTMLInputElement) => input.validity.tooShort)).toBe(true);
    await page.getByRole("button", { name: "Show password" }).click();
    await expect(password).toHaveAttribute("type", "text");
    await page.getByRole("button", { name: "Hide password" }).click();
    await expect(password).toHaveAttribute("type", "password");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);

    await page.getByRole("link", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByRole("heading", { name: "Welcome back", level: 1 })).toBeVisible();
    await expect(page.getByRole("button", { name: "Sign in" })).toBeEnabled();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    await page.getByRole("link", { name: "Back to home" }).click();
    await expect(page).toHaveURL(/\/$/);
  });
}

test("public keyboard focus stays visible and reduced-motion visitors get a static landing page", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.goto("/");
  await expect(page.getByRole("link", { name: "See how it works" })).toHaveCSS("transition-duration", "0s");
  await expect(page.locator("footer .animate-ping")).toHaveCSS("animation-name", "none");
  await page.goto("/login");
  const email = page.getByLabel("Email");
  await email.focus();
  await page.keyboard.press("Tab");
  const password = page.getByLabel("Password", { exact: true });
  await expect(password).toBeFocused();
  await expect(password).toHaveCSS("outline-style", "solid");
  await expect(password).toHaveCSS("outline-width", "2px");
});
