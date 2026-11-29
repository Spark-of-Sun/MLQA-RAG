"use client";

import { useSyncExternalStore } from "react";

import { formatInstant, formatUtc, parseInstant, type TimeFormat } from "@/lib/format";

// One shared browser clock for every <LocalTime>: the browser's time zone and "now". It is re-read every minute and
// when the tab becomes visible again, so relative times stay current and a zone change (travel, OS setting) shows up.
// The server snapshot is null: server-rendered HTML and the hydration pass show the UTC placeholder, and the local
// text appears right after, so the server's zone is never used and hydration never mismatches.
interface Clock {
  zone: string;
  now: number;
}

let clock: Clock | null = null;
const listeners = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;

function read(): Clock {
  return { zone: Intl.DateTimeFormat().resolvedOptions().timeZone, now: Date.now() };
}

function tick() {
  clock = read();
  for (const l of listeners) l();
}

function onVisibility() {
  if (document.visibilityState === "visible") tick();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  if (listeners.size === 1) {
    clock = read(); // the first subscriber after a quiet spell gets a fresh clock (React re-checks the snapshot)
    timer = setInterval(tick, 60_000);
    document.addEventListener("visibilitychange", onVisibility);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    }
  };
}

function getSnapshot(): Clock {
  return (clock ??= read());
}

function getServerSnapshot(): null {
  return null;
}

/** A UTC instant from the API, shown in the viewer's local zone ("Nov 29, 2026, 7:21 AM GMT+5:30"); the tooltip
 * shows the exact UTC time. `empty` is shown when there is no timestamp. */
export function LocalTime({
  iso,
  format = "datetime",
  empty = "—",
  className,
}: {
  iso: string | null | undefined;
  format?: TimeFormat;
  empty?: string;
  className?: string;
}) {
  const c = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  if (!iso) return <>{empty}</>;
  const at = parseInstant(iso);
  if (Number.isNaN(at.getTime())) return <>{iso}</>;
  return (
    <time dateTime={at.toISOString()} title={formatUtc(iso, true)} className={className}>
      {c ? formatInstant(iso, format, c.zone, c.now) : formatUtc(iso)}
    </time>
  );
}
