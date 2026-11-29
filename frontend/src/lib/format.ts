export const BRAND = "Cyte"; // the product
export const COMPANY = "Onekami"; // the company that makes it
export const CONTACT_EMAIL = "contact@onekami.site"; // sales, demos and general questions
export const SUPPORT_EMAIL = "info@onekami.site"; // help for customers using the product

// Timestamps: the API sends UTC instants (ISO 8601 with an offset). They are shown in the viewer's own zone by
// `<LocalTime>` (components/local-time.tsx), which formats only in the browser. These helpers are pure: the caller
// passes the zone, the clock and (optionally) the locale, so nothing here depends on where the code runs.

export type TimeFormat = "datetime" | "date" | "ago";

/** Parse an API timestamp. One without an offset is read as UTC (the server stores UTC), never as local time. */
export function parseInstant(iso: string): Date {
  const naive = /T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(iso);
  return new Date(naive ? `${iso}Z` : iso);
}

/** "Nov 29, 2026, 7:21 AM GMT+5:30" (datetime), "Nov 29, 2026" (date) or "5 min ago" (ago), in `timeZone`. */
export function formatInstant(iso: string, format: TimeFormat, timeZone: string, now: number, locale?: string): string {
  const d = parseInstant(iso);
  if (Number.isNaN(d.getTime())) return iso;
  if (format === "ago") {
    const seconds = Math.round((now - d.getTime()) / 1000);
    if (seconds < 60) return "just now";
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.round(minutes / 60);
    if (hours < 24) return `${hours} h ago`;
    return formatInstant(iso, "date", timeZone, now, locale);
  }
  const day: Intl.DateTimeFormatOptions = { timeZone, year: "numeric", month: "short", day: "numeric" };
  const opts: Intl.DateTimeFormatOptions =
    format === "date" ? day : { ...day, hour: "numeric", minute: "2-digit", timeZoneName: "short" };
  return new Intl.DateTimeFormat(locale, opts).format(d);
}

/** The same text on server and browser, whatever their zone or locale: "2026-11-29 01:51 UTC". */
export function formatUtc(iso: string, withSeconds = false): string {
  const d = parseInstant(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const s = d.toISOString();
  return `${s.slice(0, 10)} ${s.slice(11, withSeconds ? 19 : 16)} UTC`;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

export function pages(start: number | null, end: number | null): string {
  if (start == null) return "";
  return end != null && end !== start ? `pp. ${start}–${end}` : `p. ${start}`;
}

export const ROLE_LABEL = { super_admin: "Super Admin", admin: "Admin", tenant: "Member" } as const;

/** Token totals are approximate (model-reported prompt and output tokens; embeddings are not counted). */
export function formatTokens(n: number): string {
  if (n < 1000) return `≈${n}`;
  if (n < 1_000_000) return `≈${(n / 1000).toFixed(n < 10_000 ? 1 : 0)}k`;
  return `≈${(n / 1_000_000).toFixed(1)}M`;
}
