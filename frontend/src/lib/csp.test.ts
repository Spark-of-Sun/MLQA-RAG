import { describe, expect, it } from "vitest";

import { buildCsp, newNonce } from "@/lib/csp";

function directives(csp: string): Map<string, string> {
  return new Map(
    csp.split("; ").map((d) => {
      const [name = "", ...values] = d.split(" ");
      return [name, values.join(" ")];
    }),
  );
}

describe("buildCsp (R-82.1, DEV-34)", () => {
  const prod = directives(buildCsp({ nonce: "abc", dev: false, https: true }));

  it("allows scripts and styles only by origin or nonce, never unsafe-inline or unsafe-eval", () => {
    expect(prod.get("script-src")).toBe("'self' 'nonce-abc' 'strict-dynamic'");
    expect(prod.get("style-src")).toBe("'self' 'nonce-abc'");
    expect(buildCsp({ nonce: "abc", dev: false, https: true })).not.toMatch(/unsafe-/);
  });

  it("enforces Trusted Types with only the default policy in production", () => {
    expect(prod.get("require-trusted-types-for")).toBe("'script'");
    expect(prod.get("trusted-types")).toBe("default");
  });

  it("locks framing, plugins, base and forms", () => {
    expect(prod.get("frame-ancestors")).toBe("'none'");
    expect(prod.get("object-src")).toBe("'none'");
    expect(prod.get("base-uri")).toBe("'self'");
    expect(prod.get("form-action")).toBe("'self'");
    expect(prod.has("upgrade-insecure-requests")).toBe(true);
  });

  it("relaxes only eval and styles in development, and drops Trusted Types there", () => {
    const dev = directives(buildCsp({ nonce: "abc", dev: true, https: false }));
    expect(dev.get("script-src")).toBe("'self' 'nonce-abc' 'strict-dynamic' 'unsafe-eval'");
    expect(dev.get("style-src")).toBe("'self' 'unsafe-inline'");
    expect(dev.has("require-trusted-types-for")).toBe(false);
    expect(dev.has("upgrade-insecure-requests")).toBe(false);
  });
});

describe("newNonce", () => {
  it("returns a fresh 128-bit base64 value each time", () => {
    const a = newNonce();
    expect(a).toMatch(/^[A-Za-z0-9+/]{22}==$/);
    expect(newNonce()).not.toBe(a);
  });
});
