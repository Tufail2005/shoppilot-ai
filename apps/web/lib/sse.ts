/**
 * Incremental Server-Sent Events parser for the Phase 7 chat stream.
 *
 * Designed for hostile/partial transport: chunks may split a UTF-8
 * code point, a CRLF pair, a JSON payload, or contain several events at
 * once. The parser never throws for malformed JSON (that is the
 * consumer's job) and bounds its buffer so a broken server cannot grow
 * browser memory without limit.
 */

export type SseEvent = {
  event: string;
  data: string;
};

export class SseProtocolError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "SseProtocolError";
  }
}

export const MAX_SSE_BUFFER_BYTES = 256 * 1024;

export class SseParser {
  private readonly decoder = new TextDecoder("utf-8", { fatal: false });
  private readonly maxBuffer: number;
  private buffer = "";
  private eventName = "";
  private dataLines: string[] = [];

  constructor(maxBuffer = MAX_SSE_BUFFER_BYTES) {
    this.maxBuffer = maxBuffer;
  }

  /** Feed one raw chunk; returns every event completed by it. */
  push(chunk: Uint8Array): SseEvent[] {
    this.buffer += this.decoder.decode(chunk, { stream: true });
    this.assertBounded();

    return this.drainLines();
  }

  /**
   * Signal end of stream. An unterminated event is discarded: an EOF
   * without a blank-line terminator is an interrupted stream, never a
   * successful one.
   */
  end(): SseEvent[] {
    this.buffer = "";
    this.eventName = "";
    this.dataLines = [];
    return [];
  }

  private assertBounded(): void {
    if (this.buffer.length > this.maxBuffer) {
      throw new SseProtocolError("SSE frame exceeded the size limit");
    }
  }

  private drainLines(): SseEvent[] {
    const events: SseEvent[] = [];

    while (true) {
      const lineEnd = this.findLineEnd();
      if (lineEnd === null) {
        break;
      }

      const { index, length } = lineEnd;
      const line = this.buffer.slice(0, index);
      this.buffer = this.buffer.slice(index + length);

      const event = this.consumeLine(line);
      if (event !== null) {
        events.push(event);
      }
    }

    return events;
  }

  /**
   * SSE accepts CRLF, LF and lone CR. A CR always ends its line; if the
   * following byte is the LF half of a split CRLF it is consumed too, so
   * a CRLF split across chunks can never leak an extra blank line.
   */
  private findLineEnd(): { index: number; length: number } | null {
    for (let index = 0; index < this.buffer.length; index += 1) {
      const char = this.buffer[index];

      if (char === "\n") {
        return { index, length: 1 };
      }

      if (char === "\r") {
        return {
          index,
          length: this.buffer[index + 1] === "\n" ? 2 : 1,
        };
      }
    }

    return null;
  }

  private consumeLine(line: string): SseEvent | null {
    if (line === "") {
      return this.dispatch();
    }

    if (line.startsWith(":")) {
      return null;
    }

    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);

    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "event") {
      this.eventName = value;
    } else if (field === "data") {
      this.dataLines.push(value);
    }

    return null;
  }

  private dispatch(): SseEvent | null {
    const eventName = this.eventName;
    const dataLines = this.dataLines;

    this.eventName = "";
    this.dataLines = [];

    if (dataLines.length === 0) {
      return null;
    }

    return {
      event: eventName || "message",
      data: dataLines.join("\n"),
    };
  }
}
