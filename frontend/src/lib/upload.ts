"use client";

import { ApiError, api, type ErrorInfo } from "@/lib/api-client";

/** The storage URL without its query, which holds the signature. */
function storagePath(url: string): string {
  try {
    const parsed = new URL(url, window.location.href);
    return `${parsed.origin}${parsed.pathname}`;
  } catch {
    return "storage";
  }
}

export interface UploadFields {
  visibility: "workspace" | "private";
  shareWith: string[];
}

interface Presigned {
  document: { id: string };
  upload: { method: string; url: string; headers: Record<string, string>; expires_in: number };
}

async function sha256Hex(file: File): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * One file into the library. With `presigned` (the gateway reports the `object_store` feature), ingestion returns a
 * 60-second PUT into the quarantine prefix bound to the size, content type and SHA-256; the browser sends the bytes
 * there itself, then asks ingestion to verify them (task 9.3, R-41.1, R-41.2). Otherwise the MVP one-step POST.
 */
export async function uploadDocument(file: File, fields: UploadFields, presigned: boolean): Promise<void> {
  if (!presigned) {
    const form = new FormData();
    form.append("file", file);
    form.append("visibility", fields.visibility);
    for (const id of fields.shareWith) form.append("share_with", id);
    await api.upload("documents", form);
    return;
  }
  const started = await api.post<Presigned>("documents/uploads", {
    filename: file.name,
    size: file.size,
    sha256: await sha256Hex(file),
    visibility: fields.visibility,
    ...(fields.shareWith.length ? { share_with: fields.shareWith } : {}),
  });
  // Browsers set Content-Length themselves (a forbidden header); it equals file.size, which the URL is bound to.
  const headers = Object.fromEntries(
    Object.entries(started.upload.headers).filter(([name]) => name.toLowerCase() !== "content-length"),
  );
  let sent = false;
  const info: ErrorInfo = { status: 0, endpoint: `${started.upload.method} ${storagePath(started.upload.url)}` };
  try {
    const response = await fetch(started.upload.url, { method: started.upload.method, headers, body: file });
    sent = response.ok;
    if (!sent) {
      // S3 errors are XML: <Code>…</Code><Message>…</Message>; the URL's query (the signature) is never shown.
      const body = await response.text().catch(() => "");
      info.status = response.status;
      info.code = /<Code>([^<]*)<\/Code>/.exec(body)?.[1];
      info.detail = /<Message>([^<]*)<\/Message>/.exec(body)?.[1];
      info.requestId = response.headers.get("x-amz-request-id") ?? undefined;
    }
  } catch (e) {
    sent = false;
    info.detail = e instanceof Error ? e.message : undefined;
  }
  if (!sent) {
    await api.del(`documents/${started.document.id}`).catch(() => undefined);
    throw new ApiError(info.status ?? 0, "The file could not be sent to storage. Please try again.", info);
  }
  await api.post(`documents/${started.document.id}/complete`);
}
