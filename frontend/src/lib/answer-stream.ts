"use client";

// Thin SSE client for sentence-gated answers (blueprint 11.6, 17.3, D15): no Vercel AI SDK. Only verified
// sentences ever arrive; `stripped` events become a visible marker. On a dropped connection the client resumes
// with Last-Event-ID and receives only sentences that were released and audited (G7.11).
import { gatewayStream } from "@/lib/api-client";
import { SseParser } from "@/lib/sse";

/** POST /queries/stream through the typed client; the body is read as a byte stream, not as JSON. */
function post(question: string, header: { "last-event-id"?: string; "x-query-id"?: string }, signal?: AbortSignal) {
  return gatewayStream.POST("/queries/stream", {
    body: { question },
    params: { header },
    headers: { accept: "text/event-stream" },
    parseAs: "stream",
    signal,
  });
}

export interface StreamCitation {
  number: number;
  chunk_id: string;
  spans: [number, number][];
}

export type StreamItem =
  | { kind: "sentence"; seq: number; text: string; citations: StreamCitation[]; refusal: boolean }
  | { kind: "stripped"; seq: number };

export interface StreamHandlers {
  onMeta?: (meta: { query_id: string; request_id: string }) => void;
  onItem: (item: StreamItem) => void;
  onDone: (done: { outcome: string; citations: unknown[]; model?: string; latency_ms?: number }) => void;
  onError: (detail: string) => void;
}

export async function streamAnswer(question: string, handlers: StreamHandlers, signal?: AbortSignal): Promise<void> {
  let queryId: string | null = null;
  let lastId: string | null = null;
  for (let attempt = 0; attempt < 3; attempt++) {
    const header: { "last-event-id"?: string; "x-query-id"?: string } = {};
    if (lastId && queryId) {
      header["last-event-id"] = lastId;
      header["x-query-id"] = queryId;
    }
    let result: Awaited<ReturnType<typeof post>>;
    try {
      result = await post(question, header, signal);
    } catch {
      if (signal?.aborted) return;
      continue;
    }
    const { data: stream, error, response } = result;
    if (!response.ok || !stream) {
      const detail = error && typeof error === "object" && "detail" in error ? error.detail : undefined;
      handlers.onError(typeof detail === "string" ? detail : `Request failed (${response.status}).`);
      return;
    }
    const reader = stream.getReader();
    const parser = new SseParser();
    let finished = false;
    try {
      for (;;) {
        const { value, done } = await reader.read();
        const events = done ? parser.end() : parser.feed(value);
        for (const ev of events) {
          if (ev.id) lastId = ev.id;
          const data = JSON.parse(ev.data) as Record<string, unknown>;
          if (ev.event === "meta") {
            queryId = String(data.query_id);
            handlers.onMeta?.(data as { query_id: string; request_id: string });
          } else if (ev.event === "sentence") {
            handlers.onItem({ kind: "sentence", seq: Number(data.seq), text: String(data.text),
              citations: data.citations as StreamCitation[], refusal: Boolean(data.refusal) });
          } else if (ev.event === "stripped") {
            handlers.onItem({ kind: "stripped", seq: Number(data.seq) });
          } else if (ev.event === "done") {
            finished = true;
            handlers.onDone(data as { outcome: string; citations: unknown[] });
          } else if (ev.event === "error") {
            finished = true;
            handlers.onError(typeof data.detail === "string" ? data.detail : "The answer stopped.");
          }
        }
        if (done) break;
      }
    } catch {
      if (signal?.aborted) return;
    }
    if (finished) return;
    if (!queryId) break; // nothing was released yet: do not resubmit the question silently
  }
  handlers.onError("The connection was lost. Released sentences above are complete and verified.");
}
