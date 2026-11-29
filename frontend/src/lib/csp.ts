/**
 * The per-request Content-Security-Policy (blueprint 17.3, R-82.1, DEV-34), set by src/proxy.ts.
 *
 * Scripts and styles load only from this origin or with the request's nonce: no `unsafe-inline` for either. Next.js
 * puts the nonce on its own bootstrap scripts and style tags (it reads it from the request's CSP header), and
 * `strict-dynamic` lets those scripts load the remaining chunks. Trusted Types are enforced for script sinks; the only
 * policy allowed is `default`, installed by public/trusted-types.js (loaded first by app/layout.tsx), which admits
 * same-origin `/_next/` script URLs and nothing else.
 *
 * Development differs only where the dev server needs it: `unsafe-eval` for React's debugging and hot reload, which
 * also means no Trusted Types for scripts (eval of strings is a Trusted Types sink), and inline styles for the dev
 * overlay. Checked in a browser against `next dev`: with Trusted Types forced on, the only violations were dev-time
 * eval calls; with nonced styles, the only violations were the overlay's own <style> tags.
 */
export const TRUSTED_TYPES_SCRIPT = "/trusted-types.js";

export interface CspOptions {
  nonce: string;
  dev: boolean;
  https: boolean;
  /** Origin of presigned uploads (`OBJECT_STORE_PUBLIC_URL`, task 9.3); connect-src stays 'self' without it. */
  uploadOrigin?: string | undefined;
}

/** A fresh nonce: 128 random bits, base64. */
export function newNonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return btoa(String.fromCharCode(...bytes));
}

export function buildCsp({ nonce, dev, https, uploadOrigin }: CspOptions): string {
  return [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    // Development only: the Next.js dev overlay injects <style> tags without the nonce. A nonce would make browsers
    // ignore 'unsafe-inline', so development lists none. Production has no overlay and allows only nonced styles.
    dev ? "style-src 'self' 'unsafe-inline'" : `style-src 'self' 'nonce-${nonce}'`,
    "img-src 'self' blob: data:",
    "font-src 'self'",
    `connect-src 'self'${uploadOrigin ? ` ${uploadOrigin}` : ""}`,
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    ...(dev ? [] : ["require-trusted-types-for 'script'", "trusted-types default"]),
    ...(https ? ["upgrade-insecure-requests"] : []),
  ].join("; ");
}
