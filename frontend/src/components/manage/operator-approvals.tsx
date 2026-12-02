"use client";

import { useCallback, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Button, Card, ErrorAlert, StatusBadge } from "@/components/ui";
import { ApiError, api, failure, type Failure } from "@/lib/api-client";

/** One operator JIT access request the caller decides (R-67.2, R-67.3): an opaque operator ID, never a name. */
interface AccessRequest {
  id: string;
  operator_id: string;
  plane: "control" | "content";
  reason: string;
  ticket_ref: string;
  state: string;
  requested_seconds: number | null;
  created_at: string;
  approved_at: string | null;
  starts_at: string | null;
  expires_at: string | null;
}

function hours(seconds: number | null): string {
  if (!seconds) return "";
  const h = seconds / 3600;
  return `${Number.isInteger(h) ? h : h.toFixed(1)} h`;
}

/**
 * Operator access approvals (R-81.4). `workspace`: content access to this workspace, decided by its admin;
 * `org`: control-plane metadata access, decided by the Super Admin. Hidden while the operator plane is off (404).
 * Approving needs a fresh sign-in; every decision is written to your audit log.
 */
export function OperatorApprovals({ scope }: { scope: "workspace" | "org" }) {
  const base = `${scope}/operator-access-requests`;
  const [rows, setRows] = useState<AccessRequest[] | null>(null);
  const [off, setOff] = useState(false);
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setRows(await api.get<AccessRequest[]>(base));
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) setOff(true);
      else setError(failure(e));
    }
  }, [base]);

  useEffect(() => {
    void load();
  }, [load]);

  async function decide(id: string, action: "approve" | "deny" | "revoke") {
    setBusy(id);
    setError(null);
    try {
      await api.post(`${base}/${id}/${action}`);
      await load();
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(null);
    }
  }

  if (off) return null;
  const what = scope === "org" ? "organization metadata (no documents or questions)" : "named documents or questions in this workspace";
  return (
    <Card className="p-5">
      <h3 className="text-base font-semibold text-ink-950">Operator access requests</h3>
      <p className="mt-1 text-sm text-ink-600">
        Onekami operators have no standing access. They ask for read-only, time-limited access to {what}; nothing
        happens unless you approve. You can end an active session at any time.
      </p>
      <div className="mt-3"><ErrorAlert error={error} /></div>
      {rows && rows.length === 0 && <p className="mt-3 text-sm text-ink-500">No requests.</p>}
      {rows && rows.length > 0 && (
        <ul className="mt-3 divide-y divide-ink-100">
          {rows.map((r) => (
            <li key={r.id} className="flex flex-wrap items-start justify-between gap-3 py-3">
              <div className="min-w-0 flex-1 text-sm">
                <div className="flex items-center gap-2">
                  <StatusBadge status={r.state} />
                  <span className="text-ink-700">Ticket {r.ticket_ref}</span>
                  <span className="text-xs text-ink-500">{hours(r.requested_seconds)}</span>
                </div>
                <p className="mt-1 whitespace-pre-wrap text-ink-600">{r.reason}</p>
                <p className="mt-1 text-xs text-ink-500">
                  Requested <LocalTime iso={r.created_at} />
                  {r.expires_at && <> · ends <LocalTime iso={r.expires_at} /></>}
                </p>
              </div>
              <div className="flex gap-2">
                {r.state === "requested" && (
                  <>
                    <Button disabled={busy === r.id} onClick={() => void decide(r.id, "approve")}>Approve</Button>
                    <Button variant="secondary" disabled={busy === r.id} onClick={() => void decide(r.id, "deny")}>Deny</Button>
                  </>
                )}
                {r.state === "active" && (
                  <Button variant="danger" disabled={busy === r.id} onClick={() => void decide(r.id, "revoke")}>End access</Button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
