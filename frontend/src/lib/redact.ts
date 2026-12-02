// Masks values that look like secrets before an error detail is shown. Mirrors the code, JWT, bearer and e-mail
// patterns of `lmqa_security.redact.redact_text` (libs/lmqa_security/src/lmqa_security/redact.py).
const MASK = "[REDACTED]";
const C = "[0-9A-HJKMNP-TV-Z]"; // Crockford Base32, upper case
const CODE = new RegExp(
  `(?<![0-9A-Za-z])${C}{8}(?:[- ]?${C}{8}){3}(?:(?:[- ]?${C}{8}){4})?(?![0-9A-Za-z])`,
  "g",
);
const JWT = /\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/g;
const BEARER = /\b(bearer)\s+[A-Za-z0-9._~+/=-]+/gi;
const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/g;

export function redact(text: string): string {
  return text
    .replace(JWT, MASK)
    .replace(BEARER, `$1 ${MASK}`)
    .replace(CODE, MASK)
    .replace(EMAIL, MASK);
}
