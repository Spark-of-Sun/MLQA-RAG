// text/event-stream parsing (blueprint 17.3, G8.4, Q-17, R-82.5) through `eventsource-parser`, a buffered parser that
// is correct at every chunk boundary: lines may end in \n, \r\n or \r, a \r\n split across two reads is one line end,
// and an event is dispatched only at its blank line. Bytes are decoded here with a streaming TextDecoder, so a
// multi-byte character split across reads is held back until it is complete. Comments (": keep-alive") are ignored.
// An event that has not reached its blank line when the stream ends is discarded, as the SSE standard says.
import { createParser, type EventSourceParser } from "eventsource-parser";

export interface SseEvent {
  /** The `id` field of this event, or `null` when the event had none. */
  id: string | null;
  event: string;
  data: string;
}

export class SseParser {
  private readonly decoder = new TextDecoder("utf-8");
  private readonly parser: EventSourceParser;
  private pending: SseEvent[] = [];
  /** The last `id` the stream set (persists across events), for a Last-Event-ID resume. */
  lastEventId: string | null = null;
  /** The last valid `retry` value in milliseconds, or `null` when the stream sent none. */
  retry: number | null = null;

  constructor() {
    this.parser = createParser({
      onEvent: (message) => {
        this.pending.push({ id: message.id ?? null, event: message.event ?? "message", data: message.data });
      },
      onId: (id) => {
        this.lastEventId = id;
      },
      onRetry: (ms) => {
        this.retry = ms;
      },
    });
  }

  feed(chunk: Uint8Array): SseEvent[] {
    return this.text(this.decoder.decode(chunk, { stream: true }));
  }

  end(): SseEvent[] {
    return this.text(this.decoder.decode());
  }

  private text(input: string): SseEvent[] {
    if (input) this.parser.feed(input);
    const out = this.pending;
    this.pending = [];
    return out;
  }
}
