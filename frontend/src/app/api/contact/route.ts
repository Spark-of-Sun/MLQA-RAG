import { NextResponse, type NextRequest } from "next/server";

import { API_URL, apiHeaders } from "@/lib/backend";
import { founderEmail, HONEYPOT, parseContactForm, sendEmail, visitorEmail, visitorKey } from "@/lib/contact";

// Contact form handler (POST from /contact, no JavaScript needed). Order: store the address and options in the gateway,
// email the founder (with the name and message), then acknowledge to the visitor, then report both results back to
// the gateway. Nothing the visitor typed is logged; logs name the message id only.

/** The send-only Resend key, a Worker secret (Cloudflare dashboard → onekami-site → Variables and Secrets). */
const RESEND_KEY = "RESEND_API_KEY_ONEKAMI_CONTACT_PAGE_SEND_ONLY";
const MAX_BODY = 16 * 1024;

type Outcome = "sent" | "invalid" | "rate" | "unavailable";

function back(request: NextRequest, outcome: Outcome): NextResponse {
  const url = new URL("/contact", request.nextUrl.origin);
  if (outcome === "sent") url.searchParams.set("sent", "1");
  else url.searchParams.set("error", outcome);
  return NextResponse.redirect(url, 303);
}

async function reportDelivery(id: string, report: Record<string, string | null>): Promise<void> {
  try {
    const response = await fetch(`${API_URL}/v1/contact-messages/${encodeURIComponent(id)}/delivery`, {
      method: "POST",
      headers: apiHeaders({ "content-type": "application/json" }),
      body: JSON.stringify(report),
      cache: "no-store",
    });
    if (!response.ok) console.error(`contact ${id}: delivery report refused (HTTP ${response.status})`);
  } catch {
    console.error(`contact ${id}: delivery report failed (API not reachable)`);
  }
}

/**
 * CSRF: only our own contact page may post here. The site sends `Referrer-Policy: no-referrer`, so a browser posts the
 * form with `Origin: null`; `Sec-Fetch-Site` (set by the browser, not by the page) is the check then. A real Origin is
 * compared with the host. Anything unparseable is refused, never an error.
 */
function fromOurPage(request: NextRequest): boolean {
  const site = request.headers.get("sec-fetch-site");
  if (site) return site === "same-origin";
  const origin = request.headers.get("origin");
  const host = request.headers.get("host");
  if (!origin || origin === "null" || !host) return false;
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

export async function POST(request: NextRequest): Promise<NextResponse> {
  if (!fromOurPage(request)) {
    return NextResponse.json({ detail: "Cross-site request refused" }, { status: 403 });
  }
  if (Number(request.headers.get("content-length") ?? 0) > MAX_BODY) return back(request, "invalid");

  let form: FormData;
  try {
    form = await request.formData();
  } catch {
    return back(request, "invalid");
  }
  // A filled honeypot is a bot: answer as if sent, store and send nothing.
  const trap = form.get(HONEYPOT);
  if (typeof trap === "string" && trap.trim()) return back(request, "sent");
  const message = parseContactForm((name) => form.get(name));
  if (!message) return back(request, "invalid");

  const ip = request.headers.get("cf-connecting-ip") ?? request.headers.get("x-forwarded-for")?.split(",")[0]?.trim();
  let stored: { id: string; created_at: string };
  try {
    const response = await fetch(`${API_URL}/v1/contact-messages`, {
      method: "POST",
      headers: apiHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({
        email: message.email,
        product: message.product,
        topic: message.topic,
        visitor_key: await visitorKey(ip || "unknown"),
      }),
      cache: "no-store",
    });
    if (response.status === 429) return back(request, "rate");
    if (response.status === 400 || response.status === 422) return back(request, "invalid");
    if (!response.ok) {
      console.error(`contact: the API refused the message (HTTP ${response.status})`);
      return back(request, "unavailable");
    }
    stored = (await response.json()) as { id: string; created_at: string };
  } catch {
    console.error("contact: the API is not reachable");
    return back(request, "unavailable");
  }

  const apiKey = process.env[RESEND_KEY];
  if (!apiKey) {
    console.error(`contact ${stored.id}: ${RESEND_KEY} is not set`);
    await reportDelivery(stored.id, { send_error: `${RESEND_KEY} is not set` });
    return back(request, "unavailable");
  }

  // The founder email carries the only copy of the name and message, so the visitor is told "sent" (and gets the
  // acknowledgement) only once it has gone. The idempotency keys make a retried request send each email once.
  const founder = await sendEmail(apiKey, founderEmail(message, { id: stored.id, createdAt: stored.created_at }), `${stored.id}-founder`);
  const autoreply = "id" in founder ? await sendEmail(apiKey, visitorEmail(message), `${stored.id}-autoreply`) : null;
  const errors = [
    "error" in founder ? `founder: ${founder.error}` : null,
    autoreply && "error" in autoreply ? `autoreply: ${autoreply.error}` : null,
  ].filter((e): e is string => e !== null);
  if (errors.length) console.error(`contact ${stored.id}: ${errors.join("; ")}`);
  await reportDelivery(stored.id, {
    founder_email_id: "id" in founder ? founder.id : null,
    autoreply_email_id: autoreply && "id" in autoreply ? autoreply.id : null,
    send_error: errors.length ? errors.join("; ").slice(0, 1000) : null,
  });
  return back(request, "id" in founder ? "sent" : "unavailable");
}
