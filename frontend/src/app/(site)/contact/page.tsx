import { ArrowRight, BookOpen, LifeBuoy, Mail, ShieldAlert } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";

import { Container, Label, NumberedGrid, Section } from "@/components/site/blocks";
import { DEMO_MAIL, SECURITY_MAIL, SUPPORT_MAIL } from "@/components/site/links";
import { pageMeta } from "@/components/site/seo";
import { HONEYPOT, LIMITS, PRODUCTS, TOPICS } from "@/lib/contact";
import { BRAND, COMPANY, CONTACT_EMAIL, SUPPORT_EMAIL } from "@/lib/format";

export const metadata: Metadata = pageMeta(
  "Contact",
  `Book a demo of ${BRAND}, ask about plans, get support or report a security issue. We read every message.`,
  "/contact",
);

const CHANNELS = [
  { icon: Mail, title: "Sales and demos", email: CONTACT_EMAIL, href: DEMO_MAIL, body: "Demos, pilots, plans and anything else about working with us." },
  { icon: LifeBuoy, title: "Support", email: SUPPORT_EMAIL, href: SUPPORT_MAIL, body: "Help with your account, your workspace or an answer." },
  { icon: ShieldAlert, title: "Security", email: CONTACT_EMAIL, href: SECURITY_MAIL, body: "Report a vulnerability or start a security review." },
];

const NEXT = [
  { title: "You write", body: "Tell us about your team, your documents and the questions you need answered." },
  { title: "We reply", body: "A person from our team reads every message and answers it." },
  { title: "A demo", body: "We show Cyte on public documents like yours." },
  { title: "Your pilot", body: "Your team tries Cyte on its own documents, with our help." },
];

type Params = Record<string, string | string[] | undefined>;

function param(p: Params, key: string): string {
  const v = p[key];
  return typeof v === "string" ? v : "";
}

/**
 * The form posts to /api/contact (same origin, so the strict CSP's `form-action 'self'` allows it), which stores the
 * email address and the two options through the API, emails the team, acknowledges to the visitor and redirects
 * back here with `?sent=1` or `?error=invalid|rate|unavailable`.
 */
const ERRORS: Record<string, string> = {
  invalid: "Please check the form: all fields except organization are required, and the email address must be valid.",
  rate: "You have sent several messages recently. Please try again later.",
  unavailable: "Your message could not be sent right now.",
};

const input =
  "mt-1.5 block w-full rounded-md border border-ink-300 bg-surface px-3 py-2.5 text-sm text-ink-950 placeholder:text-ink-400 focus:border-ink-950 focus:outline-none focus-visible:outline-2 focus-visible:outline-brand-500";

export default async function ContactPage({ searchParams }: { searchParams: Promise<Params> }) {
  const params = await searchParams;
  const sent = param(params, "sent") === "1";
  const errorKey = param(params, "error");
  const error = Object.hasOwn(ERRORS, errorKey) ? ERRORS[errorKey] : null;
  const preset = param(params, "topic");
  return (
    <>
      <section className="site-grid border-b border-ink-200">
        <Container className="grid gap-14 pt-16 pb-20 md:pt-24 md:pb-24 lg:grid-cols-[1fr_1.1fr]">
          <div>
            <div className="rise">
              <Label>Contact</Label>
            </div>
            <h1 className="rise d-1 mt-6 text-[2.6rem] leading-[1.05] font-medium text-balance text-ink-950 md:text-6xl md:leading-[1.03]">
              Talk to the team.
            </h1>
            <p className="rise d-2 mt-6 max-w-xl text-lg leading-8 text-ink-600">
              Tell us about the documents you work with and what you need to find in them. A person at {COMPANY} reads
              every message.
            </p>
            <ul className="rise d-3 mt-10 space-y-3">
              {CHANNELS.map(({ icon: Icon, title, email, href, body }) => (
                <li key={title}>
                  <a href={href} className="group flex gap-4 rounded-xl border border-ink-200 bg-surface p-5 hover:border-ink-950">
                    <Icon className="mt-0.5 size-5 shrink-0 text-ink-950" strokeWidth={1.6} aria-hidden />
                    <span>
                      <span className="block font-semibold text-ink-950">{title}</span>
                      <span className="mt-0.5 block text-sm leading-6 text-ink-600">{body}</span>
                      <span className="mt-2 block text-sm font-medium text-ink-950 underline-offset-4 group-hover:underline">{email}</span>
                    </span>
                  </a>
                </li>
              ))}
            </ul>
          </div>

          <div className="rise d-2 rounded-xl border border-ink-200 bg-surface p-6 shadow-[0_24px_48px_-28px_rgb(26_24_22/0.25)] md:p-8 dark:shadow-none">
            {sent ? (
              <div role="status" className="mb-8 rounded-lg border border-ink-950 bg-page p-5">
                <p className="font-semibold text-ink-950">Message sent.</p>
                <p className="mt-1 text-sm leading-6 text-ink-600">
                  Thank you. We have emailed you a confirmation. {BRAND} is still in development, and we will email you
                  as soon as it is ready.
                </p>
              </div>
            ) : null}
            {error ? (
              <div role="alert" className="mb-8 rounded-lg border border-ink-950 bg-page p-5">
                <p className="font-semibold text-ink-950">{error}</p>
                <p className="mt-1 text-sm leading-6 text-ink-600">
                  You can also email us at{" "}
                  <a href={`mailto:${CONTACT_EMAIL}`} className="font-medium text-ink-950 underline underline-offset-4">
                    {CONTACT_EMAIL}
                  </a>
                  .
                </p>
              </div>
            ) : null}
            <h2 className="text-2xl font-medium text-ink-950">Send us a message</h2>
            <p className="mt-1 text-sm text-ink-500">All fields except organization are required.</p>
            <form action="/api/contact" method="post" className="mt-6 grid gap-5 sm:grid-cols-2">
              <label className="block text-sm font-medium text-ink-800">
                Name
                <input name="name" required maxLength={LIMITS.name} autoComplete="name" className={input} />
              </label>
              <label className="block text-sm font-medium text-ink-800">
                Work email
                <input name="email" type="email" required maxLength={LIMITS.email} autoComplete="email" className={input} />
              </label>
              <label className="block text-sm font-medium text-ink-800">
                Organization <span className="font-normal text-ink-500">(optional)</span>
                <input name="organization" maxLength={LIMITS.organization} autoComplete="organization" className={input} />
              </label>
              <label className="block text-sm font-medium text-ink-800">
                Product
                <select name="product" required className={input} defaultValue="legal">
                  {Object.entries(PRODUCTS).map(([k, label]) => (
                    <option key={k} value={k}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-sm font-medium text-ink-800 sm:col-span-2">
                What can we help with?
                <select name="topic" required className={input} defaultValue={Object.hasOwn(TOPICS, preset) ? preset : "demo"}>
                  {Object.entries(TOPICS).map(([k, label]) => (
                    <option key={k} value={k}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-sm font-medium text-ink-800 sm:col-span-2">
                Message
                <textarea
                  name="message"
                  required
                  rows={5}
                  maxLength={LIMITS.message}
                  placeholder="Your team, the documents you work with, and the questions you need answered."
                  className={input}
                />
              </label>
              {/* Honeypot: off-screen and skipped by keyboard and screen readers; simple bots fill it in. */}
              <div aria-hidden="true" className="absolute -left-[9999px] h-px w-px overflow-hidden">
                <label>
                  Leave this empty
                  <input name={HONEYPOT} type="text" tabIndex={-1} autoComplete="off" defaultValue="" />
                </label>
              </div>
              <div className="flex flex-col gap-3 sm:col-span-2 sm:flex-row sm:items-center sm:justify-between">
                <p className="text-xs leading-5 text-ink-500">
                  We store your email address and the options you choose so we can contact you. See the{" "}
                  <Link href="/legal/privacy" className="underline underline-offset-4">
                    privacy notice
                  </Link>
                  .
                </p>
                <button
                  type="submit"
                  className="inline-flex shrink-0 items-center justify-center gap-2 rounded-md bg-inverse px-5 py-2.5 text-sm font-medium text-on-inverse hover:bg-inverse-hover"
                >
                  Send message <ArrowRight className="size-4" aria-hidden />
                </button>
              </div>
            </form>
          </div>
        </Container>
      </section>

      <Section tone="muted" label="What happens next" title="From first message to pilot.">
        <NumberedGrid items={NEXT} />
        <p className="mt-10 flex items-center gap-2 text-sm text-ink-600">
          <BookOpen className="size-4" aria-hidden /> Already a customer? Read the{" "}
          <Link href="/docs" className="font-medium text-ink-950 underline underline-offset-4">
            {BRAND} docs
          </Link>
          , or email {SUPPORT_EMAIL}.
        </p>
      </Section>
    </>
  );
}
