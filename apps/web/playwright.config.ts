import { defineConfig, devices } from "@playwright/test";

/**
 * Browser acceptance for the running local stack.
 *
 * Requires the Next.js app (:3000), FastAPI (:8000) and the Supabase
 * Docker stack (:54321). Uses the installed Chrome build, so no browser
 * download is needed.
 */
export default defineConfig({
  testDir: "./e2e",
  timeout: 120_000,
  expect: { timeout: 15_000 },
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:3000",
    channel: process.env.E2E_CHANNEL || "chrome",
    trace: "off",
    video: "off",
  },
  projects: [{ name: "chrome", use: { ...devices["Desktop Chrome"] } }],
});
