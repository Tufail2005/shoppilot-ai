import { describe, expect, it } from "vitest";
import { isPriceChangedPayload, multiplyDecimalString } from "./cart";

describe("cart helpers", () => {
  it("multiplies decimal price strings without float rounding drift", () => {
    expect(multiplyDecimalString("19.99", 3)).toBe("59.97");
    expect(multiplyDecimalString("790.00", 3)).toBe("2370.00");
    expect(multiplyDecimalString("790", 1)).toBe("790.00");
    expect(multiplyDecimalString("0.10", 3)).toBe("0.30");
    expect(multiplyDecimalString("100", 2)).toBe("200.00");
  });

  it("identifies PRICE_CHANGED payloads", () => {
    expect(
      isPriceChangedPayload({
        code: "PRICE_CHANGED",
        message: "Updated",
        items: [],
        total: "10.00",
      }),
    ).toBe(true);
    expect(isPriceChangedPayload({ code: "INSUFFICIENT_STOCK" })).toBe(false);
    expect(isPriceChangedPayload(null)).toBe(false);
  });
});
