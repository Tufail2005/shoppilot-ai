import { describe, expect, it } from "vitest";
import { decisionActions, escalationFilters, escalationQueueHref } from "./admin-escalations";
import { normalizeReviewReason, prepareAdminAttempt, validAdminMessage, validReviewReason } from "./admin-support";

describe("administrator contracts", () => {
  it("keeps only closed filters and bounded page offsets", () => {
    expect(escalationQueueHref(escalationFilters({ status: "approved", type: "refund_decision", offset: "20" })))
      .toBe("/dashboard/escalations?status=approved&type=refund_decision&offset=20");
    expect(escalationFilters({ status: ["pending", "approved"], type: "unknown", offset: "100020" }))
      .toEqual({ status: "pending", type: undefined, offset: 0 });
  });

  it("only offers the server's actionable set", () => {
    expect(decisionActions({ state: "actionable", actions: ["reject"], financial_execution_available: false })).toEqual(["reject"]);
    for (const state of ["stale", "invalid", "terminal", "legacy"] as const) {
      expect(decisionActions({ state, actions: ["approve"], financial_execution_available: true })).toEqual([]);
    }
  });

  it("uses Unicode code points for reasons and UTF-8 bytes for messages", () => {
    expect(normalizeReviewReason(" \n three  \t words \r")).toBe("three words");
    expect(validReviewReason("🙂".repeat(500))).toBe(true);
    expect(validReviewReason("🙂".repeat(501))).toBe(false);
    expect(validReviewReason("ab\0c")).toBe(false);
    expect(validAdminMessage(" ".concat("🙂".repeat(800), " "))).toBe(true);
    expect(validAdminMessage("🙂".repeat(801))).toBe(false);
    expect(validAdminMessage("\ud800")).toBe(false);
  });

  it("freezes the endpoint, key and exact payload independently of editable state", () => {
    const fields = { expected_state: "first", content: "original" };
    const attempt = prepareAdminAttempt("/admin/tickets/t/messages", fields, "key");
    fields.expected_state = "changed";
    fields.content = "different";
    expect(attempt).toEqual({
      path: "/admin/tickets/t/messages",
      key: "key",
      body: '{"expected_state":"first","content":"original","client_request_id":"key"}',
    });
    expect(Object.isFrozen(attempt)).toBe(true);
  });
});
