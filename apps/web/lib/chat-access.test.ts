import { describe, expect, it } from "vitest";
import { chatAccessFailure } from "./chat-access";

describe("chat access failure mapping", () => {
  it("treats only a rejected credential as signed out", () => {
    expect(chatAccessFailure(401)).toBe("login");
  });

  it("treats a forbidden account as denied", () => {
    expect(chatAccessFailure(403)).toBe("denied");
  });

  it("never treats a backend failure as a signed-out session", () => {
    for (const status of [0, 429, 500, 502, 503]) {
      expect(chatAccessFailure(status)).toBe("unavailable");
    }
  });
});
