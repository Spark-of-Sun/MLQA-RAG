"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef } from "react";

/** `GET /v1/onboarding/status` (task 23.3, R-13.5, R-71.1): states only. */
interface Status {
  membership: { role: string; status: string; active: boolean } | null;
  organization: { status: string } | null;
  workspace: { status: string } | null;
}

const INTERVAL_MS = 15_000;

function key(s: Status): string {
  return JSON.stringify([s.membership?.status, s.membership?.active, s.organization?.status, s.workspace?.status]);
}

/**
 * Polls the onboarding status while the awaiting-approval page is open and refreshes the page when the state
 * changes (approved, rejected, suspended), so the user does not have to press "Check again". Renders nothing.
 * Stops on 404 (the route's feature is off) or 401, and pauses while the tab is hidden.
 */
export function StatusPoller() {
  const router = useRouter();
  const last = useRef<string | null>(null);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function poll() {
      if (stopped) return;
      if (document.visibilityState === "visible") {
        try {
          const response = await fetch("/api/backend/onboarding/status", { cache: "no-store" });
          if (response.status === 404 || response.status === 401) {
            stopped = true;
            return;
          }
          if (response.ok) {
            const now = key((await response.json()) as Status);
            if (last.current !== null && now !== last.current) {
              stopped = true;
              router.refresh();
              return;
            }
            last.current = now;
          }
        } catch {
          // Network trouble: try again on the next tick.
        }
      }
      timer = setTimeout(() => void poll(), INTERVAL_MS);
    }

    void poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [router]);

  return null;
}
