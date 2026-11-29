// Server-side session store in Valkey (blueprint 8.3, 17.3, D30, G8.5; R-20, R-21.6; DEV-11, DEV-28).
//
// The browser holds only the SDK's `__session` cookie: an encrypted, httpOnly, SameSite=Lax JWE whose only content is
// a random 128-bit session ID. Tokens and profile live here, AES-256-GCM encrypted with a key derived from
// AUTH0_SESSION_SECRET. Deleting the key ends access at once: the next request with that ID finds nothing.
//
// Limits per tier (R-21.6), enforced here because the SDK has one global idle and absolute duration:
//   privileged (super_admin, admin): 15 min idle, 8 h absolute
//   tenant:                          30 min idle, 12 h absolute
// Every write sets the Valkey TTL to the time left; every read also checks the timestamps and deletes an expired
// record. A session whose tier is unknown is treated as privileged (the stricter limits).
//
// Keys (the BFF's Valkey ACL user `frontend` may touch `sess:*` only, tools/infra_config.py):
//   sess:<id>        encrypted session record
//   sess:user:<sub>  set of session IDs for one Auth0 user ("sign out everywhere", back-channel logout)
//   sess:sid:<sid>   session ID for one Auth0 session ID (back-channel logout by `sid`)
//
// On by default. FEATURE_SERVER_SIDE_SESSIONS=off falls back to the SDK's encrypted cookie session (local only).
import { createCipheriv, createDecipheriv, hkdfSync, randomBytes } from "node:crypto";

import type { LogoutToken, SessionData, SessionDataStore } from "@auth0/nextjs-auth0/types";
import Valkey from "iovalkey";

export type SessionTier = "privileged" | "tenant";

export const SESSION_LIMITS: Readonly<Record<SessionTier, { idle: number; absolute: number }>> = {
  privileged: { idle: 15 * 60, absolute: 8 * 60 * 60 },
  tenant: { idle: 30 * 60, absolute: 12 * 60 * 60 },
};

/** The longest idle and absolute limits over all tiers: the SDK's cookie must not expire before the record does. */
export const SESSION_MAX = { idle: SESSION_LIMITS.tenant.idle, absolute: SESSION_LIMITS.tenant.absolute };

/** Custom field on SessionData holding the tier, set at login from the gateway's role (see auth0.ts). */
export const TIER_FIELD = "lmqa_tier";

const PREFIX = "sess:";
const VERSION = "v1";

/** Super Admins and admins get the privileged limits; tenants and people without a membership get the tenant limits. */
export function tierForRole(role: string | null | undefined): SessionTier {
  return role === "tenant" || role === null || role === undefined ? "tenant" : "privileged";
}

/** The session's tier. Anything but an explicit "tenant" is privileged, so a missing tier fails closed. */
export function tierOf(session: Pick<SessionData, string>): SessionTier {
  return session[TIER_FIELD] === "tenant" ? "tenant" : "privileged";
}

/** Seconds the session may still live when last active at `lastActive`, at time `now` (0 or less: expired). */
export function secondsLeft(createdAt: number, lastActive: number, tier: SessionTier, now: number): number {
  const limits = SESSION_LIMITS[tier];
  return Math.min(lastActive + limits.idle, createdAt + limits.absolute) - now;
}

function epoch(): number {
  return Math.floor(Date.now() / 1000);
}

/** AES-256-GCM with a key derived from the session secret; output `v1.<iv>.<tag>.<ciphertext>` in base64url. */
export class SessionCipher {
  private key: Buffer;

  constructor(secret: string) {
    if (!secret || secret.length < 32) throw new Error("AUTH0_SESSION_SECRET must be at least 32 characters");
    this.key = Buffer.from(hkdfSync("sha256", secret, "lmqa-bff-session", "valkey-session-store v1", 32));
  }

  encrypt(plain: string, aad: string): string {
    const iv = randomBytes(12);
    const cipher = createCipheriv("aes-256-gcm", this.key, iv);
    cipher.setAAD(Buffer.from(aad));
    const body = Buffer.concat([cipher.update(plain, "utf8"), cipher.final()]);
    return [VERSION, iv, cipher.getAuthTag(), body].map((p) => (typeof p === "string" ? p : p.toString("base64url"))).join(".");
  }

  /** The plaintext, or null when the value was not written with this key for this `aad` (session ID). */
  decrypt(value: string, aad: string): string | null {
    const [version, iv, tag, body] = value.split(".");
    if (version !== VERSION || !iv || !tag || body === undefined) return null;
    try {
      const decipher = createDecipheriv("aes-256-gcm", this.key, Buffer.from(iv, "base64url"));
      decipher.setAAD(Buffer.from(aad));
      decipher.setAuthTag(Buffer.from(tag, "base64url"));
      return Buffer.concat([decipher.update(Buffer.from(body, "base64url")), decipher.final()]).toString("utf8");
    } catch {
      return null;
    }
  }
}

interface StoredRecord {
  session: SessionData;
  lastActive: number;
}

/** The iovalkey calls the store uses. */
export type SessionKv = Pick<Valkey, "get" | "set" | "del" | "sadd" | "srem" | "smembers" | "expire">;

export class ValkeySessionStore implements SessionDataStore {
  constructor(
    private client: SessionKv,
    private cipher: SessionCipher,
    private now: () => number = epoch,
  ) {}

  async get(id: string): Promise<SessionData | null> {
    const raw = await this.client.get(PREFIX + id);
    if (!raw) return null;
    const plain = this.cipher.decrypt(raw, id);
    const record = plain ? (JSON.parse(plain) as StoredRecord) : null;
    if (!record || secondsLeft(record.session.internal.createdAt, record.lastActive, tierOf(record.session), this.now()) <= 0) {
      await this.delete(id);
      return null;
    }
    return record.session;
  }

  async set(id: string, session: SessionData): Promise<void> {
    await this.write(id, session, false);
  }

  /** Atomic check-and-write (SET XX): a session deleted by a concurrent logout is not re-created by a rolling write. */
  async update(id: string, session: SessionData): Promise<boolean> {
    return this.write(id, session, true);
  }

  async delete(id: string): Promise<void> {
    const raw = await this.client.get(PREFIX + id);
    const plain = raw ? this.cipher.decrypt(raw, id) : null;
    const session = plain ? (JSON.parse(plain) as StoredRecord).session : null;
    await this.client.del(PREFIX + id);
    if (session?.user.sub) await this.client.srem(userKey(session.user.sub), id);
    if (session?.internal.sid) await this.client.del(PREFIX + "sid:" + session.internal.sid);
  }

  /** Back-channel logout (OIDC): `sid` ends one Auth0 session, `sub` alone ends all of the user's sessions. */
  async deleteByLogoutToken(token: LogoutToken): Promise<void> {
    if (token.sid) {
      const id = await this.client.get(PREFIX + "sid:" + token.sid);
      if (id) await this.delete(id);
      return;
    }
    if (token.sub) await this.revokeUser(token.sub);
  }

  /** "Sign out everywhere" and revocation (suspension, role change): delete every session of one Auth0 user. */
  async revokeUser(sub: string): Promise<number> {
    const ids = await this.client.smembers(userKey(sub));
    for (const id of ids) await this.delete(id);
    await this.client.del(userKey(sub));
    return ids.length;
  }

  private async write(id: string, session: SessionData, onlyIfExists: boolean): Promise<boolean> {
    const now = this.now();
    const ttl = secondsLeft(session.internal.createdAt, now, tierOf(session), now);
    if (ttl <= 0) {
      await this.delete(id);
      return false;
    }
    const value = this.cipher.encrypt(JSON.stringify({ session, lastActive: now } satisfies StoredRecord), id);
    const ok = onlyIfExists
      ? await this.client.set(PREFIX + id, value, "EX", ttl, "XX")
      : await this.client.set(PREFIX + id, value, "EX", ttl);
    if (ok !== "OK") return false;
    if (session.user.sub) {
      await this.client.sadd(userKey(session.user.sub), id);
      await this.client.expire(userKey(session.user.sub), SESSION_MAX.absolute);
    }
    if (session.internal.sid) await this.client.set(PREFIX + "sid:" + session.internal.sid, id, "EX", ttl);
    return true;
  }
}

function userKey(sub: string): string {
  return `${PREFIX}user:${sub}`;
}

type Env = Readonly<Record<string, string | undefined>>;

export function serverSideSessionsEnabled(env: Env = process.env): boolean {
  return (env.FEATURE_SERVER_SIDE_SESSIONS ?? "").trim().toLowerCase() !== "off";
}

let shared: ValkeySessionStore | undefined;

/** The shared store, or undefined when FEATURE_SERVER_SIDE_SESSIONS=off. Fails fast when Valkey is not configured. */
export function sessionStoreFromEnv(env: Env = process.env): ValkeySessionStore | undefined {
  if (!serverSideSessionsEnabled(env)) return undefined;
  // `next build` imports the module to collect pages; the runtime builds its own store.
  if (env.NEXT_PHASE === "phase-production-build") return undefined;
  if (shared) return shared;
  const url = env.VALKEY_URL;
  const password = env.VALKEY_USER_FRONTEND;
  if (!url || !password) {
    throw new Error("server-side sessions need VALKEY_URL and VALKEY_USER_FRONTEND (or FEATURE_SERVER_SIDE_SESSIONS=off)");
  }
  const client = new Valkey(url, { username: "frontend", password, lazyConnect: true, enableReadyCheck: false, maxRetriesPerRequest: 2 });
  shared = new ValkeySessionStore(client, new SessionCipher(env.AUTH0_SESSION_SECRET ?? ""));
  return shared;
}
