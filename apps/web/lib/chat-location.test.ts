import { expect, it } from "vitest";
import { chatHref, chatLocation } from "./chat-location";

const order = "12345678-1234-1234-1234-123456789abc";
const product = "22345678-1234-1234-1234-123456789abc";
const conversation = "02345678-1234-1234-1234-123456789abc";

it("keeps the order, product, and conversation as independently validated lookup inputs", () => {
  expect(chatHref(order, conversation)).toBe(`/chat?order=${order}&c=${conversation}`);
  expect(chatHref(null, conversation)).toBe(`/chat?c=${conversation}`);
  expect(chatHref(null, null, product)).toBe(`/chat?product=${product}`);
  expect(chatHref(order, conversation, product)).toBe(`/chat?order=${order}&product=${product}&c=${conversation}`);
  expect(chatLocation({ order: [order], product, c: conversation })).toEqual({
    order: null, product, conversation, requestedOrder: true, requestedProduct: true, requestedConversation: true,
  });
});
