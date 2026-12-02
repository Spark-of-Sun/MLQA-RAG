"use client";

import { Download } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { Button, ErrorAlert } from "@/components/ui";
import { api, failure, type Failure } from "@/lib/api-client";

/** `POST /v1/exports` and `GET /v1/exports/{id}` (§15.7, R-62.4): the caller's own data only. */
interface Export {
  id: string;
  state: "queued" | "running" | "ready" | "failed" | "expired";
  download_url?: string;
}

const POLL_MS = 2000;

/**
 * "Export my data" on the audit page: your own audit history and answers as one JSON file, prepared in the
 * background and downloaded through a short-lived link. Starting an export needs a fresh sign-in (step-up); after it,
 * press the button again.
 */
export function ExportButton() {
  const [state, setState] = useState<Export["state"] | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const timer = useRef<number | null>(null);

  function poll(id: string) {
    api.get<Export>(`exports/${id}`).then(
      (e) => {
        setState(e.state);
        if (e.state === "ready" && e.download_url) {
          window.location.assign(e.download_url);
        } else if (e.state === "queued" || e.state === "running") {
          timer.current = window.setTimeout(() => { poll(id); }, POLL_MS);
        } else {
          if (e.state === "failed") setError("The export could not be prepared. Try again.");
        }
      },
      (e: unknown) => {
        setError(failure(e));
        setState(null);
      },
    );
  }

  useEffect(() => {
    return () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    };
  }, []);

  async function start() {
    setError(null);
    try {
      const e = await api.post<Export>("exports");
      setState(e.state);
      poll(e.id);
    } catch (e) {
      setError(failure(e));
    }
  }

  const working = state === "queued" || state === "running";
  return (
    <div className="flex flex-col items-end gap-2">
      <Button variant="secondary" busy={working} onClick={() => void start()}>
        <Download className="size-4" aria-hidden /> {working ? "Preparing export…" : "Export my data"}
      </Button>
      {error && <ErrorAlert error={error} />}
    </div>
  );
}
