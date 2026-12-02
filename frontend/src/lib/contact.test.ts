import { afterEach, describe, expect, it, vi } from "vitest";

import {
  type ContactMessage,
  formatIst,
  founderEmail,
  oneLine,
  parseContactForm,
  sendEmail,
  visitorEmail,
  visitorKey,
} from "@/lib/contact";

const FORM = {
  name: "Priya Sharma",
  email: "priya@acmelaw.example",
  organization: "Acme Law LLP",
  product: "legal",
  topic: "demo",
  message: "We are a 12-lawyer firm.\r\nCan we get a demo next month?",
};

function parse(overrides: Record<string, unknown> = {}) {
  const values: Record<string, unknown> = { ...FORM, ...overrides };
  return parseContactForm((name) => values[name]);
}

const PRIYA = parse() as ContactMessage;
const META = { id: "8f3c1a52-0000-4000-8000-000000000000", createdAt: "2026-12-02T05:12:00+00:00" };

describe("parseContactForm", () => {
  it("accepts a complete form and normalizes line breaks", () => {
    expect(PRIYA).toEqual({ ...FORM, message: "We are a 12-lawyer firm.\nCan we get a demo next month?" });
  });

  it("allows an empty organization", () => {
    expect(parse({ organization: "" })?.organization).toBe("");
  });

  it.each([
    ["name", ""],
    ["name", "x".repeat(121)],
    ["email", "not-an-email"],
    ["email", "a@b.example\nBcc: c@d.example"],
    ["email", `${"a".repeat(190)}@b.example`],
    ["organization", "x".repeat(201)],
    ["message", "   "],
    ["message", "x".repeat(3001)],
    ["product", "Cyte Legal QA"],
    ["product", "constructor"],
    ["topic", "jobs"],
    ["topic", "__proto__"],
    ["topic", undefined],
  ])("refuses %s = %j", (field, value) => {
    expect(parse({ [field]: value })).toBeNull();
  });

  it("strips line breaks from the name and organization", () => {
    const m = parse({ name: "Priya\r\nBcc: x@y.example", organization: "Acme\nLaw" });
    expect(m?.name).toBe("Priya Bcc: x@y.example");
    expect(m?.organization).toBe("Acme Law");
  });
});

describe("oneLine", () => {
  it("removes control characters and line separators", () => {
    expect(oneLine(" a\r\nb\tc\u2028d\u0000e  ")).toBe("a b c d e");
  });
});

describe("formatIst", () => {
  it("shows India time", () => {
    expect(formatIst("2026-12-02T05:12:00Z")).toBe("2 Dec 2026, 10:42 IST");
    expect(formatIst("2026-12-31T20:00:00Z")).toBe("1 Jan 2027, 01:30 IST");
  });
});

describe("founderEmail", () => {
  it("goes to the founder from the website sender, with the visitor as Reply-To", () => {
    const e = founderEmail(PRIYA, META);
    expect(e.from).toBe("OneKami <website@onekami.site>");
    expect(e.to).toEqual(["founder@onekami.site"]);
    expect(e.reply_to).toBe("priya@acmelaw.example");
    expect(e.subject).toBe("New Cyte inquiry: Book a demo · Cyte Legal QA · Priya Sharma");
  });

  it("carries every field, the message id and the time", () => {
    const text = founderEmail(PRIYA, META).text;
    for (const line of [
      "Name:          Priya Sharma",
      "Work email:    priya@acmelaw.example",
      "Organization:  Acme Law LLP",
      "Product:       Cyte Legal QA",
      "Help with:     Book a demo",
      "We are a 12-lawyer firm.\nCan we get a demo next month?",
      `Message ID:  ${META.id}`,
      "Received:    2 Dec 2026, 10:42 IST",
      "Auto-reply:  being sent to priya@acmelaw.example",
      "Reply to this email to answer Priya Sharma directly.",
    ]) {
      expect(text).toContain(line);
    }
  });

  it("says Not provided for an empty organization and prefixes security reports", () => {
    const m = parse({ organization: "", topic: "security", product: "medical", name: "Rahul Mehta" }) as ContactMessage;
    const e = founderEmail(m, META);
    expect(e.text).toContain("Organization:  Not provided");
    expect(e.subject).toBe("[SECURITY] New Cyte inquiry: Security review or report · Cyte Medical QA · Rahul Mehta");
  });
});

describe("visitorEmail", () => {
  it("comes from contact@ and never repeats the message or organization", () => {
    const e = visitorEmail(PRIYA);
    expect(e.from).toBe("Cyte by Onekami <contact@onekami.site>");
    expect(e.reply_to).toBe("contact@onekami.site");
    expect(e.to).toEqual(["priya@acmelaw.example"]);
    expect(e.subject).toBe("We received your message · Cyte by Onekami");
    expect(e.text.startsWith("Hi Priya Sharma,\n")).toBe(true);
    expect(e.text).toContain("Cyte is still in development.");
    expect(e.text).toContain("  Product:      Cyte Legal QA\n  Help with:    Book a demo");
    expect(e.text).not.toContain("12-lawyer");
    expect(e.text).not.toContain("Acme");
  });

  it.each([
    ["demo", false],
    ["pilot", false],
    ["pricing", false],
    ["support", true],
    ["security", true],
  ])("topic %s: a person replies = %s", (topic, personal) => {
    const e = visitorEmail(parse({ topic }) as ContactMessage);
    expect(e.text.includes("A person at Onekami will also read your message")).toBe(personal);
    expect(e.from).toBe("Cyte by Onekami <contact@onekami.site>");
  });
});

describe("sendEmail", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("posts to Resend with the key and an idempotency key", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify({ id: "re_1" }), { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);
    expect(await sendEmail("re_key", visitorEmail(PRIYA), "id-autoreply")).toEqual({ id: "re_1" });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://api.resend.com/emails");
    const headers = init.headers as Record<string, string>;
    expect(headers.authorization).toBe("Bearer re_key");
    expect(headers["idempotency-key"]).toBe("id-autoreply");
    expect(JSON.parse(init.body as string)).toMatchObject({ to: ["priya@acmelaw.example"] });
  });

  it("reports the status and error code, not the message", async () => {
    const body = { statusCode: 422, name: "validation_error", message: "Invalid `to`: priya@acmelaw.example" };
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status: 422 }))));
    expect(await sendEmail("k", visitorEmail(PRIYA), "x")).toEqual({ error: "HTTP 422 validation_error" });
  });

  it("never throws on a network error", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new Error("boom"))));
    expect(await sendEmail("k", visitorEmail(PRIYA), "x")).toEqual({ error: "network error" });
  });
});

describe("visitorKey", () => {
  it("is a 64-character hex hash that does not contain the address", async () => {
    const key = await visitorKey("203.0.113.7");
    expect(key).toMatch(/^[0-9a-f]{64}$/);
    expect(key).not.toContain("203");
    expect(await visitorKey("203.0.113.7")).toBe(key);
    expect(await visitorKey("203.0.113.8")).not.toBe(key);
  });
});
