import { Auth0Client, filterDefaultIdTokenClaims } from "@auth0/nextjs-auth0/server";
import type { SessionData } from "@auth0/nextjs-auth0/types";
import { NextResponse } from "next/server";

import { SESSION_MAX, TIER_FIELD, sessionStoreFromEnv, tierForRole, type SessionTier } from "@/lib/session-store";

// Auth0 authenticates; the gateway and PostgreSQL authorize (blueprint 1.2, 8).
// Tokens never reach the browser: the access-token endpoint is disabled, sessions live server-side in Valkey and the
// cookie holds only an encrypted opaque session ID (blueprint 8.3, 17.3, G8.5, R-20). Per-role idle and absolute
// limits (R-21.6) are enforced by the store; see session-store.ts.
const domain = (process.env.AUTH0_DOMAIN ?? "").replace(/^https?:\/\//, "").replace(/\/$/, "");
export const APP_BASE_URL = (process.env.APP_BASE_URL ?? "http://localhost:3000").replace(/\/$/, "");

/** Only same-site paths: "/x" yes, "//evil.example" or "https://…" no. */
function safePath(path: string | undefined): string {
  return path && path.startsWith("/") && !path.startsWith("//") ? path : "/home";
}

const sessionStore = sessionStoreFromEnv();

/**
 * The session's tier from the role the gateway resolves from PostgreSQL (`GET /v1/me`), never from a token claim.
 * Runs at login and when tokens are refreshed. Any failure gives "privileged": the stricter limits.
 */
async function classify(accessToken: string | undefined): Promise<SessionTier> {
  if (!accessToken) return "privileged";
  const api = process.env.LMQA_API_INTERNAL_URL ?? "http://127.0.0.1:8000";
  try {
    const response = await fetch(`${api}/v1/me`, {
      headers: { authorization: `Bearer ${accessToken}` },
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    if (!response.ok) return "privileged";
    const me = (await response.json()) as { membership?: { role?: string } | null };
    return tierForRole(me.membership?.role ?? null);
  } catch {
    return "privileged";
  }
}

async function beforeSessionSaved(session: SessionData): Promise<SessionData> {
  const user = filterDefaultIdTokenClaims(session.user);
  if (!sessionStore) return { ...session, user };
  return { ...session, user, [TIER_FIELD]: await classify(session.tokenSet.accessToken) };
}

export const auth0 = new Auth0Client({
  domain,
  clientId: process.env.AUTH0_CLIENT_ID_BFF,
  clientSecret: process.env.AUTH0_CLIENT_SECRET_BFF,
  secret: process.env.AUTH0_SESSION_SECRET,
  appBaseUrl: APP_BASE_URL,
  signInReturnToPath: "/home",
  authorizationParameters: {
    audience: process.env.AUTH0_AUDIENCE_MAIN,
    scope: "openid profile email",
  },
  // With the store, the cookie lives as long as the longest tier allows and the store applies the tier's limits.
  // Without it (FEATURE_SERVER_SIDE_SESSIONS=off, local fallback) one limit applies to everyone, as in the MVP.
  session: {
    rolling: true,
    inactivityDuration: sessionStore ? SESSION_MAX.idle : 30 * 60,
    absoluteDuration: sessionStore ? SESSION_MAX.absolute : 8 * 60 * 60,
    cookie: { sameSite: "lax", secure: APP_BASE_URL.startsWith("https://") },
  },
  enableAccessTokenEndpoint: false,
  sessionStore,
  beforeSessionSaved,
  // The SDK's default shows a bare 500 page with the error text. Send the user back to the start page with a
  // short reason instead, so a stale or replayed callback (back button, reload, expired attempt) is one click
  // to recover from. Auth0 errors such as access_denied keep their code for diagnosis.
  async onCallback(error, ctx) {
    const base = ctx.appBaseUrl ?? APP_BASE_URL;
    if (error) {
      const cause = (error as { cause?: { code?: string } }).cause?.code;
      const code = cause ?? error.code ?? "callback_error";
      console.warn(`auth callback failed: ${code}`);
      return NextResponse.redirect(new URL(`/?auth_error=${encodeURIComponent(code)}`, base));
    }
    return NextResponse.redirect(new URL(safePath(ctx.returnTo), base));
  },
});
