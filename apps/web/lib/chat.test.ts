import { describe, expect, it, vi } from "vitest";

import {
  chatReducer,
  initialChatState,
  parseChatEvent,
  parseMessage,
  streamChat,
  type ChatEvent,
  type ChatMessage,
  type ChatState,
} from "./chat";
import { MAX_SSE_BUFFER_BYTES } from "./sse";

function message(overrides: Partial<ChatMessage> = {}): ChatMessage {
  return {
    id: "m1",
    role: "assistant",
    content: "hello",
    citations: [],
    created_at: "2026-11-28T00:00:00Z",
    feedback_rating: null,
    client_message_id: null,
    reply_to_message_id: null,
    ...overrides,
  };
}

function event(name: string, data: string) {
  return parseChatEvent({ event: name, data });
}

describe("streamChat", () => {
  const options = {
    token: "test-token",
    conversationId: "c1",
    clientMessageId: "u1",
    message: "Hello",
  };

  it("cancels the response body when a frame exceeds the parser limit", async () => {
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array(MAX_SSE_BUFFER_BYTES + 1).fill(65));
      },
      cancel,
    });
    const stream = streamChat({ ...options, fetchImpl: async () => new Response(body) });

    await expect(stream.next()).rejects.toThrow();
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });

  it("propagates a caller abort and releases an open reader", async () => {
    const abort = new AbortController();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(
          'event: status\ndata: {"stage":"generating"}\n\n',
        ));
        abort.signal.addEventListener("abort", () => controller.error(abort.signal.reason), {
          once: true,
        });
      },
    });
    const fetchImpl: typeof fetch = async (_url, init) => {
      expect(init?.signal).toBe(abort.signal);
      return new Response(body);
    };
    const stream = streamChat({ ...options, fetchImpl, signal: abort.signal });

    expect((await stream.next()).value).toEqual({ type: "status", stage: "generating" });
    abort.abort();
    await expect(stream.next()).rejects.toMatchObject({ name: "AbortError" });
    expect(body.locked).toBe(false);
  });
});

describe("parseChatEvent", () => {
  it("parses every documented event", () => {
    expect(
      event(
        "conversation",
        JSON.stringify({
          id: "c1",
          title: "t",
          created_at: "a",
          updated_at: "b",
        }),
      ),
    ).toEqual({
      type: "conversation",
      conversation: { id: "c1", title: "t", created_at: "a", updated_at: "b" },
    });

    expect(
      event(
        "status",
        JSON.stringify({ stage: "generating" }),
      ),
    ).toEqual({ type: "status", stage: "generating" });

    expect(
      event(
        "done",
        JSON.stringify({
          conversation_id: "c1",
          user_message_id: "u1",
          assistant_message_id: "a1",
        }),
      ),
    ).toEqual({
      type: "done",
      conversation_id: "c1",
      user_message_id: "u1",
      assistant_message_id: "a1",
    });

    expect(
      event("error", JSON.stringify({ code: "x", message: "y" })),
    ).toEqual({ type: "error", code: "x", message: "y" });
  });

  it("rejects malformed JSON and unknown events", () => {
    expect(event("status", "{oops")).toBeNull();
    expect(event("status", "null")).toBeNull();
    expect(event("surprise", "{}")).toBeNull();
  });

  it("rejects a user frame carrying an assistant message", () => {
    const assistant = message({ role: "assistant" });

    expect(
      event("user_message", JSON.stringify(assistant)),
    ).toBeNull();
    expect(
      event(
        "assistant_message",
        JSON.stringify(message({ role: "user" })),
      ),
    ).toBeNull();
  });

  it("rejects an invalid feedback rating instead of coercing it", () => {
    expect(
      event(
        "assistant_message",
        JSON.stringify(message({ feedback_rating: 2 as never })),
      ),
    ).toBeNull();
  });

  it("rejects a done frame with a missing id", () => {
    expect(
      event(
        "done",
        JSON.stringify({ conversation_id: "c1", user_message_id: "u1" }),
      ),
    ).toBeNull();
  });
});

describe("parseMessage", () => {
  it("drops corrupt citations but keeps the message", () => {
    const parsed = parseMessage({
      ...message(),
      citations: [{ number: 1 }, "junk"],
    });

    expect(parsed?.citations).toEqual([]);
  });

  it("rejects an unknown role", () => {
    expect(parseMessage({ ...message(), role: "system" })).toBeNull();
  });
});

function start(conversationId = "c1", requestId = "r1"): ChatState {
  return chatReducer(initialChatState, {
    type: "start",
    requestId,
    conversationId,
    optimistic: message({
      id: `optimistic:u1`,
      role: "user",
      content: "hi",
      client_message_id: "u1",
      optimistic: true,
    }),
  });
}

function apply(state: ChatState, events: ChatEvent[], requestId = "r1") {
  return events.reduce(
    (current, item) =>
      chatReducer(current, { type: "event", requestId, event: item }),
    state,
  );
}

describe("chatReducer", () => {
  it("shows the optimistic message immediately", () => {
    const state = start();

    expect(state.messages).toHaveLength(1);
    expect(state.messages[0].optimistic).toBe(true);
    expect(state.status).toBe("sending");
  });

  it("ignores a second start while a request is active", () => {
    const state = start();
    const second = chatReducer(state, {
      type: "start",
      requestId: "r2",
      conversationId: "c2",
      optimistic: message({ id: "optimistic:u2", client_message_id: "u2" }),
    });

    expect(second).toBe(state);
  });

  it("accepts a new send after the previous one finished", () => {
    const done = apply(start(), [
      {
        type: "done",
        conversation_id: "c1",
        user_message_id: "u1",
        assistant_message_id: "a1",
      },
    ]);

    const next = chatReducer(done, {
      type: "start",
      requestId: "r2",
      conversationId: "c1",
      optimistic: message({
        id: "optimistic:u2",
        role: "user",
        content: "again",
        client_message_id: "u2",
        optimistic: true,
      }),
    });

    expect(next.activeRequestId).toBe("r2");
    expect(next.status).toBe("sending");
    expect(next.terminal).toBe(false);
    expect(next.messages.map((item) => item.id)).toEqual([
      "optimistic:u1",
      "optimistic:u2",
    ]);
  });

  it("reconciles the optimistic message with the server row", () => {
    const state = apply(start(), [
      {
        type: "user_message",
        message: message({
          id: "u1",
          role: "user",
          client_message_id: "u1",
        }),
      },
    ]);

    expect(state.messages).toHaveLength(1);
    expect(state.messages[0].id).toBe("u1");
    expect(state.messages[0].optimistic).toBeUndefined();
  });

  it("drops late events from an older request in the same conversation", () => {
    const state = start("c1", "r2");

    const stale = chatReducer(state, {
      type: "event",
      requestId: "r1",
      event: {
        type: "assistant_message",
        message: message({ id: "a-old" }),
      },
    });

    expect(stale).toBe(state);
  });

  it("ignores stale events after switching away, back, or clearing the account", () => {
    const away = chatReducer(start("c1", "r1"), { type: "reset" });
    const back = start("c1", "r2");
    const signedOut = chatReducer(back, { type: "reset" });
    const staleEvent = {
      type: "event",
      requestId: "r1",
      event: { type: "assistant_message", message: message({ id: "old-answer" }) },
    } as const;

    for (const state of [away, back, signedOut]) {
      expect(chatReducer(state, staleEvent)).toBe(state);
    }
  });

  it("retries an interrupted send without duplicating its committed user message", () => {
    const started = start();
    const user = message({ id: "u1", role: "user", client_message_id: "u1" });
    const committed = apply(started, [{ type: "user_message", message: user }]);
    const interrupted = chatReducer(committed, { type: "eof", requestId: "r1" });
    const retried = chatReducer(interrupted, {
      type: "start",
      requestId: "r2",
      conversationId: "c1",
      optimistic: started.messages[0],
    });

    expect(retried.activeRequestId).toBe("r2");
    expect(retried.messages).toEqual([user]);
  });

  it("reports EOF without a terminal event as interrupted, not success", () => {
    const state = chatReducer(start(), { type: "eof", requestId: "r1" });

    expect(state.status).toBe("interrupted");
    expect(state.terminal).toBe(true);
    expect(state.error).toMatch(/before the answer completed/);
  });

  it("treats a duplicated terminal event as a no-op", () => {
    const done = apply(start(), [
      {
        type: "done",
        conversation_id: "c1",
        user_message_id: "u1",
        assistant_message_id: "a1",
      },
    ]);

    expect(done.status).toBe("done");

    const again = chatReducer(done, {
      type: "event",
      requestId: "r1",
      event: {
        type: "done",
        conversation_id: "c1",
        user_message_id: "u1",
        assistant_message_id: "a1",
      },
    });

    expect(again).toBe(done);

    const afterEof = chatReducer(done, { type: "eof", requestId: "r1" });
    expect(afterEof).toBe(done);
  });

  it("ignores a failure that arrives after success", () => {
    const done = apply(start(), [
      {
        type: "done",
        conversation_id: "c1",
        user_message_id: "u1",
        assistant_message_id: "a1",
      },
    ]);

    const failed = chatReducer(done, {
      type: "fail",
      requestId: "r1",
      message: "late",
    });

    expect(failed).toBe(done);
  });

  it("does not duplicate messages when history reloads", () => {
    const state = apply(start(), [
      {
        type: "user_message",
        message: message({
          id: "u1",
          role: "user",
          client_message_id: "u1",
        }),
      },
      {
        type: "assistant_message",
        message: message({ id: "a1", reply_to_message_id: "u1" }),
      },
    ]);

    const reloaded = chatReducer(state, {
      type: "history",
      conversationId: "c1",
      messages: [
        message({ id: "u1", role: "user", client_message_id: "u1" }),
        message({ id: "a1", reply_to_message_id: "u1" }),
      ],
      append: false,
    });

    expect(reloaded.messages.map((item) => item.id)).toEqual(["u1", "a1"]);
  });

  it("prepends older history without duplicating the newest page", () => {
    const state = chatReducer(start(), {
      type: "history",
      conversationId: "c1",
      messages: [
        message({ id: "u2", role: "user", client_message_id: "u2" }),
        message({ id: "a2", reply_to_message_id: "u2" }),
      ],
      append: false,
    });

    const older = chatReducer(state, {
      type: "history",
      conversationId: "c1",
      messages: [
        message({ id: "u1", role: "user", client_message_id: "u1" }),
        message({ id: "a1", reply_to_message_id: "u1" }),
      ],
      append: true,
    });

    expect(older.messages.map((item) => item.id)).toEqual([
      "u1",
      "a1",
      "u2",
      "a2",
    ]);
  });

  it("keeps an unconfirmed optimistic message when history arrives", () => {
    const state = start();

    const reloaded = chatReducer(state, {
      type: "history",
      conversationId: "c1",
      messages: [message({ id: "a0", role: "assistant" })],
      append: false,
    });

    expect(reloaded.messages.map((item) => item.id)).toEqual([
      "a0",
      "optimistic:u1",
    ]);
  });

  it("updates a rating in place", () => {
    const state = apply(start(), [
      { type: "assistant_message", message: message({ id: "a1" }) },
    ]);

    const rated = chatReducer(state, {
      type: "feedback",
      messageId: "a1",
      rating: -1,
    });

    expect(
      rated.messages.find((item) => item.id === "a1")?.feedback_rating,
    ).toBe(-1);
  });

  it("clears all customer state on reset", () => {
    expect(chatReducer(start(), { type: "reset" })).toEqual(initialChatState);
  });
});
