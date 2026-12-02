import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/backend", () => ({
  API_URL: "https://api.test",
  apiHeaders: (extra: Record<string, string> = {}) => ({ ...extra, "cf-access-client-id": "id" }),
}));

const { POST } = await import("@/app/api/contact/route");

const KEY = "RESEND_API_KEY_ONEKAMI_CONTACT_PAGE_SEND_ONLY";
const ID = "8f3c1a52-0000-4000-8000-000000000000";
const FIELDS = {
  name: "Priya Sharma",
  email: "priya@acmelaw.example",
  organization: "",
  product: "legal",
  topic: "demo",
  message: "Can we get a demo?",
  website: "",
};

type Call = { url: string; body: Record<string, unknown> };

function body(calls: Call[], i: number): Record<string, unknown> {
  return calls[i]?.body ?? {};
}

function request(
  fields: Record<string, string> = FIELDS,
  origin = "https://onekami.site",
  extra: Record<string, string> = {},
): NextRequest {
  return new NextRequest("https://onekami.site/api/contact", {
    method: "POST",
    headers: {
      ...extra,
      origin,
      host: "onekami.site",
      "cf-connecting-ip": "203.0.113.7",
      "content-type": "application/x-www-form-urlencoded",
    },
    body: new URLSearchParams(fields).toString(),
  });
}

/** fetch stand-in: records every call, answers the gateway and Resend as `answers` says. */
function stubFetch(answers: { store?: number; founder?: number; autoreply?: number } = {}): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init: RequestInit) => {
      const sent = JSON.parse(init.body as string) as Record<string, unknown>;
      calls.push({ url, body: sent });
      if (url === "https://api.test/v1/contact-messages") {
        const status = answers.store ?? 201;
        return Promise.resolve(new Response(JSON.stringify({ id: ID, created_at: "2026-12-02T05:12:00+00:00" }), { status }));
      }
      if (url.endsWith("/delivery")) return Promise.resolve(new Response(null, { status: 204 }));
      const founder = (sent.to as string[])[0] === "founder@onekami.site";
      const status = (founder ? answers.founder : answers.autoreply) ?? 200;
      const reply = status === 200 ? { id: founder ? "re_f" : "re_a" } : { name: "server_error" };
      return Promise.resolve(new Response(JSON.stringify(reply), { status }));
    }),
  );
  return calls;
}

function location(response: Response): string {
  return new URL(response.headers.get("location") ?? "").search;
}

describe("POST /api/contact", () => {
  beforeEach(() => {
    vi.stubEnv(KEY, "re_test");
    vi.spyOn(console, "error").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("stores only the address and options, emails the founder, then the visitor, then reports", async () => {
    const calls = stubFetch();
    const response = await POST(request());
    expect(response.status).toBe(303);
    expect(location(response)).toBe("?sent=1");
    expect(calls.map((c) => c.url)).toEqual([
      "https://api.test/v1/contact-messages",
      "https://api.resend.com/emails",
      "https://api.resend.com/emails",
      `https://api.test/v1/contact-messages/${ID}/delivery`,
    ]);
    const stored = body(calls, 0);
    expect(Object.keys(stored).sort()).toEqual(["email", "product", "topic", "visitor_key"]);
    expect(stored).toMatchObject({ email: "priya@acmelaw.example", product: "legal", topic: "demo" });
    expect(stored.visitor_key).toMatch(/^[0-9a-f]{64}$/);
    expect(body(calls, 1).to).toEqual(["founder@onekami.site"]);
    expect(body(calls, 2).to).toEqual(["priya@acmelaw.example"]);
    expect(body(calls, 3)).toEqual({ founder_email_id: "re_f", autoreply_email_id: "re_a", send_error: null });
  });

  it("refuses a cross-site post without storing anything", async () => {
    const calls = stubFetch();
    expect((await POST(request(FIELDS, "https://evil.example"))).status).toBe(403);
    expect(calls).toEqual([]);
  });

  it("accepts the browser's own form post, which carries Origin: null under no-referrer", async () => {
    stubFetch();
    const response = await POST(request(FIELDS, "null", { "sec-fetch-site": "same-origin" }));
    expect(location(response)).toBe("?sent=1");
  });

  it.each([
    ["null", { "sec-fetch-site": "cross-site" }],
    ["null", {}],
    ["not a url", {}],
    ["https://onekami.site", { "sec-fetch-site": "cross-site" }],
  ])("refuses origin %j with %j, never with an error", async (origin, extra) => {
    const calls = stubFetch();
    expect((await POST(request(FIELDS, origin, extra))).status).toBe(403);
    expect(calls).toEqual([]);
  });

  it("answers a bot that filled the honeypot as sent, and does nothing", async () => {
    const calls = stubFetch();
    expect(location(await POST(request({ ...FIELDS, website: "http://spam.example" })))).toBe("?sent=1");
    expect(calls).toEqual([]);
  });

  it("sends nothing for an invalid form", async () => {
    const calls = stubFetch();
    expect(location(await POST(request({ ...FIELDS, email: "nope" })))).toBe("?error=invalid");
    expect(calls).toEqual([]);
  });

  it("sends no email when the gateway refuses or rate-limits the message", async () => {
    let calls = stubFetch({ store: 429 });
    expect(location(await POST(request()))).toBe("?error=rate");
    expect(calls).toHaveLength(1);
    calls = stubFetch({ store: 404 });
    expect(location(await POST(request()))).toBe("?error=unavailable");
    expect(calls).toHaveLength(1);
  });

  it("does not acknowledge to the visitor when the founder email fails", async () => {
    const calls = stubFetch({ founder: 500 });
    expect(location(await POST(request()))).toBe("?error=unavailable");
    expect(calls.map((c) => c.url)).toHaveLength(3);
    expect(body(calls, 2)).toEqual({
      founder_email_id: null,
      autoreply_email_id: null,
      send_error: "founder: HTTP 500 server_error",
    });
  });

  it("still reports sent when only the acknowledgement fails, and records the failure", async () => {
    const calls = stubFetch({ autoreply: 500 });
    expect(location(await POST(request()))).toBe("?sent=1");
    expect(body(calls, 3)).toEqual({
      founder_email_id: "re_f",
      autoreply_email_id: null,
      send_error: "autoreply: HTTP 500 server_error",
    });
  });

  it("keeps the message and records the error when the Resend key is not set", async () => {
    vi.stubEnv(KEY, undefined);
    const calls = stubFetch();
    expect(location(await POST(request()))).toBe("?error=unavailable");
    expect(calls.map((c) => c.url)).toEqual([
      "https://api.test/v1/contact-messages",
      `https://api.test/v1/contact-messages/${ID}/delivery`,
    ]);
    expect(body(calls, 1)).toEqual({ send_error: `${KEY} is not set` });
  });
});
