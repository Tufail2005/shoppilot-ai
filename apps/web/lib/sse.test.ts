import { describe, expect, it } from "vitest";

import { MAX_SSE_BUFFER_BYTES, SseParser, SseProtocolError } from "./sse";

const encoder = new TextEncoder();

function feed(parser: SseParser, text: string) {
  return [...parser.push(encoder.encode(text))];
}

describe("SseParser", () => {
  it("parses a complete event", () => {
    const parser = new SseParser();

    expect(feed(parser, 'event: status\ndata: {"stage":"x"}\n\n')).toEqual([
      { event: "status", data: '{"stage":"x"}' },
    ]);
  });

  it("accepts CRLF and bare CR line endings", () => {
    const parser = new SseParser();

    expect(
      feed(parser, 'event: status\r\ndata: {"a":1}\r\n\r\n'),
    ).toEqual([{ event: "status", data: '{"a":1}' }]);
    expect(feed(parser, "event: status\rdata: {}\r\r")).toEqual([
      { event: "status", data: "{}" },
    ]);
  });

  it("keeps a CRLF split across two chunks together", () => {
    const parser = new SseParser();

    // The split LF is not a blank line on its own.
    expect(feed(parser, 'event: done\r\ndata: {}\r')).toEqual([]);
    expect(feed(parser, "\n")).toEqual([]);
    expect(feed(parser, "\r")).toEqual([{ event: "done", data: "{}" }]);
    expect(feed(parser, "\n")).toEqual([]);
  });

  it("splits a multi-byte code point across chunks", () => {
    const parser = new SseParser();
    const bytes = encoder.encode('event: status\ndata: {"x":"héllo 👋"}\n\n');
    // Split inside the two-byte é.
    const split = bytes.indexOf(0xc3) + 1;

    expect([...parser.push(bytes.slice(0, split))]).toEqual([]);
    expect([...parser.push(bytes.slice(split))]).toEqual([
      { event: "status", data: '{"x":"héllo 👋"}' },
    ]);
  });

  it("returns several events from one chunk", () => {
    const parser = new SseParser();

    expect(
      feed(parser, "event: a\ndata: 1\n\nevent: b\ndata: 2\n\n"),
    ).toEqual([
      { event: "a", data: "1" },
      { event: "b", data: "2" },
    ]);
  });

  it("waits for the blank line before dispatching a partial event", () => {
    const parser = new SseParser();

    expect(feed(parser, "event: a\ndata: 1\n")).toEqual([]);
    expect(feed(parser, "\n")).toEqual([{ event: "a", data: "1" }]);
  });

  it("joins multi-line data and ignores comments", () => {
    const parser = new SseParser();

    expect(
      feed(parser, ": heartbeat\nevent: a\ndata: one\ndata: two\n\n"),
    ).toEqual([{ event: "a", data: "one\ntwo" }]);
  });

  it("defaults to the message event name", () => {
    const parser = new SseParser();

    expect(feed(parser, "data: x\n\n")).toEqual([
      { event: "message", data: "x" },
    ]);
  });

  it("never throws on malformed JSON", () => {
    const parser = new SseParser();

    expect(feed(parser, "event: a\ndata: {oops\n\n")).toEqual([
      { event: "a", data: "{oops" },
    ]);
  });

  it("passes unknown event names through for the consumer to drop", () => {
    const parser = new SseParser();

    expect(feed(parser, "event: surprise\ndata: {}\n\n")).toEqual([
      { event: "surprise", data: "{}" },
    ]);
  });

  it("throws when the buffer grows past the limit", () => {
    const parser = new SseParser(32);

    expect(() => feed(parser, "data: " + "a".repeat(64))).toThrow(
      SseProtocolError,
    );
  });

  it("bounds the whole raw frame across chunks, including split CRLF and multibyte data", () => {
    const parser = new SseParser(17);
    expect(feed(parser, "data: é\r")).toEqual([]);
    expect(feed(parser, "\ndata: ")).toEqual([]);
    expect(() => feed(parser, "é")).toThrow(SseProtocolError);
  });

  it("bounds non-data lines without counting bytes from other frames in the chunk", () => {
    const parser = new SseParser(8);
    expect(feed(parser, "data: a\n\ndata: b\n\n")).toEqual([
      { event: "message", data: "a" },
      { event: "message", data: "b" },
    ]);
    expect(feed(parser, ": a\n")).toEqual([]);
    expect(() => feed(parser, "id: b\n")).toThrow(SseProtocolError);
  });

  it("discards an unterminated event at EOF", () => {
    const parser = new SseParser();

    expect(feed(parser, 'event: done\ndata: {"x":1}')).toEqual([]);
    expect(parser.end()).toEqual([]);
    // A frame after the reset still parses normally.
    expect(feed(parser, "event: a\ndata: 1\n\n")).toEqual([
      { event: "a", data: "1" },
    ]);
  });

  it("has a sane default buffer bound", () => {
    expect(MAX_SSE_BUFFER_BYTES).toBeGreaterThan(64 * 1024);
  });
});
