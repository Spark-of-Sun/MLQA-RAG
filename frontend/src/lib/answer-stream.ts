"use client";

// Thin SSE client for sentence-gated answers (blueprint 11.6, 17.3, D15): no Vercel AI SDK. Only verified
// sentences ever arrive; `stripped` events become a visible marker. Every event carries an `id:` numbered per
// request; on a dropped connection the client resends the last one as Last-Event-ID and receives only the
// released and audited events after it, from the gateway's resume buffer (R-48.10, G7.11).
import { errorInfoOf, gatewayStream, type ErrorInfo } from "@/lib/api-client";
import { SseParser } from "@/lib/sse";

/** POST /query/stream through the typed client; the body is read as a byte stream, not as JSON. */
function post(question: string, header: { "last-event-id"?: string; "x-query-id"?: string }, signal?: AbortSignal) {
  return gatewayStream.POST("/query/stream", {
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
  /** `info` carries status, code, detail and request id for the verbose error details. */
  onError: (detail: string, info?: ErrorInfo) => void;
}

export async function streamAnswer(question: string, handlers: StreamHandlers, signal?: AbortSignal): Promise<void> {
  let queryId: string | null = null;
  let requestId: string | undefined;
  let lastId: string | null = null;
  for (let attempt = 0; attempt < 3; attempt++) {
    const header: { "last-event-id"?: string; "x-query-id"?: string } = {};
    const resuming = Boolean(lastId && queryId);
    if (resuming && lastId && queryId) {
      // Resume: the gateway replays only events after `lastId` from its 10-minute buffer (R-48.10).
      header["last-event-id"] = lastId;
      header["x-query-id"] = queryId;
    }
    if (attempt > 0) {
      await new Promise((resolve) => setTimeout(resolve, 500 * attempt));
      if (signal?.aborted) return;
    }
    let result: Awaited<ReturnType<typeof post>>;
    try {
      result = await post(question, header, signal);
    } catch {
      if (signal?.aborted) return;
      continue;
    }
    const { data: stream, error, response } = result;
    // 404 on a resume: the buffer expired (or never existed); what was shown stays, nothing more can be released.
    if (resuming && response.status === 404) break;
    if (!response.ok || !stream) {
      const detail = error && typeof error === "object" && "detail" in error ? error.detail : undefined;
      const message = typeof detail === "string" ? detail : `Request failed (${response.status}).`;
      handlers.onError(message, errorInfoOf(error, response, "POST /query/stream"));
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
            if (typeof data.request_id === "string") requestId = data.request_id;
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
            const detail = typeof data.detail === "string" ? data.detail : "The answer stopped.";
            handlers.onError(detail, {
              status: response.status,
              code: typeof data.code === "string" ? data.code : undefined,
              detail,
              endpoint: "POST /query/stream",
              requestId: typeof data.request_id === "string" ? data.request_id : requestId,
            });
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
  const lost = "The connection was lost. Released sentences above are complete and verified.";
  handlers.onError(lost, { detail: lost, endpoint: "POST /query/stream", requestId });
}
