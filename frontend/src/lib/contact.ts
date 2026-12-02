// Contact form (onekami.site/contact): validation, the two plain-text emails and the Resend call. Server-only: used by
// src/app/api/contact/route.ts. The gateway stores only the email address and the two options
// (POST /v1/contact-messages); the name, organization and message exist only in the founder email.
import { BRAND, COMPANY, CONTACT_EMAIL } from "@/lib/format";

export const PRODUCTS = {
  legal: "Cyte Legal QA",
  medical: "Cyte Medical QA",
  both: "Both",
  not_sure: "Not sure yet",
} as const;
export type Product = keyof typeof PRODUCTS;

export const TOPICS = {
  demo: "Book a demo",
  pilot: "Start a pilot",
  pricing: "Plans and pricing",
  support: "Support for an existing account",
  security: "Security review or report",
} as const;
export type Topic = keyof typeof TOPICS;

export const LIMITS = { name: 120, email: 200, organization: 200, message: 3000 } as const;

/** Where the founder notification goes, and who sends it (a verified Resend sender on onekami.site). */
export const FOUNDER_EMAIL = "founder@onekami.site";
export const FORM_SENDER = `OneKami <website@onekami.site>`;
/** The visitor's acknowledgement comes from, and is answered at, the main customer address. */
export const VISITOR_SENDER = `${BRAND} by ${COMPANY} <${CONTACT_EMAIL}>`;
/** The website's honeypot field: hidden from people, filled in by simple bots. */
export const HONEYPOT = "website";

// Same shape rule as the gateway (identity/contact.py): one @, a dot in the domain, no spaces or control characters.
const EMAIL = /^[^@\s\x00-\x1f\x7f]{1,64}@[^@\s\x00-\x1f\x7f]{1,190}\.[^@\s\x00-\x1f\x7f.]{2,63}$/;

export type ContactMessage = {
  name: string;
  email: string;
  organization: string;
  product: Product;
  topic: Topic;
  message: string;
};

/** One line of text: no line breaks or control characters (they could split an email header), spaces collapsed. */
export function oneLine(value: string): string {
  return value
    .replace(/[\x00-\x1f\x7f\u2028\u2029]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/** Multi-line text: \n line breaks only, other control characters removed. */
function multiLine(value: string): string {
  return value
    .replace(/\r\n?/g, "\n")
    .replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "")
    .trim();
}

function has<T extends object>(table: T, key: string): key is Extract<keyof T, string> {
  return Object.prototype.hasOwnProperty.call(table, key);
}

/** The form's fields, checked and cleaned; `null` when anything required is missing or invalid. */
export function parseContactForm(get: (name: string) => unknown): ContactMessage | null {
  const text = (name: string) => {
    const v = get(name);
    return typeof v === "string" ? v : "";
  };
  const name = oneLine(text("name"));
  const email = text("email").trim();
  const organization = oneLine(text("organization"));
  const product = text("product");
  const topic = text("topic");
  const message = multiLine(text("message"));
  if (!name || name.length > LIMITS.name) return null;
  if (email.length > LIMITS.email || !EMAIL.test(email)) return null;
  if (organization.length > LIMITS.organization) return null;
  if (!message || message.length > LIMITS.message) return null;
  if (!has(PRODUCTS, product) || !has(TOPICS, topic)) return null;
  return { name, email, organization, product, topic, message };
}

/** "2 Dec 2026, 10:42 IST". India has no daylight saving time, so a fixed +5:30 offset is exact. */
export function formatIst(iso: string): string {
  const d = new Date(new Date(iso).getTime() + 330 * 60 * 1000);
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCDate()} ${months[d.getUTCMonth()]} ${d.getUTCFullYear()}, ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} IST`;
}

export type Email = { from: string; to: string[]; reply_to: string; subject: string; text: string };

export function founderEmail(m: ContactMessage, meta: { id: string; createdAt: string }): Email {
  const topic = TOPICS[m.topic];
  const product = PRODUCTS[m.product];
  const prefix = m.topic === "security" ? "[SECURITY] " : "";
  const text = [
    "New message from the contact page",
    "",
    `Name:          ${m.name}`,
    `Work email:    ${m.email}`,
    `Organization:  ${m.organization || "Not provided"}`,
    `Product:       ${product}`,
    `Help with:     ${topic}`,
    "",
    "Message:",
    m.message,
    "",
    "---",
    `Message ID:  ${meta.id}`,
    `Received:    ${formatIst(meta.createdAt)}`,
    `Auto-reply:  being sent to ${m.email}`,
    `Reply to this email to answer ${m.name} directly.`,
  ].join("\n");
  return {
    from: FORM_SENDER,
    to: [FOUNDER_EMAIL],
    reply_to: m.email,
    subject: oneLine(`${prefix}New ${BRAND} inquiry: ${topic} · ${product} · ${m.name}`),
    text,
  };
}

/**
 * The acknowledgement. It repeats only the visitor's name and the two options they picked, never their message or
 * organization, so the form cannot be used to deliver someone's own text to another address from our domain.
 */
export function visitorEmail(m: ContactMessage): Email {
  const personal = m.topic === "support" || m.topic === "security";
  const text = [
    `Hi ${m.name},`,
    "",
    `Thank you for contacting ${COMPANY}. Your message has reached our team.`,
    "",
    `${BRAND} is still in development. We've saved your email address and`,
    "will email you as soon as it's ready.",
    ...(personal ? [`A person at ${COMPANY} will also read your message and reply from this address.`] : []),
    "",
    "What you selected:",
    `  Product:      ${PRODUCTS[m.product]}`,
    `  Help with:    ${TOPICS[m.topic]}`,
    "",
    "If you'd like to add anything, just reply to this email.",
    "",
    `The ${COMPANY} team`,
    "onekami.site",
    "",
    "You received this because someone submitted this address on the",
    "contact page at onekami.site. If that wasn't you, you can ignore it.",
  ].join("\n");
  return {
    from: VISITOR_SENDER,
    to: [m.email],
    reply_to: CONTACT_EMAIL,
    subject: `We received your message · ${BRAND} by ${COMPANY}`,
    text,
  };
}

export type SendResult = { id: string } | { error: string };

const RESEND_API = "https://api.resend.com/emails";

/**
 * Send one email through Resend. Never throws. An error names the HTTP status and Resend's error code (such as
 * `validation_error`), not its message, which can quote the address.
 */
export async function sendEmail(apiKey: string, email: Email, idempotencyKey: string): Promise<SendResult> {
  try {
    const response = await fetch(RESEND_API, {
      method: "POST",
      headers: {
        authorization: `Bearer ${apiKey}`,
        "content-type": "application/json",
        "idempotency-key": idempotencyKey,
      },
      body: JSON.stringify(email),
      cache: "no-store",
    });
    const body = (await response.json().catch(() => null)) as { id?: unknown; name?: unknown } | null;
    if (response.ok && typeof body?.id === "string") return { id: body.id };
    const code = typeof body?.name === "string" ? body.name.replace(/[^a-z0-9_]/gi, "").slice(0, 60) : "";
    const detail = code ? ` ${code}` : "";
    return { error: `HTTP ${response.status}${detail}` };
  } catch {
    return { error: "network error" };
  }
}

/** SHA-256 of the visitor's IP address, hex: the gateway's rate-limit key. The address itself is never sent. */
export async function visitorKey(ip: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`contact-form|${ip}`));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}
