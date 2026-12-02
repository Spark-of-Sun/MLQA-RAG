// Active sessions of the signed-in user (task 23.3; R-20.4, R-23, R-81.5).
//   GET     the user's server-side sessions: handle, created, last seen, coarse device, which one is this one
//   DELETE  "sign out everywhere": the Gateway's POST /v1/me/sessions/revoke (principal_version bump, open streams
//           cut, Auth0 sessions ended), then every BFF session of the user is deleted, this one included
// No token, session ID or raw User-Agent is ever returned.
import { NextResponse, type NextRequest } from "next/server";

import { auth0 } from "@/lib/auth0";
import { API_URL } from "@/lib/backend";

import { caller } from "./common";

const NO_STORE = { "cache-control": "no-store" };

export async function GET(request: NextRequest) {
  const who = await caller(request);
  if (who instanceof NextResponse) return who;
  const sessions = await who.store.listUser(who.sub);
  return NextResponse.json(
    { sessions: sessions.map((s) => ({ ...s, current: s.handle === who.handle })) },
    { headers: NO_STORE },
  );
}

/** The Gateway's revocation, with this session's access token (it is about to be deleted). */
async function revokeUpstream(): Promise<{ ok: boolean; providerEnded: boolean | null }> {
  try {
    const { token } = await auth0.getAccessToken();
    const response = await fetch(`${API_URL}/v1/me/sessions/revoke`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${token}`,
        "content-type": "application/json",
        "idempotency-key": crypto.randomUUID(),
        "x-request-id": crypto.randomUUID(),
      },
      body: "{}",
      cache: "no-store",
      signal: AbortSignal.timeout(10_000),
    });
    if (!response.ok) return { ok: false, providerEnded: null };
    const body = (await response.json()) as { auth0_sessions_ended?: unknown };
    return { ok: true, providerEnded: body.auth0_sessions_ended === true };
  } catch {
    return { ok: false, providerEnded: null };
  }
}

export async function DELETE(request: NextRequest) {
  const who = await caller(request);
  if (who instanceof NextResponse) return who;
  const upstream = await revokeUpstream();
  // Signing out is what the user asked for: the BFF sessions go even when the Gateway call fails, and the answer
  // says so, so the page can tell the user that other sign-ins may still be valid at the identity provider.
  const signedOut = await who.store.revokeUser(who.sub);
  return NextResponse.json(
    { signed_out: signedOut, revoked: upstream.ok, provider_sessions_ended: upstream.providerEnded },
    { headers: NO_STORE },
  );
}
