import { NextResponse, type NextRequest } from "next/server";

import { auth0 } from "@/lib/auth0";
import { API_URL } from "@/lib/backend";
import { verboseErrorsEnabled } from "@/lib/verbose-errors";

// BFF proxy (blueprint 17.1): the browser calls /api/backend/<path>; this handler attaches the user's access token
// server-side and forwards to the gateway's /v1/<path>. The browser never sees a token.
const SEGMENT = /^[A-Za-z0-9_.~-]+$/;

/** The BFF's own errors. Verbose off: exactly `{"detail": ...}`; on: the shared envelope (lmqa_models.errors). */
function fail(request: NextRequest, requestId: string, status: number, code: string, detail: string) {
  const body = verboseErrorsEnabled()
    ? { detail, status, code, endpoint: `${request.method} ${request.nextUrl.pathname}`, request_id: requestId }
    : { detail };
  return NextResponse.json(body, { status, headers: { "x-request-id": requestId } });
}

async function forward(request: NextRequest, context: { params: Promise<{ path: string[] }> }) {
  // One id per request, sent to the gateway and returned to the browser so a report can be traced (R-16.10).
  const requestId = crypto.randomUUID();
  const { path } = await context.params;
  if (!path.length || path.some((s) => !SEGMENT.test(s) || s === "." || s === "..")) {
    return fail(request, requestId, 404, "not_found", "Not Found"); // the gateway's body for a path with no route
  }
  if (request.method !== "GET") {
    // CSRF: state-changing calls must come from our own pages.
    const origin = request.headers.get("origin");
    const host = request.headers.get("host");
    if (!origin || !host || new URL(origin).host !== host) {
      return fail(request, requestId, 403, "forbidden", "Cross-site request refused");
    }
  }
  let token: string;
  try {
    token = (await auth0.getAccessToken()).token;
  } catch {
    return fail(request, requestId, 401, "unauthorized", "Not signed in");
  }

  const headers: Record<string, string> = { authorization: `Bearer ${token}`, "x-request-id": requestId };
  const contentType = request.headers.get("content-type");
  if (contentType) headers["content-type"] = contentType;
  const forwardedFor = request.headers.get("x-forwarded-for");
  if (forwardedFor) headers["x-forwarded-for"] = forwardedFor;
  // Streaming resume (G7.11) and idempotent retries (15) pass through; nothing else from the browser does.
  for (const name of ["last-event-id", "x-query-id", "idempotency-key", "accept"]) {
    const value = request.headers.get(name);
    if (value) headers[name] = value;
  }

  let upstream: Response;
  try {
    upstream = await fetch(`${API_URL}/v1/${path.join("/")}${request.nextUrl.search}`, {
      method: request.method,
      headers,
      body: request.method === "GET" ? undefined : await request.arrayBuffer(),
      cache: "no-store",
    });
  } catch {
    // The fetch failure cause (internal address, socket error) is never sent to the browser.
    return fail(request, requestId, 502, "bad_gateway", "The API is not reachable.");
  }
  const type = upstream.headers.get("content-type") ?? "application/json";
  const out: Record<string, string> = {
    "content-type": type,
    "cache-control": "no-store, no-transform",
    "x-request-id": upstream.headers.get("x-request-id") ?? requestId,
  };
  if (type.startsWith("text/event-stream")) out["x-accel-buffering"] = "no"; // never buffer or compress SSE (4.8)
  const challenge = upstream.headers.get("www-authenticate");
  if (challenge) out["www-authenticate"] = challenge; // RFC 9470 step-up challenge
  return new NextResponse(upstream.status === 204 ? null : upstream.body, { status: upstream.status, headers: out });
}

export { forward as GET, forward as POST, forward as PUT, forward as PATCH, forward as DELETE };
