"use client";

import { useCallback, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Alert, Button, ErrorAlert } from "@/components/ui";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label, Textarea } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";

/** `GET /v1/workspace/break-glass` (task 23.4): the admin's sessions of the last 30 days. */
interface Session {
  id: string;
  state: string;
  reason?: string;
  created_at?: string;
  expires_at: string;
  revoked_at?: string | null;
}

/**
 * Break-glass sessions (blueprint 17.2 Manage Tenants, R-81.4): a time-boxed session in which the admin may read
 * members' private documents, once a `private_read_enable` request has been executed for the workspace. Starting one
 * needs a fresh step-up sign-in (the client follows the gateway's challenge). Active and recent sessions are listed
 * with their expiry; each one is audited and expires on its own.
 */
export function BreakGlassPanel() {
  const [reason, setReason] = useState("");
  const [sessions, setSessions] = useState<Session[]>([]);
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setSessions(await api.get<Session[]>("workspace/break-glass"));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function start() {
    setError(null);
    setBusy(true);
    try {
      await api.post<Session>("workspace/break-glass", { reason: reason.trim() });
      setReason("");
      await load();
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  async function end(id: string) {
    setError(null);
    try {
      await api.post(`workspace/break-glass/${id}/end`);
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  const active = sessions.filter((s) => s.state === "active");
  const recent = sessions.filter((s) => s.state !== "active");
  return (
    <Card>
      <CardHeader>
        <CardTitle>Break-glass sessions</CardTitle>
        <CardDescription>
          A short session for reading members&apos; private documents, available only after private reading has been
          approved for this workspace. Every session is recorded in the audit trail.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); void start(); }}>
          <Label htmlFor="break-glass-reason">Reason</Label>
          <Textarea id="break-glass-reason" rows={2} value={reason} minLength={10} maxLength={2000}
            onChange={(e) => { setReason(e.target.value); }} />
          <Button type="submit" variant="danger" busy={busy} disabled={reason.trim().length < 10}>Start session</Button>
        </form>
        <div aria-live="polite" className="space-y-2">
          {error && <ErrorAlert error={error} />}
          {active.map((s) => (
            <Alert key={s.id} tone="amber">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span>Session active until <LocalTime iso={s.expires_at} /></span>
                <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => void end(s.id)}>End now</Button>
              </div>
            </Alert>
          ))}
        </div>
        {recent.length > 0 && (
          <div>
            <h3 className="text-xs font-semibold tracking-wide text-ink-500 uppercase">Recent sessions (30 days)</h3>
            <ul className="mt-2 divide-y divide-ink-100 text-sm">
              {recent.map((s) => (
                <li key={s.id} className="flex flex-wrap justify-between gap-2 py-1.5">
                  <span className="text-ink-700"><LocalTime iso={s.created_at} /></span>
                  <span className="text-xs text-ink-500">
                    {s.state === "revoked" ? <>Ended <LocalTime iso={s.revoked_at} /></> : <>Expired <LocalTime iso={s.expires_at} /></>}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
