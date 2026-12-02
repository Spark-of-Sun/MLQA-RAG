"use client";

import { Archive } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Alert, Button, Card, ConfirmButton, EmptyState, ErrorAlert, Spinner } from "@/components/ui";
import { NativeSelect } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";
import { formatBytes } from "@/lib/format";
import type { Me, MemberRow } from "@/lib/types";

/** `GET /v1/workspace/held-documents` (task 23.5): metadata only, never a title, file name or text. */
interface HeldDocument {
  id: string;
  size_bytes: number;
  created_at: string;
  matter_id: string | null;
  matter_label: string | null;
  legal_hold: boolean;
}

function Row({ doc, tenants, onDone }: { doc: HeldDocument; tenants: MemberRow[]; onDone: (message: string) => Promise<void> }) {
  const [target, setTarget] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | Failure | null>(null);

  async function reassign() {
    setBusy(true);
    setError(null);
    try {
      await api.post(`workspace/held-documents/${doc.id}/reassign`, { user_id: target });
      await onDone("Document reassigned. The new owner can see it in their library.");
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    setError(null);
    try {
      // Step-up: the client follows the gateway's challenge to a fresh sign-in.
      await api.del(`workspace/held-documents/${doc.id}`);
      await onDone("Document deleted. Its key was destroyed, so it can never be read again.");
    } catch (e) {
      setError(failure(e));
    }
  }

  return (
    <tr className="align-top">
      <td className="px-5 py-3 font-mono text-xs text-ink-700">{doc.id}</td>
      <td className="px-3 py-3 text-xs text-ink-700">{formatBytes(doc.size_bytes)}</td>
      <td className="px-3 py-3 text-xs text-ink-500"><LocalTime iso={doc.created_at} /></td>
      <td className="px-3 py-3 text-xs text-ink-700">{doc.matter_label ?? "No matter"}</td>
      <td className="px-5 py-3">
        <div className="flex flex-wrap justify-end gap-2">
          <NativeSelect
            aria-label="Reassign to"
            value={target}
            onChange={(e) => { setTarget(e.target.value); }}
            className="w-48 text-xs"
          >
            <option value="">Reassign to…</option>
            {tenants.map((t) => (
              <option key={t.user_id} value={t.user_id}>
                {t.name || t.email}
              </option>
            ))}
          </NativeSelect>
          <Button variant="secondary" className="px-2.5 py-1.5 text-xs" disabled={!target} busy={busy} onClick={() => void reassign()}>
            Reassign
          </Button>
          {doc.legal_hold ? (
            <span className="self-center text-xs text-amber-800">Legal hold: cannot be deleted</span>
          ) : (
            <ConfirmButton label="Delete" confirmLabel="Destroy key and delete?" onConfirm={remove} />
          )}
        </div>
        {error && <div className="mt-2"><ErrorAlert error={error} /></div>}
      </td>
    </tr>
  );
}

/**
 * The holding queue in Manage Tenants (blueprint 17.2, R-17.6, R-17.7, R-81.4): documents of removed members, as
 * metadata only. The admin reassigns one to another active member (on its matter, a member with a grant at its tier),
 * or deletes it, which destroys its document key; neither opens the document. Shown while `envelope_encryption` is on.
 */
export function HoldingQueue() {
  const [enabled, setEnabled] = useState(false);
  const [rows, setRows] = useState<HeldDocument[] | null>(null);
  const [tenants, setTenants] = useState<MemberRow[]>([]);
  const [error, setError] = useState<string | Failure | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    api.get<Me>("me").then(
      (me) => { setEnabled((me.features ?? []).includes("envelope_encryption")); },
      () => undefined,
    );
  }, []);

  const load = useCallback(async () => {
    try {
      setRows(await api.get<HeldDocument[]>("workspace/held-documents"));
      setTenants((await api.get<MemberRow[]>("workspace/tenants")).filter((t) => t.status === "active"));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    if (enabled) void load();
  }, [enabled, load]);

  if (!enabled) return null;

  async function done(message: string) {
    setNotice(message);
    await load();
  }

  return (
    <Card>
      <div className="border-b border-ink-100 px-5 py-3">
        <h2 className="font-semibold text-ink-950">Holding queue</h2>
        <p className="text-xs text-ink-500">
          Documents of removed members. You see their size, date and matter only, never their title or contents.
        </p>
      </div>
      <div className="space-y-2 px-5 pt-3">
        {error && <ErrorAlert error={error} />}
        {notice && <Alert tone="green">{notice}</Alert>}
      </div>
      {rows === null ? (
        <div className="p-6">
          <Spinner label="Loading…" />
        </div>
      ) : rows.length === 0 ? (
        <EmptyState icon={<Archive className="size-5" />} title="Nothing is held">
          When you remove a member, their private documents wait here for you to reassign or delete.
        </EmptyState>
      ) : (
        <table className="w-full text-left text-sm">
          <thead className="border-b border-ink-100 text-xs text-ink-500">
            <tr>
              <th className="px-5 py-3 font-medium">Document ID</th>
              <th className="px-3 py-3 font-medium">Size</th>
              <th className="px-3 py-3 font-medium">Added</th>
              <th className="px-3 py-3 font-medium">Matter</th>
              <th className="px-5 py-3" />
            </tr>
          </thead>
          <tbody className="divide-y divide-ink-100">
            {rows.map((d) => (
              <Row key={d.id} doc={d} tenants={tenants} onDone={done} />
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}
