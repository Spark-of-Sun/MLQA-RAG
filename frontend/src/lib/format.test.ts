import { describe, expect, it } from "vitest";

import { formatInstant, formatUtc, parseInstant } from "@/lib/format";

const AT = "2026-11-29T01:51:07.123456+00:00"; // what the API sends (UTC with an explicit offset)
const NOW = Date.parse("2026-11-29T02:00:00Z");
const plain = (s: string) => s.replace(/\s/g, " "); // ICU puts U+202F before AM/PM

describe("formatInstant", () => {
  it("shows the instant in the given zone with its short name", () => {
    expect(plain(formatInstant(AT, "datetime", "Asia/Kolkata", NOW, "en-US"))).toBe("Nov 29, 2026, 7:21 AM GMT+5:30");
    expect(plain(formatInstant(AT, "datetime", "Asia/Kolkata", NOW, "en-IN"))).toBe("29 Nov 2026, 7:21 am IST");
    expect(plain(formatInstant(AT, "datetime", "America/New_York", NOW, "en-US"))).toBe("Nov 28, 2026, 8:51 PM EST");
  });

  it("uses the viewer's local day, not the UTC day", () => {
    expect(formatInstant(AT, "date", "America/New_York", NOW, "en-US")).toBe("Nov 28, 2026");
    expect(formatInstant(AT, "date", "Asia/Kolkata", NOW, "en-US")).toBe("Nov 29, 2026");
  });

  it("formats relative times from the supplied clock", () => {
    expect(formatInstant(AT, "ago", "UTC", NOW, "en-US")).toBe("9 min ago");
    expect(formatInstant(AT, "ago", "UTC", NOW + 3 * 86_400_000, "en-US")).toBe("Nov 29, 2026");
  });
});

describe("parseInstant and formatUtc", () => {
  it("reads a timestamp without an offset as UTC", () => {
    expect(parseInstant("2026-11-29T01:51:07").toISOString()).toBe("2026-11-29T01:51:07.000Z");
    expect(parseInstant("2026-11-29T07:21:07+05:30").toISOString()).toBe("2026-11-29T01:51:07.000Z");
  });

  it("renders the same UTC text everywhere (the pre-hydration placeholder and the tooltip)", () => {
    expect(formatUtc(AT)).toBe("2026-11-29 01:51 UTC");
    expect(formatUtc(AT, true)).toBe("2026-11-29 01:51:07 UTC");
  });
});
