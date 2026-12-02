import type { Metadata, Viewport } from "next";
import localFont from "next/font/local";
import { cookies, headers } from "next/headers";
import type { ReactNode } from "react";

import { VerboseErrorsProvider } from "@/components/verbose-errors";
import { TRUSTED_TYPES_SCRIPT } from "@/lib/csp";
import { BRAND, COMPANY } from "@/lib/format";
import { THEME_COOKIE, parseTheme } from "@/lib/theme";
import { verboseErrorsEnabled } from "@/lib/verbose-errors";

import "./globals.css";

// Self-hosted fonts (src/fonts, SIL Open Font License): no request leaves the site, so the strict CSP's
// `font-src 'self'` covers them. Inter for interface text everywhere; Source Serif 4 for the website's headings.
const inter = localFont({
  src: "../fonts/inter-latin.woff2",
  weight: "400 700",
  display: "swap",
  variable: "--font-inter",
});
const serif = localFont({
  src: [
    { path: "../fonts/source-serif-4-latin.woff2", weight: "400 700", style: "normal" },
    { path: "../fonts/source-serif-4-italic-latin.woff2", weight: "400 600", style: "italic" },
  ],
  display: "swap",
  variable: "--font-source-serif",
});

export const metadata: Metadata = {
  title: { default: `${BRAND} · cited answers from your documents`, template: `%s · ${BRAND}` },
  description: "Questions over legal and medical documents, answered only with verified, page-level citations.",
  applicationName: BRAND,
  authors: [{ name: COMPANY }],
  // Files in public/ (the icon set supplied in frontend/images); the manifest comes from app/manifest.ts.
  icons: {
    icon: [
      { url: "/favicon.ico", sizes: "any" },
      { url: "/favicon-32x32.png", sizes: "32x32", type: "image/png" },
      { url: "/favicon-16x16.png", sizes: "16x16", type: "image/png" },
    ],
    apple: { url: "/apple-touch-icon.png", sizes: "180x180" },
  },
};

// The browser's own UI (mobile address bar, window title bar) follows the system setting.
export const viewport: Viewport = {
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#fbfaf7" },
    { media: "(prefers-color-scheme: dark)", color: "#0c0b0a" },
  ],
};

export default async function RootLayout({ children }: { children: ReactNode }) {
  // Reading the request headers opts every page into dynamic rendering, which the per-request CSP nonce needs.
  const nonce = (await headers()).get("x-nonce") ?? undefined;
  // The saved choice is rendered into the HTML, so the page is drawn in the right theme from the first frame. No
  // choice yet: no class, and the stylesheet follows the operating system (globals.css).
  const theme = parseTheme((await cookies()).get(THEME_COOKIE)?.value);
  return (
    <html lang="en" className={[theme, inter.variable, serif.variable].filter(Boolean).join(" ")}>
      <head>
        {/* The Trusted Types default policy (lib/csp.ts). Deliberately synchronous: it must run before the bundler's
            runtime loads its first chunk, and next/script would itself assign a plain string to script.src. */}
        {/* eslint-disable-next-line @next/next/no-sync-scripts */}
        <script src={TRUSTED_TYPES_SCRIPT} nonce={nonce} />
      </head>
      <body>
        {/* Only the resolved boolean crosses to the client (R-16.10); the setting itself stays on the server. */}
        <VerboseErrorsProvider verbose={verboseErrorsEnabled()}>{children}</VerboseErrorsProvider>
      </body>
    </html>
  );
}
