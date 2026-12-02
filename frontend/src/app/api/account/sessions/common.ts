// Shared by the active-sessions BFF handlers (task 23.3; R-20.4, R-81.5). Not a route: Next.js serves only route.ts.
import { NextResponse, type NextRequest } from "next/server";

import type { SessionData } from "@auth0/nextjs-auth0/types";

import { auth0 } from "@/lib/auth0";
import { HANDLE_FIELD, sessionStoreFromEnv, type ValkeySessionStore } from "@/lib/session-store";
import { verboseErrorsEnabled } from "@/lib/verbose-errors";

/** `handleOf` output: 16 bytes in base64url. */
export const HANDLE = /^[A-Za-z0-9_-]{22}$/;

/** The BFF's error body: exactly `{"detail"}`, or the shared envelope when verbose (as /api/backend). */
export function fail(request: NextRequest, status: number, code: string, detail: string) {
  const requestId = crypto.randomUUID();
  const body = verboseErrorsEnabled()
    ? { detail, status, code, endpoint: `${request.method} ${request.nextUrl.pathname}`, request_id: requestId }
    : { detail };
  return NextResponse.json(body, { status, headers: { "x-request-id": requestId, "cache-control": "no-store" } });
}

export interface Caller {
  session: SessionData;
  store: ValkeySessionStore;
  sub: string;
  handle: string | null;
}

/**
 * The signed-in caller and the session store, or the error response to send: 404 while server-side sessions are
 * off (the same body as a path with no route), 401 without a session, 403 for a cross-site state change (CSRF).
 */
export async function caller(request: NextRequest): Promise<Caller | NextResponse> {
  const store = sessionStoreFromEnv();
  if (!store) return fail(request, 404, "not_found", "Not Found");
  if (request.method !== "GET") {
    const origin = request.headers.get("origin");
    const host = request.headers.get("host");
    if (!origin || !host || new URL(origin).host !== host) {
      return fail(request, 403, "forbidden", "Cross-site request refused");
    }
  }
  const session = await auth0.getSession();
  const sub = session?.user.sub;
  if (!session || !sub) return fail(request, 401, "unauthorized", "Not signed in");
  const handle = session[HANDLE_FIELD];
  return { session, store, sub, handle: typeof handle === "string" ? handle : null };
}
