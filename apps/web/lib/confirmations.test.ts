import { describe, expect, it, vi } from "vitest";
import {
  fetchConfirmations,
  parseChatEvent,
  parseConfirmationCard,
  streamChat,
  type ConfirmationCard,
} from "./chat";

const BASE_CARD: ConfirmationCard = {
  id: "11111111-1111-4111-8111-111111111111",
  conversation_id: "22222222-2222-4222-8222-222222222222",
  user_message_id: "33333333-3333-4333-8333-333333333333",
  response_message_id: null,
  operation_type: "create_order",
  target_resource_id: null,
  status: "pending",
  expires_at: "2026-12-11T14:20:00Z",
  consumed_at: null,
  created_at: "2026-12-11T14:10:00Z",
  db_now: "2026-12-11T14:11:00Z",
  parameters: { items: [{ product_id: "44444444-4444-4444-8444-444444444444", quantity: 1 }] },
  display_details: {
    product_name: "Quiet Kettle",
    product_sku: "QK-100",
    quantity: 1,
    unit_price: "499.00",
    currency: "INR",
    total: "499.00",
  },
  receipt: null,
  outcome: "pending",
};

describe("T-26.7 confirmation cards client contract", () => {
  it("parses valid confirmation card and rejects malformed payloads", () => {
    expect(parseConfirmationCard(BASE_CARD)).toEqual(BASE_CARD);
    expect(parseConfirmationCard({ ...BASE_CARD, operation_type: "simulate_payment" })).toBeNull();
    expect(parseConfirmationCard({ ...BASE_CARD, status: "unknown" })).toBeNull();
    expect(parseConfirmationCard(null)).toBeNull();
  });

  it("parses SSE confirmation events", () => {
    const parsed = parseChatEvent({
      event: "confirmation",
      data: JSON.stringify(BASE_CARD),
    });
    expect(parsed).toEqual({ type: "confirmation", confirmation: BASE_CARD });
  });

  it("fetches and parses conversation confirmation cards", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ items: [BASE_CARD] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    const cards = await fetchConfirmations("tok-123", BASE_CARD.conversation_id, fetchMock);
    expect(cards).toHaveLength(1);
    expect(cards[0].id).toBe(BASE_CARD.id);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining(`/conversations/${BASE_CARD.conversation_id}/confirmations`),
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("sends explicit ConfirmationActionPayload and yields confirmation event from streamChat", async () => {
    const executedCard: ConfirmationCard = {
      ...BASE_CARD,
      status: "executed",
      response_message_id: "55555555-5555-4555-8555-555555555555",
      consumed_at: "2026-12-11T14:12:00Z",
      receipt: {
        order_id: "66666666-6666-4666-8666-666666666666",
        status: "pending",
        total: "499.00",
        currency: "INR",
      },
      outcome: "executed",
    };

    const sseBody = [
      `event: conversation\ndata: ${JSON.stringify({ id: BASE_CARD.conversation_id, title: "Chat", created_at: "2026-12-11T14:00:00Z", updated_at: "2026-12-11T14:12:00Z" })}\n\n`,
      `event: user_message\ndata: ${JSON.stringify({ id: "55555555-5555-4555-8555-555555555555", role: "user", content: "Confirm", citations: [], created_at: "2026-12-11T14:12:00Z", feedback_rating: null, client_message_id: "77777777-7777-4777-8777-777777777777", reply_to_message_id: null })}\n\n`,
      `event: assistant_message\ndata: ${JSON.stringify({ id: "88888888-8888-4888-8888-888888888888", role: "assistant", content: "Order created!", citations: [], created_at: "2026-12-11T14:12:01Z", feedback_rating: null, client_message_id: null, reply_to_message_id: "55555555-5555-4555-8555-555555555555" })}\n\n`,
      `event: confirmation\ndata: ${JSON.stringify(executedCard)}\n\n`,
      `event: done\ndata: ${JSON.stringify({ conversation_id: BASE_CARD.conversation_id, user_message_id: "55555555-5555-4555-8555-555555555555", assistant_message_id: "88888888-8888-4888-8888-888888888888" })}\n\n`,
    ].join("");

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(sseBody));
          controller.close();
        },
      }), { status: 200 }),
    );

    const events = [];
    for await (const ev of streamChat({
      token: "tok",
      conversationId: BASE_CARD.conversation_id,
      clientMessageId: "77777777-7777-4777-8777-777777777777",
      message: "Confirm",
      confirmation: {
        confirmation_id: BASE_CARD.id,
        decision: "confirm",
        operation_type: "create_order",
        target_resource_id: null,
        parameters: BASE_CARD.parameters,
      },
      fetchImpl: fetchMock,
    })) {
      events.push(ev);
    }

    const bodySent = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(bodySent.confirmation.confirmation_id).toBe(BASE_CARD.id);
    expect(bodySent.confirmation.decision).toBe("confirm");
    expect(events.some((e) => e.type === "confirmation" && e.confirmation.status === "executed")).toBe(true);
  });
});
