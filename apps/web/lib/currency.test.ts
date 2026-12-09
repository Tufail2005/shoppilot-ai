import { describe, expect, it } from "vitest";
import { formatInr, formatMoney } from "./currency";

describe("currency formatting", () => {
  it("formats whole-rupee INR values in en-IN without trailing decimals", () => {
    expect(formatInr("790")).toBe("₹790");
    expect(formatInr("790.00")).toBe("₹790");
    expect(formatInr("1490.00")).toBe("₹1,490");
    expect(formatInr("2370.00")).toBe("₹2,370");
    expect(formatInr("23700.00")).toBe("₹23,700");
  });

  it("preserves two decimal places when fractional paise exist", () => {
    expect(formatInr("199.90")).toBe("₹199.90");
    expect(formatInr("59.97")).toBe("₹59.97");
    expect(formatInr("0.50")).toBe("₹0.50");
  });

  it("preserves explicit non-INR currency labels for historical USD records", () => {
    expect(formatMoney("19.99", "USD")).toBe("USD 19.99");
    expect(formatMoney("50.00", "USD")).toBe("USD 50.00");
  });
});
