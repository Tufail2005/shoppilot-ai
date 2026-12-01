import { describe, expect, it } from "vitest";
import { postLoginDestination, safeRedirect } from "./login-redirect";

describe("login redirect", () => {
  it("preserves a same-origin path and its query and fragment", () => {
    expect(safeRedirect("/chat?from=login#messages")).toBe("/chat?from=login#messages");
  });

  it("falls back for missing, repeated, or external targets", () => {
    for (const value of [
      undefined,
      ["/chat", "https://example.com"],
      "https://example.com",
      "//example.com",
      "/\\example.com",
      "/\t/example.com",
      "/chat/..//example.com",
    ]) {
      expect(safeRedirect(value)).toBe("/");
    }
  });

  it("rejects encoded separators and control characters", () => {
    for (const value of [
      "/%2f%2fexample.com",
      "/%2Fexample.com",
      "/%5cexample.com",
      "/%00",
      "/%0d%0aSet-Cookie:x",
    ]) {
      expect(safeRedirect(value)).toBe("/");
    }
  });

  it("keeps an ordinary path with a percent-encoded space", () => {
    expect(safeRedirect("/products?q=red%20shoe")).toBe("/products?q=red%20shoe");
  });
});

describe("post-login destination", () => {
  it("returns a verified administrator to a safe dashboard deep link", () => {
    expect(postLoginDestination("admin", "/dashboard/escalations?status=approved")).toBe("/dashboard/escalations?status=approved");
    expect(postLoginDestination("admin", "/dashboard-other")).toBe("/");
    expect(postLoginDestination("admin", "//dashboard/escalations")).toBe("/");
  });

  it("sends a verified customer to the requested path", () => {
    expect(postLoginDestination("customer", "/chat?x=1")).toBe("/chat?x=1");
  });

  it("sends every other role to the public home page", () => {
    for (const role of ["admin", "unknown", ""]) {
      expect(postLoginDestination(role, "/chat")).toBe("/");
    }
  });
});
