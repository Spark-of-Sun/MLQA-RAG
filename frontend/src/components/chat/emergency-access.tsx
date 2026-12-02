"use client";

import { Siren } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { Alert, Button, ErrorAlert, Modal } from "@/components/ui";
import { Input, Label, NativeSelect, Textarea } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";

/** `GET /v1/access/emergency` for a tenant: their own exceptions (task 23.4, R-75.2). */
interface Exception {
  id: string;
  matter_id: string;
  matter_label: string;
  reason_code: string;
  state: string;
  created_at: string;
  expires_at: string;
}

// The fixed list (identity.scope_admin.EMERGENCY_REASONS, R-7.2).
const REASONS = {
  treatment_emergency: "Treatment emergency",
  urgent_care_continuity: "Urgent continuity of care",
  other: "Other",
} as const;
type ReasonCode = keyof typeof REASONS;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function remaining(iso: string, now: number): string {
  const ms = Math.max(0, new Date(iso).getTime() - now);
  const m = Math.floor(ms / 60000);
  const s = Math.floor((ms % 60000) / 1000);
  return `${String(m)}:${String(s).padStart(2, "0")}`;
}

function RequestDialog({ onDone, onClose }: { onDone: () => Promise<void>; onClose: () => void }) {
  const [matter, setMatter] = useState("");
  const [reason, setReason] = useState<ReasonCode | "">("");
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit() {
    if (!reason || !UUID.test(matter.trim())) return;
    setError(null);
    setBusy(true);
    try {
      await api.post("access/emergency", { matter_id: matter.trim(), reason_code: reason, note: note.trim() });
      await onDone();
      onClose();
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title="Emergency access" onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
        <Alert tone="amber">
          Emergency access lasts 60 minutes, allows reading and questions only, and is limited per day. Your admin is
          told at once, every question is flagged for review and the access is reviewed afterwards.
        </Alert>
        <div className="space-y-1">
          <Label htmlFor="emergency-matter">Patient or matter ID</Label>
          <Input id="emergency-matter" required value={matter} placeholder="The ID your admin or the chart shows"
            onChange={(e) => { setMatter(e.target.value); }} />
        </div>
        <div className="space-y-1">
          <Label htmlFor="emergency-reason">Reason</Label>
          <NativeSelect id="emergency-reason" required value={reason}
            onChange={(e) => { setReason(e.target.value as ReasonCode | ""); }}>
            <option value="">Choose a reason…</option>
            {(Object.keys(REASONS) as ReasonCode[]).map((k) => <option key={k} value={k}>{REASONS[k]}</option>)}
          </NativeSelect>
        </div>
        <div className="space-y-1">
          <Label htmlFor="emergency-note">Note</Label>
          <Textarea id="emergency-note" rows={3} maxLength={2000} value={note}
            onChange={(e) => { setNote(e.target.value); }} />
        </div>
        {error && <ErrorAlert error={error} />}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="danger" busy={busy} disabled={!reason || !UUID.test(matter.trim())}>
            Start emergency access
          </Button>
        </div>
      </form>
    </Modal>
  );
}

/**
 * The emergency-access panel for tenants in medical workspaces (blueprint 5.7, 17.2; R-7, R-75.2): request an
 * exception with a reason code from the fixed list and a note, see the 60-minute countdown and end it early. The
 * server decides whether the workspace allows it (`emergency_access`); otherwise the request answers 404.
 */
export function EmergencyAccess() {
  const [rows, setRows] = useState<Exception[]>([]);
  const [error, setError] = useState<string | Failure | null>(null);
  const [asking, setAsking] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const load = useCallback(async () => {
    try {
      setRows(await api.get<Exception[]>("access/emergency"));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const active = rows.filter((r) => r.state === "active" && new Date(r.expires_at).getTime() > now);

  useEffect(() => {
    if (active.length === 0) return;
    const t = setInterval(() => { setNow(Date.now()); }, 1000);
    return () => { clearInterval(t); };
  }, [active.length]);

  async function end(id: string) {
    setError(null);
    try {
      await api.post(`access/emergency/${id}/end`);
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  return (
    <div className="space-y-2 border-b border-ink-100 px-6 py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex items-center gap-2 text-xs text-ink-500">
          <Siren className="size-4" aria-hidden />
          Emergency access to a patient you have no grant for
        </span>
        <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => { setAsking(true); }}>
          Request emergency access
        </Button>
      </div>
      <div aria-live="polite" className="space-y-2">
        {error && <ErrorAlert error={error} />}
        {active.map((r) => (
          <Alert key={r.id} tone="amber">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span>
                Emergency access to {r.matter_label}: <span className="tabular-nums">{remaining(r.expires_at, now)}</span> left
              </span>
              <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => void end(r.id)}>End now</Button>
            </div>
          </Alert>
        ))}
      </div>
      {asking && <RequestDialog onDone={load} onClose={() => { setAsking(false); }} />}
    </div>
  );
}
