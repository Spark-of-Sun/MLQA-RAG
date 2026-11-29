import { NextResponse } from "next/server";

import { auth0 } from "@/lib/auth0";

// Dev-only diagnostics for the headless login script (tools/e2e/login.py --claims): the NAMES of the claims in the
// access token that the BFF proxy (api/backend) sends to the gateway, and ages in seconds. Never claim values.
// Fail closed: answers 404 unless APP_ENV is exactly `local`, so production (APP_ENV=production) and a deployment
// without APP_ENV never expose it. The session's token is read exactly as the proxy reads it.
export const dynamic = "force-dynamic";

const NOT_FOUND = { detail: "Not Found" };

function payloadOf(token: string): Record<string, unknown> | null {
  const part = token.split(".")[1];
  if (!part) return null;
  try {
    const parsed: unknown = JSON.parse(Buffer.from(part, "base64url").toString("utf8"));
    return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

export async function GET() {
  if ((process.env.APP_ENV ?? "").trim().toLowerCase() !== "local") {
    return NextResponse.json(NOT_FOUND, { status: 404 });
  }
  let token: string;
  try {
    token = (await auth0.getAccessToken()).token;
  } catch {
    return NextResponse.json({ detail: "Not signed in" }, { status: 401 });
  }
  const claims = payloadOf(token);
  if (!claims) return NextResponse.json({ detail: "The access token is not a JWT." }, { status: 500 });
  const now = Math.floor(Date.now() / 1000);
  const ns = (process.env.AUTH0_CLAIMS_NAMESPACE ?? "https://claims.onekami.site").replace(/\/$/, "");
  const ageOf = (name: string) => (typeof claims[name] === "number" ? now - claims[name] : null);
  return NextResponse.json(
    {
      names: Object.keys(claims).sort(),
      namespace_auth_time_present: typeof claims[`${ns}/auth_time`] === "number",
      auth_time_present: typeof claims.auth_time === "number",
      auth_time_age_seconds: ageOf(`${ns}/auth_time`) ?? ageOf("auth_time"),
      iat_age_seconds: ageOf("iat"),
      expires_in_seconds: typeof claims.exp === "number" ? claims.exp - now : null,
    },
    { headers: { "cache-control": "no-store" } },
  );
}
