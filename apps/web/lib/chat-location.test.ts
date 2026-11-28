import { expect, it } from "vitest";
import { chatHref, chatLocation } from "./chat-location";

const order = "12345678-1234-1234-1234-123456789abc";
const conversation = "02345678-1234-1234-1234-123456789abc";

it("keeps the order and conversation as independently validated lookup inputs", () => {
  expect(chatHref(order, conversation)).toBe(`/chat?order=${order}&c=${conversation}`);
  expect(chatHref(null, conversation)).toBe(`/chat?c=${conversation}`);
  expect(chatLocation({ order: [order], c: conversation })).toEqual({
    order: null, conversation, requestedOrder: true, requestedConversation: true,
  });
});
