import { describe, expect, it, vi } from "vitest";

import {
  ChatTimeoutError,
  chatReducer,
  initialChatState,
  isRetryableHttpStatus,
  isRetryableSseCode,
  parseChatEvent,
  parseMessage,
  reconcileInterruptedSend,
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

const conversation = { id: "c1", title: null, created_at: "a", updated_at: "b" };
const user = message({ id: "u1", role: "user", content: "hi", client_message_id: "key" });
const answer = message({ id: "a1", reply_to_message_id: "u1", feedback_rating: 1 });
const doneEvent = {
  type: "done",
  conversation_id: "c1",
  user_message_id: "u1",
  assistant_message_id: "a1",
} as const;
const commitEvents = [
  { type: "conversation", conversation },
  { type: "user_message", message: user },
  { type: "assistant_message", message: answer },
  doneEvent,
] satisfies ChatEvent[];

function frame(name: string, value: unknown) {
  return `event: ${name}\ndata: ${JSON.stringify(value)}\n\n`;
}

describe("streamChat", () => {
  const options = {
    token: "test-token",
    conversationId: "c1",
    clientMessageId: "key",
    message: "hi",
  };
  const prepared = frame("conversation", conversation) + frame("user_message", user);
  const delivered = frame("assistant_message", answer);
  const completed = frame("done", doneEvent);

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
          prepared + frame("status", { stage: "generating" }),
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

    expect((await stream.next()).value).toEqual(commitEvents[0]);
    expect((await stream.next()).value).toEqual(commitEvents[1]);
    expect((await stream.next()).value).toEqual({ type: "status", stage: "generating" });
    abort.abort();
    await expect(stream.next()).rejects.toMatchObject({ name: "AbortError" });
    expect(body.locked).toBe(false);
  });

  it("ignores malformed, unrelated, out-of-order and duplicate frames, then stops at a linked done", async () => {
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(
          frame("conversation", { ...conversation, id: "foreign" }) +
          frame("user_message", user) + delivered + completed +
          frame("conversation", conversation) +
          frame("user_message", { ...user, client_message_id: "other-key" }) +
          frame("user_message", { ...user, content: "other content" }) +
          "event: user_message\ndata: {bad\n\n" +
          frame("user_message", user) +
          prepared +
          frame("assistant_message", { ...answer, reply_to_message_id: "other-user" }) +
          completed +
          delivered + frame("assistant_message", { ...answer, content: "conflicting duplicate" }) +
          frame("done", { ...doneEvent, conversation_id: "wrong" }) +
          frame("done", { ...doneEvent, user_message_id: "wrong" }) +
          frame("done", { ...doneEvent, assistant_message_id: "wrong" }) +
          completed +
          frame("error", { code: "late", message: "late error" }) +
          "x".repeat(MAX_SSE_BUFFER_BYTES + 1),
        ));
      },
      cancel,
    });
    const received = [];
    for await (const item of streamChat({ ...options, fetchImpl: async () => new Response(body) })) {
      received.push(item);
    }
    expect(received).toEqual(commitEvents);
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });

  it.each([
    ["before any delivery", "", ["optimistic:key"]],
    ["after the user commit", prepared, ["u1"]],
    ["after the assistant commit", prepared + delivered, ["u1", "a1"]],
  ])("interruption %s reconciles on manual same-key retry", async (_label, prefix, partialIds) => {
    const started = start();
    const fetchImpl = vi.fn()
      .mockImplementationOnce(async () => new Response(prefix + completed.trimEnd()))
      .mockImplementationOnce(async () => new Response(prepared + delivered + completed));
    let state = started;
    for await (const item of streamChat({ ...options, fetchImpl })) {
      state = apply(state, [item]);
    }
    state = chatReducer(state, { type: "eof", requestId: "r1" });
    expect(state.status).toBe("interrupted");
    expect(state.messages.map(({ id }) => id)).toEqual(partialIds);

    state = chatReducer(state, {
      type: "start",
      requestId: "r2",
      conversationId: options.conversationId,
      optimistic: started.messages[0],
    });
    for await (const item of streamChat({ ...options, fetchImpl })) {
      state = apply(state, [item], "r2");
    }
    expect(state.status).toBe("done");
    expect(state.messages).toEqual([user, answer]);
    expect(fetchImpl.mock.calls[1]).toEqual(fetchImpl.mock.calls[0]);
    expect(JSON.parse(fetchImpl.mock.calls[1][1].body)).toEqual({
      client_message_id: "key",
      message: "hi",
    });
  });

  it("preserves a durable user row when persistence fails and ignores later frames", async () => {
    const error = { code: "persistence_failed", message: "Could not save the answer." };
    const fetchImpl = async () => new Response(prepared + frame("error", error) + delivered + completed);
    let state = start();
    for await (const item of streamChat({ ...options, fetchImpl })) {
      state = apply(state, [item]);
    }
    expect(state.status).toBe("error");
    expect(state.error).toBe(error.message);
    expect(state.messages).toEqual([user]);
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
      id: "optimistic:key",
      role: "user",
      content: "hi",
      client_message_id: "key",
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
    const done = apply(start(), commitEvents);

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
      "u1",
      "a1",
      "optimistic:u2",
    ]);
  });

  it("reconciles the optimistic message with the server row", () => {
    const state = apply(start(), [
      {
        type: "user_message",
        message: user,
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
      expect(chatReducer(state, { type: "eof", requestId: "r1" })).toBe(state);
      expect(chatReducer(state, { type: "fail", requestId: "r1", message: "late" })).toBe(state);
    }
  });

  it("ignores history for a different active conversation", () => {
    const state = start("c2");
    expect(chatReducer(state, {
      type: "history", conversationId: "c1", messages: [user, answer], append: false,
    })).toBe(state);
  });

  it("retries an interrupted send without duplicating its committed user message", () => {
    const started = start();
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
    const done = apply(start(), commitEvents);

    expect(done.status).toBe("done");

    const again = chatReducer(done, {
      type: "event",
      requestId: "r1",
      event: doneEvent,
    });

    expect(again).toBe(done);

    const afterEof = chatReducer(done, { type: "eof", requestId: "r1" });
    expect(afterEof).toBe(done);
  });

  it("ignores a failure that arrives after success", () => {
    const done = apply(start(), commitEvents);

    const failed = chatReducer(done, {
      type: "fail",
      requestId: "r1",
      message: "late",
    });

    expect(failed).toBe(done);
  });

  it("does not duplicate messages when history reloads", () => {
    const state = apply(start(), commitEvents);

    const reloaded = chatReducer(state, {
      type: "history",
      conversationId: "c1",
      messages: [user, answer],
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
        user,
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
      "optimistic:key",
    ]);
  });

  it("updates a rating in place", () => {
    const state = apply(start(), commitEvents);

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

  it("transitions to terminal cancelled state and tracks affected message", () => {
    const started = chatReducer(initialChatState, {
      type: "start",
      requestId: "r1",
      conversationId: "c1",
      optimistic: message({
        id: "opt:1",
        role: "user",
        client_message_id: "cm-1",
        optimistic: true,
      }),
    });

    const cancelled = chatReducer(started, { type: "cancel", requestId: "r1" });
    expect(cancelled.status).toBe("cancelled");
    expect(cancelled.terminal).toBe(true);
    expect(cancelled.errorRetryable).toBe(true);
    expect(cancelled.errorCode).toBe("cancelled");
    expect(cancelled.failedClientMessageId).toBe("cm-1");
  });

  it("distinguishes retryable SSE/HTTP errors from non-retryable errors", () => {
    const started = chatReducer(initialChatState, {
      type: "start",
      requestId: "r1",
      conversationId: "c1",
      optimistic: message({
        id: "opt:1",
        role: "user",
        client_message_id: "cm-2",
        optimistic: true,
      }),
    });

    const timeoutErr = chatReducer(started, {
      type: "event",
      requestId: "r1",
      event: { type: "error", code: "generation_timeout", message: "The request exceeded its time limit" },
    });
    expect(timeoutErr.status).toBe("error");
    expect(timeoutErr.terminal).toBe(true);
    expect(timeoutErr.errorRetryable).toBe(true);
    expect(timeoutErr.errorCode).toBe("generation_timeout");
    expect(timeoutErr.failedClientMessageId).toBe("cm-2");

    const forbiddenErr = chatReducer(started, {
      type: "fail",
      requestId: "r1",
      message: "Insufficient permissions",
      code: "http_403",
      retryable: false,
    });
    expect(forbiddenErr.status).toBe("error");
    expect(forbiddenErr.terminal).toBe(true);
    expect(forbiddenErr.errorRetryable).toBe(false);
    expect(forbiddenErr.errorCode).toBe("http_403");
    expect(forbiddenErr.failedClientMessageId).toBe("cm-2");

    expect(isRetryableSseCode("generation_timeout")).toBe(true);
    expect(isRetryableSseCode("generation_unavailable")).toBe(true);
    expect(isRetryableSseCode("unknown_fatal")).toBe(false);
    expect(isRetryableHttpStatus(503)).toBe(true);
    expect(isRetryableHttpStatus(429)).toBe(true);
    expect(isRetryableHttpStatus(403)).toBe(false);
    expect(isRetryableHttpStatus(422)).toBe(false);
  });

  it("throws ChatTimeoutError when streamChat exceeds timeoutMs", async () => {
    const fetchImpl: typeof fetch = () => new Promise(() => {});

    await expect(async () => {
      const iter = streamChat({
        token: "t",
        conversationId: "c1",
        clientMessageId: "k1",
        message: "hello",
        timeoutMs: 15,
        fetchImpl,
      });
      await iter.next();
    }).rejects.toBeInstanceOf(ChatTimeoutError);
  });
});

describe("interrupted stream reconciliation", () => {
  function interruptedState(): ChatState {
    const started = chatReducer(initialChatState, {
      type: "start",
      requestId: "r1",
      conversationId: "c1",
      optimistic: message({
        id: "opt:key",
        role: "user",
        content: "What is the return policy?",
        client_message_id: "key",
        optimistic: true,
      }),
    });
    const streamed = chatReducer(started, {
      type: "event",
      requestId: "r1",
      event: { type: "user_message", message: user },
    });
    return chatReducer(streamed, { type: "eof", requestId: "r1" });
  }

  it("recovers an interrupted request when the matching persisted reply is loaded", () => {
    const interrupted = interruptedState();
    expect(interrupted.status).toBe("interrupted");
    expect(interrupted.terminal).toBe(true);

    const withHistory = chatReducer(interrupted, {
      type: "history",
      conversationId: "c1",
      messages: [user, answer],
      append: false,
    });
    const reconciled = chatReducer(withHistory, {
      type: "reconcile",
      requestId: "r1",
      conversationId: "c1",
      clientMessageId: "key",
      userMessageId: "u1",
      assistantMessageId: "a1",
    });

    expect(reconciled.status).toBe("done");
    expect(reconciled.terminal).toBe(true);
    expect(reconciled.error).toBeNull();
    expect(reconciled.errorCode).toBeNull();
    expect(reconciled.errorRetryable).toBe(false);
    expect(reconciled.failedClientMessageId).toBeNull();
    expect(reconciled.messages).toEqual([user, answer]);
  });

  it("rejects reconciliation with mismatched request, conversation, or unrelated assistant message", () => {
    const interrupted = chatReducer(interruptedState(), {
      type: "history",
      conversationId: "c1",
      messages: [user, answer, message({ id: "a2", reply_to_message_id: "other-user" })],
      append: false,
    });

    expect(
      chatReducer(interrupted, {
        type: "reconcile",
        requestId: "r-other",
        conversationId: "c1",
        clientMessageId: "key",
        userMessageId: "u1",
        assistantMessageId: "a1",
      }),
    ).toBe(interrupted);

    expect(
      chatReducer(interrupted, {
        type: "reconcile",
        requestId: "r1",
        conversationId: "c-other",
        clientMessageId: "key",
        userMessageId: "u1",
        assistantMessageId: "a1",
      }),
    ).toBe(interrupted);

    expect(
      chatReducer(interrupted, {
        type: "reconcile",
        requestId: "r1",
        conversationId: "c1",
        clientMessageId: "key",
        userMessageId: "u1",
        assistantMessageId: "a2",
      }),
    ).toBe(interrupted);
  });

  it("rejects reconciliation after a newer request supersedes the interrupted request", () => {
    const interrupted = interruptedState();
    const newer = chatReducer(interrupted, {
      type: "start",
      requestId: "r2",
      conversationId: "c1",
      optimistic: message({
        id: "opt:key-2",
        role: "user",
        content: "follow up",
        client_message_id: "key-2",
        optimistic: true,
      }),
    });

    const result = chatReducer(newer, {
      type: "reconcile",
      requestId: "r1",
      conversationId: "c1",
      clientMessageId: "key",
      userMessageId: "u1",
      assistantMessageId: "a1",
    });

    expect(result).toBe(newer);
    expect(result.status).toBe("sending");
    expect(result.activeRequestId).toBe("r2");
  });

  it("keeps ordinary late SSE events blocked and duplicate reconciliation idempotent", () => {
    const withHistory = chatReducer(interruptedState(), {
      type: "history",
      conversationId: "c1",
      messages: [user, answer],
      append: false,
    });
    const reconciled = chatReducer(withHistory, {
      type: "reconcile",
      requestId: "r1",
      conversationId: "c1",
      clientMessageId: "key",
      userMessageId: "u1",
      assistantMessageId: "a1",
    });

    expect(
      chatReducer(reconciled, {
        type: "event",
        requestId: "r1",
        event: { type: "error", code: "generation_timeout", message: "late error" },
      }),
    ).toBe(reconciled);

    expect(
      chatReducer(reconciled, {
        type: "reconcile",
        requestId: "r1",
        conversationId: "c1",
        clientMessageId: "key",
        userMessageId: "u1",
        assistantMessageId: "a1",
      }),
    ).toBe(reconciled);
  });

  it("orchestrates persisted recovery, missing-reply fallback, GET failure, and conversation switch", async () => {
    const actions: unknown[] = [];
    const reconciled = await reconcileInterruptedSend({
      token: "t",
      conversationId: "c1",
      requestId: "r1",
      clientMessageId: "key",
      userMessageId: "opt:key",
      shouldReconcile: true,
      pageSize: 50,
      fetchMessages: async () => ({ items: [user, answer] }),
      isCurrent: () => true,
      dispatch: (a) => actions.push(a),
    });
    expect(reconciled).toBe("reconciled");
    expect(actions).toEqual([
      { type: "history", conversationId: "c1", messages: [user, answer], append: false },
      {
        type: "reconcile",
        requestId: "r1",
        conversationId: "c1",
        clientMessageId: "key",
        userMessageId: "u1",
        assistantMessageId: "a1",
      },
    ]);

    const retryActions: unknown[] = [];
    const missingReply = await reconcileInterruptedSend({
      token: "t",
      conversationId: "c1",
      requestId: "r1",
      clientMessageId: "key",
      userMessageId: "opt:key",
      shouldReconcile: true,
      pageSize: 50,
      fetchMessages: async () => ({ items: [user] }),
      isCurrent: () => true,
      dispatch: (a) => retryActions.push(a),
    });
    expect(missingReply).toBe("retry");
    expect(retryActions).toHaveLength(1);

    const failActions: unknown[] = [];
    const fetchFailed = await reconcileInterruptedSend({
      token: "t",
      conversationId: "c1",
      requestId: "r1",
      clientMessageId: "key",
      userMessageId: "opt:key",
      shouldReconcile: true,
      pageSize: 50,
      fetchMessages: async () => {
        throw new Error("network");
      },
      isCurrent: () => true,
      dispatch: (a) => failActions.push(a),
    });
    expect(fetchFailed).toBe("retry");
    expect(failActions).toHaveLength(0);

    const switchedActions: unknown[] = [];
    const switched = await reconcileInterruptedSend({
      token: "t",
      conversationId: "c1",
      requestId: "r1",
      clientMessageId: "key",
      userMessageId: "opt:key",
      shouldReconcile: true,
      pageSize: 50,
      fetchMessages: async () => ({ items: [user, answer] }),
      isCurrent: () => false,
      dispatch: (a) => switchedActions.push(a),
    });
    expect(switched).toBe("aborted");
    expect(switchedActions).toHaveLength(0);
  });

  it("includes order_id in streamChat payload only when orderId is provided (MA-01)", async () => {
    const bodies: Array<Record<string, unknown>> = [];
    const fakeFetch = (async (_input: RequestInfo | URL, init?: RequestInit) => {
      bodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      return new Response('event: done\ndata: {}\n\n', {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      });
    }) as typeof fetch;

    for await (const event of streamChat({
      token: "tok",
      conversationId: "00000000-0000-4000-8000-000000000001",
      clientMessageId: "00000000-0000-4000-8000-000000000002",
      message: "What is its status?",
      orderId: "e0489cb8-1801-4214-8590-34a2484a1a87",
      fetchImpl: fakeFetch,
    })) {
      void event;
    }

    for await (const event of streamChat({
      token: "tok",
      conversationId: "00000000-0000-4000-8000-000000000001",
      clientMessageId: "00000000-0000-4000-8000-000000000003",
      message: "What is its status?",
      orderId: null,
      fetchImpl: fakeFetch,
    })) {
      void event;
    }

    expect(bodies[0].order_id).toBe("e0489cb8-1801-4214-8590-34a2484a1a87");
    expect("order_id" in bodies[1]).toBe(false);
  });
});
