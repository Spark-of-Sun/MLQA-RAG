"use client";

import { Laptop, LogOut } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Alert, Badge, Card, ConfirmButton, ErrorAlert, Spinner } from "@/components/ui";
import { ApiError, errorInfoOf, failure, type Failure } from "@/lib/api-client";

/** One row of `GET /api/account/sessions` (task 23.3): a handle, never the session ID or a token. */
interface SessionRow {
  handle: string;
  createdAt: number;
  lastSeen: number;
  agent: string | null;
  current: boolean;
}

const BASE = "/api/account/sessions";

/** The BFF's own session routes (not /api/backend): same-origin fetch, errors as `ApiError` for `<ErrorAlert>`. */
async function call<T>(method: "GET" | "DELETE", path = ""): Promise<T> {
  const response = await fetch(`${BASE}${path}`, { method, cache: "no-store", headers: { accept: "application/json" } });
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const info = errorInfoOf(body, response, `${method} ${BASE}${path}`);
    throw new ApiError(response.status, info.detail ?? `Request failed (${response.status}).`, info);
  }
  return body as T;
}

function iso(seconds: number): string {
  return new Date(seconds * 1000).toISOString();
}

function signOutHere() {
  // This browser's session is gone; the logout route clears the cookie and ends the Auth0 session too.
  window.location.assign("/auth/logout");
}

/** Active sessions with per-session sign-out and "sign out everywhere" (R-20.4, R-23, R-81.5). */
export function Sessions() {
  const [rows, setRows] = useState<SessionRow[] | null>(null);
  const [error, setError] = useState<Failure | null>(null);
  const [warning, setWarning] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setRows((await call<{ sessions: SessionRow[] }>("GET")).sessions);
      setError(null);
    } catch (e) {
      setError(failure(e, "Could not load your sessions"));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function endOne(row: SessionRow) {
    try {
      const result = await call<{ current: boolean }>("DELETE", `/${encodeURIComponent(row.handle)}`);
      if (result.current) {
        signOutHere();
        return;
      }
      await load();
    } catch (e) {
      setError(failure(e, "Could not sign out that session"));
    }
  }

  async function endAll() {
    try {
      const result = await call<{ revoked: boolean; provider_sessions_ended: boolean | null }>("DELETE");
      if (!result.revoked || result.provider_sessions_ended === false) {
        setWarning(
          "Your sessions here were signed out, but the sign-in provider could not confirm that every other sign-in ended. " +
            "Sign in again and retry, or contact your administrator.",
        );
        setRows([]);
        return;
      }
      signOutHere();
    } catch (e) {
      setError(failure(e, "Could not sign out everywhere"));
    }
  }

  return (
    <Card className="p-6">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Laptop className="size-4 text-ink-500" aria-hidden />
          <h2 className="text-sm font-semibold text-ink-900">Active sessions</h2>
        </div>
        {rows && rows.length > 0 && (
          <ConfirmButton label="Sign out everywhere" confirmLabel="Confirm: sign out everywhere" onConfirm={endAll} />
        )}
      </div>
      <p className="mt-1 text-xs text-ink-500">
        Browsers signed in to your account. Signing out everywhere also ends open answers and your sign-in at the provider.
      </p>
      <div className="mt-4 space-y-3">
        {warning && <Alert tone="amber">{warning}</Alert>}
        {error && <ErrorAlert error={error} />}
        {rows === null ? (
          !error && <Spinner label="Loading…" />
        ) : rows.length === 0 ? (
          <p className="text-sm text-ink-600">No active sessions.</p>
        ) : (
          <ul className="divide-y divide-ink-100 rounded-lg border border-ink-100">
            {rows.map((row) => (
              <li key={row.handle} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
                <div>
                  <p className="flex items-center gap-2 text-ink-800">
                    {row.agent ?? "Unknown device"}
                    {row.current && <Badge tone="blue">This browser</Badge>}
                  </p>
                  <p className="text-xs text-ink-500">
                    Signed in <LocalTime iso={iso(row.createdAt)} /> · last active <LocalTime iso={iso(row.lastSeen)} />
                  </p>
                </div>
                <ConfirmButton
                  label="Sign out"
                  confirmLabel="Confirm sign out"
                  variant="secondary"
                  onConfirm={() => endOne(row)}
                />
              </li>
            ))}
          </ul>
        )}
      </div>
      <p className="mt-3 flex items-center gap-1 text-xs text-ink-400">
        <LogOut className="size-3" aria-hidden /> A signed-out browser must sign in again on its next request.
      </p>
    </Card>
  );
}
