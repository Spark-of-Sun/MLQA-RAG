"use client";

import { useEffect, useState } from "react";

import { Alert, Button, ErrorAlert } from "@/components/ui";
import { Input, Label } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";
import { formatTokens } from "@/lib/format";

type Limits = Record<string, number | null>;

/** `GET /v1/org/quotas` (not in §15): the organization ceiling and each workspace's limits and usage. */
interface OrgQuotas {
  ceiling: Limits;
  workspaces: {
    workspace_id: string;
    membership_id: string | null;
    limits: Limits;
    tenant_limits: Limits;
    usage: { tenants?: number; tokens?: number };
  }[];
}

const WORKSPACE_FIELDS: [string, string][] = [
  ["queries_per_minute", "Questions per minute"],
  ["queries_per_day", "Questions per day"],
  ["uploads_per_day", "Uploads per day"],
  ["llm_tokens_per_day", "Model tokens per day"],
  ["storage_bytes", "Storage (bytes)"],
];
const TENANT_FIELDS = WORKSPACE_FIELDS.filter(([k]) => k !== "storage_bytes");

function toText(limits: Limits): Record<string, string> {
  return Object.fromEntries(Object.entries(limits).map(([k, v]) => [k, v === null ? "" : String(v)]));
}

function toLimits(text: Record<string, string>, fields: [string, string][]): Limits | null {
  const out: Limits = {};
  for (const [k] of fields) {
    const raw = (text[k] ?? "").trim();
    if (raw === "") out[k] = null;
    else if (/^\d+$/.test(raw) && Number(raw) > 0) out[k] = Number(raw);
    else return null;
  }
  return out;
}

/**
 * The quota editor in the admin drawer (R-64.1, R-64.2): limits for the admin's workspace and for each of its
 * members, never above the organization ceiling. Empty means no limit of its own (the ceiling still applies).
 * Saving needs a fresh sign-in.
 */
export function AdminQuotas({ membershipId }: { membershipId: string }) {
  const [data, setData] = useState<OrgQuotas | null>(null);
  const [ws, setWs] = useState<Record<string, string>>({});
  const [tenant, setTenant] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | Failure | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    api.get<OrgQuotas>("org/quotas").then(
      (d) => {
        if (!live) return;
        setData(d);
        const row = d.workspaces.find((w) => w.membership_id === membershipId);
        if (row) {
          setWs(toText(row.limits));
          setTenant(toText(row.tenant_limits));
        }
      },
      (e: unknown) => { if (live) setError(failure(e)); },
    );
    return () => { live = false; };
  }, [membershipId]);

  async function save() {
    const workspace = toLimits(ws, WORKSPACE_FIELDS);
    const member = toLimits(tenant, TENANT_FIELDS);
    if (!workspace || !member) {
      setError("Limits must be positive whole numbers, or empty for no limit.");
      return;
    }
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      await api.put(`org/admins/${membershipId}/quotas`, { workspace, tenant: member });
      setSaved(true);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  if (!data) return error ? <div className="mt-4"><ErrorAlert error={error} /></div> : null;
  const row = data.workspaces.find((w) => w.membership_id === membershipId);
  if (!row) return null;
  const ceiling = (k: string) => (data.ceiling[k] === null || data.ceiling[k] === undefined ? "no ceiling" : `ceiling ${String(data.ceiling[k])}`);
  return (
    <section className="mt-5 border-t border-ink-100 pt-4" aria-labelledby="admin-quotas">
      <h3 id="admin-quotas" className="text-xs font-semibold tracking-wide text-ink-500 uppercase">Quotas</h3>
      {row.usage.tokens !== undefined && (
        <p className="mt-1 text-xs text-ink-500">Model tokens used so far: {formatTokens(row.usage.tokens)}</p>
      )}
      <div className="mt-2 grid grid-cols-2 gap-x-4 gap-y-2">
        <p className="text-sm font-medium text-ink-800">Workspace</p>
        <p className="text-sm font-medium text-ink-800">Each member</p>
        {WORKSPACE_FIELDS.map(([k, label]) => (
          <div key={k} className="contents">
            <div>
              <Label className="block text-xs" htmlFor={`ws-${k}`}>{label} ({ceiling(k)})</Label>
              <Input id={`ws-${k}`} inputMode="numeric" className="mt-0.5 w-full" value={ws[k] ?? ""}
                onChange={(e) => { setWs({ ...ws, [k]: e.target.value }); }} />
            </div>
            <div>
              {k !== "storage_bytes" && (
                <>
                  <Label className="block text-xs" htmlFor={`t-${k}`}>{label}</Label>
                  <Input id={`t-${k}`} inputMode="numeric" className="mt-0.5 w-full" value={tenant[k] ?? ""}
                    onChange={(e) => { setTenant({ ...tenant, [k]: e.target.value }); }} />
                </>
              )}
            </div>
          </div>
        ))}
      </div>
      <Button className="mt-3" busy={busy} onClick={() => void save()}>Save quotas</Button>
      <div className="mt-2" aria-live="polite">
        <ErrorAlert error={error} />
        {saved && <Alert tone="green">Quotas saved.</Alert>}
      </div>
    </section>
  );
}
