import { describe, expect, it } from "vitest";

import { shouldSubmitOnComposerKeyDown } from "./composer-keys";

describe("shouldSubmitOnComposerKeyDown (MA-07)", () => {
  it("submits on plain Enter with non-empty text when ready", () => {
    expect(
      shouldSubmitOnComposerKeyDown({
        key: "Enter",
        shiftKey: false,
        isComposing: false,
        keyCode: 13,
        draft: "What is the return policy?",
        canSubmit: true,
      }),
    ).toBe(true);
  });

  it("does not submit on Shift+Enter", () => {
    expect(
      shouldSubmitOnComposerKeyDown({
        key: "Enter",
        shiftKey: true,
        isComposing: false,
        keyCode: 13,
        draft: "Line 1",
        canSubmit: true,
      }),
    ).toBe(false);
  });

  it("does not submit empty or whitespace-only messages", () => {
    expect(
      shouldSubmitOnComposerKeyDown({
        key: "Enter",
        shiftKey: false,
        isComposing: false,
        draft: "   \n\t  ",
        canSubmit: true,
      }),
    ).toBe(false);
  });

  it("does not submit during IME composition", () => {
    expect(
      shouldSubmitOnComposerKeyDown({
        key: "Enter",
        shiftKey: false,
        isComposing: true,
        draft: "こんにちは",
        canSubmit: true,
      }),
    ).toBe(false);
    expect(
      shouldSubmitOnComposerKeyDown({
        key: "Enter",
        shiftKey: false,
        isComposing: false,
        keyCode: 229,
        draft: "こんにちは",
        canSubmit: true,
      }),
    ).toBe(false);
  });

  it("respects loading/streaming/disabled controls", () => {
    expect(
      shouldSubmitOnComposerKeyDown({
        key: "Enter",
        shiftKey: false,
        isComposing: false,
        draft: "Hello",
        canSubmit: false,
      }),
    ).toBe(false);
  });
});
