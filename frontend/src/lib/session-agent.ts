// Server only (task 23.3): record the coarse device label of the current server-side session, so the account page's
// active-sessions list can say "Firefox on Linux". Called from `requireMe`, which already holds the session; the
// label is written once per session (SET NX) and once per process per handle. Best effort: a failure changes nothing.
import { headers } from "next/headers";

import type { SessionData } from "@auth0/nextjs-auth0/types";

import { HANDLE_FIELD, coarseAgent, sessionStoreFromEnv } from "@/lib/session-store";

const noted = new Set<string>();
const NOTED_MAX = 10_000;

export async function noteSessionAgent(session: SessionData): Promise<void> {
  const handle = session[HANDLE_FIELD];
  if (typeof handle !== "string" || noted.has(handle)) return;
  try {
    const store = sessionStoreFromEnv();
    if (!store) return;
    await store.noteAgent(handle, coarseAgent((await headers()).get("user-agent")));
    if (noted.size >= NOTED_MAX) noted.clear();
    noted.add(handle);
  } catch {
    // Valkey down or no request scope: the session simply shows no device label.
  }
}
