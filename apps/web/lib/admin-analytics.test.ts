import { describe, expect, it } from "vitest";
import { analyticsPreset } from "./admin-analytics";

describe("completed UTC reporting presets", () => {
  it.each(["1d", "7d", "30d"])("restores %s from the URL", (preset) => {
    expect(analyticsPreset(preset)).toBe(preset);
  });

  it("defaults missing, obsolete, or ambiguous selections to 30 days", () => {
    for (const range of [undefined, "90d", "custom", ["1d", "7d"]]) {
      expect(analyticsPreset(range)).toBe("30d");
    }
  });
});
