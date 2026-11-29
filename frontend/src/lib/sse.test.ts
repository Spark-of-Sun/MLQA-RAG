import { describe, expect, it } from "vitest";

import { SseParser, type SseEvent } from "@/lib/sse";

const enc = new TextEncoder();

function parseIn(chunks: Uint8Array[]): { events: SseEvent[]; parser: SseParser } {
  const parser = new SseParser();
  const events = chunks.flatMap((c) => parser.feed(c));
  events.push(...parser.end());
  return { events, parser };
}

const STREAM =
  'retry: 2500\r\nid: 1\r\nevent: meta\r\ndata: {"query_id":"q"}\r\n\r\n' +
  ": keep-alive\n" +
  "id: 2\nevent: sentence\ndata: line one é\ndata: line two 😀\n\n" +
  "event: done\ndata: {}\r\r" +
  "data: never finished";

const EXPECTED: SseEvent[] = [
  { id: "1", event: "meta", data: '{"query_id":"q"}' },
  { id: "2", event: "sentence", data: "line one é\nline two 😀" },
  { id: null, event: "done", data: "{}" },
];

describe("SseParser (eventsource-parser)", () => {
  it("parses multi-line data, id and retry, and drops an unfinished event", () => {
    const { events, parser } = parseIn([enc.encode(STREAM)]);
    expect(events).toEqual(EXPECTED);
    expect(parser.lastEventId).toBe("2");
    expect(parser.retry).toBe(2500);
  });

  it("gives the same events for a split at every byte boundary", () => {
    const bytes = enc.encode(STREAM);
    for (let i = 0; i <= bytes.length; i++) {
      expect(parseIn([bytes.slice(0, i), bytes.slice(i)]).events).toEqual(EXPECTED);
    }
  });

  it("gives the same events when fed one byte at a time", () => {
    const bytes = enc.encode(STREAM);
    const { events, parser } = parseIn(Array.from(bytes, (b) => Uint8Array.of(b)));
    expect(events).toEqual(EXPECTED);
    expect(parser.retry).toBe(2500);
  });
});
