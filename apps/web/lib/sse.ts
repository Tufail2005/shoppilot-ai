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
  private readonly decoder = new TextDecoder("utf-8", { ignoreBOM: true });
  private line: number[] = [];
  private frameBytes = 0;
  private afterCR = false;
  private firstLine = true;
  private eventName = "";
  private dataLines: string[] = [];

  constructor(private readonly maxBuffer = MAX_SSE_BUFFER_BYTES) {}

  /** Yield complete frames before inspecting any following bytes. */
  *push(chunk: Uint8Array): IterableIterator<SseEvent> {
    for (const byte of chunk) {
      if (this.afterCR) {
        this.afterCR = false;
        if (byte === 10) {
          // Charge the LF of a CRLF unless it was the blank separator.
          if (this.frameBytes !== 0) this.countByte();
          continue;
        }
      }

      if (byte !== 10 && byte !== 13) {
        this.countByte();
        this.line.push(byte);
        continue;
      }

      if (this.line.length !== 0) this.countByte();
      let line = this.decoder.decode(Uint8Array.from(this.line));
      if (this.firstLine) line = line.replace(/^\uFEFF/, "");
      this.firstLine = false;
      this.line = [];
      this.afterCR = byte === 13;
      const event = this.consumeLine(line);
      if (event !== null) yield event;
    }
  }

  /**
   * Signal end of stream. An unterminated event is discarded: an EOF
   * without a blank-line terminator is an interrupted stream, never a
   * successful one.
   */
  end(): SseEvent[] {
    this.line = [];
    this.frameBytes = 0;
    this.afterCR = false;
    this.firstLine = true;
    this.eventName = "";
    this.dataLines = [];
    return [];
  }

  private countByte(): void {
    if (++this.frameBytes > this.maxBuffer) {
      throw new SseProtocolError("SSE frame exceeded the size limit");
    }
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
    this.frameBytes = 0;

    if (dataLines.length === 0) {
      return null;
    }

    return {
      event: eventName || "message",
      data: dataLines.join("\n"),
    };
  }
}
