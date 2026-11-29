import { randomBytes } from "node:crypto";

import type { SessionData } from "@auth0/nextjs-auth0/types";
import Valkey from "iovalkey";
import { afterAll, describe, expect, it } from "vitest";

import {
  SESSION_LIMITS,
  SessionCipher,
  TIER_FIELD,
  ValkeySessionStore,
  secondsLeft,
  serverSideSessionsEnabled,
  tierForRole,
  tierOf,
} from "@/lib/session-store";

const SECRET = "x".repeat(64);

function session(createdAt: number, tier?: string, sub = "auth0|test"): SessionData {
  return {
    user: { sub },
    tokenSet: { accessToken: "secret-access-token", expiresAt: createdAt + 3600 },
    internal: { sid: `sid-${randomBytes(4).toString("hex")}`, createdAt },
    ...(tier ? { [TIER_FIELD]: tier } : {}),
  };
}

describe("tiers and limits", () => {
  it("maps admins and super admins to privileged, everyone else to tenant", () => {
    expect(tierForRole("super_admin")).toBe("privileged");
    expect(tierForRole("admin")).toBe("privileged");
    expect(tierForRole("tenant")).toBe("tenant");
    expect(tierForRole(null)).toBe("tenant");
  });

  it("treats a missing or unknown tier as privileged", () => {
    expect(tierOf(session(0))).toBe("privileged");
    expect(tierOf(session(0, "bogus"))).toBe("privileged");
    expect(tierOf(session(0, "tenant"))).toBe("tenant");
  });

  it("uses 15 min / 8 h for privileged and 30 min / 12 h for tenants", () => {
    expect(SESSION_LIMITS.privileged).toEqual({ idle: 900, absolute: 28800 });
    expect(SESSION_LIMITS.tenant).toEqual({ idle: 1800, absolute: 43200 });
    // idle bound
    expect(secondsLeft(0, 1000, "privileged", 1000)).toBe(900);
    expect(secondsLeft(0, 1000, "tenant", 1000 + 1800)).toBe(0);
    // absolute bound wins near the end
    expect(secondsLeft(0, 28700, "privileged", 28700)).toBe(100);
    expect(secondsLeft(0, 43000, "tenant", 43000)).toBe(200);
  });

  it("is on unless the flag is explicitly off", () => {
    expect(serverSideSessionsEnabled({})).toBe(true);
    expect(serverSideSessionsEnabled({ FEATURE_SERVER_SIDE_SESSIONS: "on" })).toBe(true);
    expect(serverSideSessionsEnabled({ FEATURE_SERVER_SIDE_SESSIONS: "OFF" })).toBe(false);
  });
});

describe("SessionCipher", () => {
  const cipher = new SessionCipher(SECRET);

  it("round-trips and hides the plaintext", () => {
    const value = cipher.encrypt("secret-access-token", "id1");
    expect(value).not.toContain("secret-access-token");
    expect(cipher.decrypt(value, "id1")).toBe("secret-access-token");
  });

  it("rejects another session ID, another key and tampering", () => {
    const value = cipher.encrypt("payload", "id1");
    expect(cipher.decrypt(value, "id2")).toBeNull();
    expect(new SessionCipher("y".repeat(64)).decrypt(value, "id1")).toBeNull();
    const parts = value.split(".");
    parts[3] = Buffer.from("tampered").toString("base64url");
    expect(cipher.decrypt(parts.join("."), "id1")).toBeNull();
  });

  it("refuses a short secret", () => {
    expect(() => new SessionCipher("short")).toThrow();
  });
});

// Against the real Valkey with the `frontend` ACL user; run through tools/withenv.py so .env is loaded.
const url = process.env.VALKEY_URL;
const password = process.env.VALKEY_USER_FRONTEND;

describe.skipIf(!url || !password)("ValkeySessionStore on Valkey", () => {
  const client = new Valkey(url ?? "", { username: "frontend", password, lazyConnect: true, enableReadyCheck: false, maxRetriesPerRequest: 1 });
  let clock = Math.floor(Date.now() / 1000);
  const store = new ValkeySessionStore(client, new SessionCipher(SECRET), () => clock);
  const sub = `auth0|vitest-${randomBytes(6).toString("hex")}`;
  const id = () => `vitest-${randomBytes(16).toString("hex")}`;

  afterAll(async () => {
    await store.revokeUser(sub);
    client.disconnect();
  });

  it("stores the session encrypted with a TTL of the tier's idle limit", async () => {
    const sid = id();
    await store.set(sid, session(clock, "tenant", sub));
    const raw = await client.get(`sess:${sid}`);
    expect(raw).not.toContain("secret-access-token");
    expect(await client.ttl(`sess:${sid}`)).toBeLessThanOrEqual(1800);
    expect(await client.ttl(`sess:${sid}`)).toBeGreaterThan(1790);
    expect((await store.get(sid))?.tokenSet.accessToken).toBe("secret-access-token");
  });

  it("expires a privileged session after 15 idle minutes but keeps a tenant session", async () => {
    const start = clock;
    const admin = id();
    const tenant = id();
    await store.set(admin, session(start, "privileged", sub));
    await store.set(tenant, session(start, "tenant", sub));
    clock = start + 16 * 60;
    expect(await store.get(admin)).toBeNull();
    expect(await client.exists(`sess:${admin}`)).toBe(0);
    expect(await store.get(tenant)).not.toBeNull();
    clock = start;
  });

  it("ends a session at the absolute limit even when active", async () => {
    const start = clock;
    const sid = id();
    await store.set(sid, session(start, "privileged", sub));
    for (let t = start; t < start + 8 * 3600; t += 10 * 60) {
      clock = t;
      expect(await store.update(sid, session(start, "privileged", sub))).toBe(true);
    }
    clock = start + 8 * 3600 + 1;
    expect(await store.get(sid)).toBeNull();
    clock = start;
  });

  it("does not re-create a deleted session on a rolling update", async () => {
    const sid = id();
    await store.set(sid, session(clock, "tenant", sub));
    await store.delete(sid);
    expect(await store.update(sid, session(clock, "tenant", sub))).toBe(false);
    expect(await store.get(sid)).toBeNull();
  });

  it("revokes every session of a user and by Auth0 session ID", async () => {
    const a = id();
    const b = id();
    const one = session(clock, "tenant", sub);
    await store.set(a, one);
    await store.set(b, session(clock, "tenant", sub));
    await store.deleteByLogoutToken({ sid: one.internal.sid });
    expect(await store.get(a)).toBeNull();
    expect(await store.get(b)).not.toBeNull();
    expect(await store.revokeUser(sub)).toBeGreaterThanOrEqual(1);
    expect(await store.get(b)).toBeNull();
  });
});
