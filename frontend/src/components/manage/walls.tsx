"use client";

import { useCallback, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Button, ErrorAlert, Modal, Spinner } from "@/components/ui";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label, NativeSelect } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";
import type { MemberRow } from "@/lib/types";

/** `GET /v1/workspace/walls` for the admin (R-6.9): the workspace's walls, never one on the admin themselves. */
interface Wall {
  id: string;
  matter_id: string;
  matter_label: string;
  matter_kind: "matter" | "patient";
  user_id: string;
  reason_code: string;
  effective_from: string;
  lifted_at: string | null;
  lift_request_id: string | null;
  lift_request_state: string | null;
}

const OPEN = new Set(["requested", "approved", "waiting", "executable"]);

// Why a lift is asked for: a token sent as the `wall_lift` request's reason code (audit metadata, R-60.5).
const LIFT_REASONS = {
  conflict_resolved: "The conflict is resolved",
  client_consent: "Informed client consent",
  matter_closed: "The matter is closed",
  wall_in_error: "The wall was created in error",
  other: "Other",
} as const;
type LiftReason = keyof typeof LIFT_REASONS;

function words(code: string): string {
  return code.replaceAll("_", " ");
}

function LiftDialog({ wall, who, onDone, onClose }: { wall: Wall; who: string; onDone: () => Promise<void>; onClose: () => void }) {
  const [reason, setReason] = useState<LiftReason | "">("");
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit() {
    if (!reason) return;
    setError(null);
    setBusy(true);
    try {
      // Lifting is never instant: a `wall_lift` governance request with a second approver and a wait (R-6.7).
      await api.post("governance-requests", { kind: "wall_lift", target_id: wall.id, reason_code: reason });
      await onDone();
      onClose();
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={`Request to lift the wall on ${who}`} onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
        <p className="text-sm text-ink-700">
          {wall.matter_label}: the Super Admin must approve, and the lift takes effect after the waiting period.
          {" "}{who} is told when it does.
        </p>
        <div className="space-y-1">
          <Label htmlFor="lift-reason">Reason</Label>
          <NativeSelect id="lift-reason" required value={reason}
            onChange={(e) => { setReason(e.target.value as LiftReason | ""); }}>
            <option value="">Choose a reason…</option>
            {(Object.keys(LIFT_REASONS) as LiftReason[]).map((k) => <option key={k} value={k}>{LIFT_REASONS[k]}</option>)}
          </NativeSelect>
        </div>
        {error && <ErrorAlert error={error} />}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>Cancel</Button>
          <Button type="submit" busy={busy} disabled={!reason}>Request lift</Button>
        </div>
      </form>
    </Modal>
  );
}

/**
 * Ethical walls with the lift workflow (blueprint 17.2 Manage Tenants, R-81.4). A wall works from the walled
 * person's next request; lifting it is a two-person decision. `canLift` is the `governance_requests` feature.
 */
export function Walls({ canLift }: { canLift: boolean }) {
  const [walls, setWalls] = useState<Wall[] | null>(null);
  const [names, setNames] = useState<Map<string, string>>(new Map());
  const [error, setError] = useState<string | Failure | null>(null);
  const [lifting, setLifting] = useState<Wall | null>(null);

  const load = useCallback(async () => {
    try {
      const [rows, members] = await Promise.all([
        api.get<Wall[]>("workspace/walls"),
        api.get<MemberRow[]>("workspace/tenants").catch(() => [] as MemberRow[]),
      ]);
      setWalls(rows);
      setNames(new Map(members.map((m) => [m.user_id, m.name || m.email || "Member"])));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const who = (w: Wall) => names.get(w.user_id) ?? "a former member";

  return (
    <Card>
      <CardHeader>
        <CardTitle>Ethical walls</CardTitle>
        <CardDescription>
          A walled person sees nothing of the matter, including documents they own. They are told only that they have no
          access. Create walls from Matters above.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {error && <ErrorAlert error={error} />}
        {walls === null && !error ? (
          <Spinner label="Loading…" />
        ) : walls?.length === 0 ? (
          <p className="text-sm text-ink-500">No walls in this workspace.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-ink-100 text-xs text-ink-500">
                <tr>
                  <th className="py-2 pr-3 font-medium">Person</th>
                  <th className="px-3 py-2 font-medium">Matter</th>
                  <th className="px-3 py-2 font-medium">Reason</th>
                  <th className="px-3 py-2 font-medium">Since</th>
                  <th className="px-3 py-2 font-medium">State</th>
                  <th className="py-2 pl-3" />
                </tr>
              </thead>
              <tbody className="divide-y divide-ink-100">
                {walls?.map((w) => {
                  const pending = w.lift_request_state !== null && OPEN.has(w.lift_request_state);
                  return (
                    <tr key={w.id}>
                      <td className="py-2 pr-3 text-ink-900">{who(w)}</td>
                      <td className="px-3 py-2 text-ink-700">{w.matter_label}</td>
                      <td className="px-3 py-2 text-ink-700">{words(w.reason_code)}</td>
                      <td className="px-3 py-2 text-xs text-ink-500"><LocalTime iso={w.effective_from} /></td>
                      <td className="px-3 py-2 text-xs text-ink-700">
                        {w.lifted_at ? <>Lifted <LocalTime iso={w.lifted_at} /></> : pending ? `Lift ${w.lift_request_state ?? ""}` : "In force"}
                      </td>
                      <td className="py-2 pl-3 text-right">
                        {canLift && !w.lifted_at && !pending && (
                          <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => { setLifting(w); }}>
                            Request lift
                          </Button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </CardContent>
      {lifting && (
        <LiftDialog wall={lifting} who={who(lifting)} onDone={load} onClose={() => { setLifting(null); }} />
      )}
    </Card>
  );
}
