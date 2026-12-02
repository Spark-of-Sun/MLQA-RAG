"use client";

import { Scale } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { Button, EmptyState, ErrorAlert, Modal, PageHeader, Spinner, StatusBadge } from "@/components/ui";
import { Input, NativeSelect } from "@/components/ui/input";
import { LocalTime } from "@/components/local-time";
import { api, failure, type Failure } from "@/lib/api-client";

interface RequestRow {
  id: string;
  kind: string;
  state: string;
  reason_code: string;
  target_type: string;
  target_id: string;
  created_at: string;
  wait_until: string | null;
  expires_at: string;
  approvals: number;
  approvals_required: number;
}

interface Decision {
  approver_kind: string;
  approver_role: string | null;
  decision: string;
  created_at: string;
}

interface RequestDetail extends RequestRow {
  executed_at: string | null;
  initiator_kind: string;
  decisions: Decision[];
  required_roles: Record<string, number>;
}

const KIND_LABEL: Record<string, string> = {
  successor_transfer: "Successor transfer",
  private_read_enable: "Enable admin private reading",
  wall_lift: "Lift an ethical wall",
  workspace_unseal: "Unseal a workspace",
  workspace_destroy: "Destroy a workspace",
  org_delete: "Delete the organization",
  org_key_destroy: "Destroy the organization keys",
  platform_destroy: "Platform-initiated destruction",
  owner_recovery: "Owner recovery",
  co_owner_set: "Add a co-owner",
};

// Kinds a customer can start, per role (R-73.1; identity/governance.py `RULES` checks the initiator role per kind).
// Organization-level kinds live under /governance for the Super Admin; admins start `wall_lift` and
// `private_read_enable` from /walls and the policy section of /manage-tenants (blueprint 17.1).
export const ORG_KINDS = [
  "successor_transfer",
  "wall_lift",
  "workspace_unseal",
  "workspace_destroy",
  "org_delete",
  "org_key_destroy",
  "co_owner_set",
] as const;
export const WORKSPACE_KINDS = ["wall_lift", "private_read_enable"] as const;

const TARGET_HINT: Record<string, string> = {
  wall_lift: "wall ID",
  private_read_enable: "workspace ID",
  co_owner_set: "member ID",
  org_delete: "organization ID",
  org_key_destroy: "organization ID",
};

const PATH = "governance-requests";
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Two people and a waiting window for every action here (blueprint 6.7). Starting, approving and rejecting need a
// fresh passkey sign-in; the server answers with a step-up challenge otherwise, and the client signs in again.
export function GovernanceCenter({
  title,
  subtitle = "Requests that need a second person and a waiting period. The person who starts a request can always cancel it.",
  kinds,
  defaultTarget = "",
  embedded = false,
}: {
  title: string;
  subtitle?: string;
  kinds: readonly string[];
  /** Prefilled target ID, for example the admin's own workspace for `private_read_enable`. */
  defaultTarget?: string;
  /** Inside another page: a section heading instead of the page header. */
  embedded?: boolean;
}) {
  const [rows, setRows] = useState<RequestRow[] | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [detail, setDetail] = useState<RequestDetail | null>(null);
  const [kind, setKind] = useState<string>(kinds[0] ?? "");
  const [target, setTarget] = useState(defaultTarget);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setRows(await api.get<RequestRow[]>(PATH));
    } catch (e) {
      setError(failure(e));
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  async function act(id: string, action: "approve" | "reject" | "cancel") {
    setError(null);
    try {
      await api.post(`${PATH}/${id}/${action}`);
      setDetail(null);
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  async function open(id: string) {
    setError(null);
    try {
      setDetail(await api.get<RequestDetail>(`${PATH}/${id}`));
    } catch (e) {
      setError(failure(e));
    }
  }

  async function start() {
    setError(null);
    if (!UUID_RE.test(target.trim())) {
      setError("Enter the target's ID (a UUID).");
      return;
    }
    setBusy(true);
    try {
      await api.post(PATH, { kind, target_id: target.trim(), reason_code: reason.trim().replaceAll(" ", "_") || "unspecified" });
      setTarget(defaultTarget);
      setReason("");
      await load();
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div>
      {embedded ? (
        <div className="mb-2">
          <h2 className="font-semibold text-ink-950">{title}</h2>
          <p className="mt-0.5 text-sm text-ink-500">{subtitle}</p>
        </div>
      ) : (
        <PageHeader title={title} subtitle={subtitle} />
      )}
      {error && <ErrorAlert error={error} />}
      <form className="mt-4 flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); void start(); }}>
        <NativeSelect value={kind} aria-label="Request kind"
          onChange={(e) => { setKind(e.target.value); }}>
          {kinds.map((k) => <option key={k} value={k}>{KIND_LABEL[k]}</option>)}
        </NativeSelect>
        <label className="flex-1 text-sm">
          <span className="text-ink-700">Target ID</span>
          <Input className="mt-1" value={target} maxLength={36}
            onChange={(e) => { setTarget(e.target.value); }} placeholder={TARGET_HINT[kind] ?? "workspace ID"} />
        </label>
        <label className="flex-1 text-sm">
          <span className="text-ink-700">Reason code</span>
          <Input className="mt-1" value={reason} maxLength={60}
            onChange={(e) => { setReason(e.target.value); }} />
        </label>
        <Button type="submit" disabled={busy}>Start request</Button>
      </form>
      {rows === null ? <Spinner label="Loading requests" /> : rows.length === 0 ? (
        <EmptyState icon={<Scale aria-hidden />} title="No governance requests" />
      ) : (
        <table className="mt-4 w-full text-sm">
          <thead><tr className="text-left text-ink-500"><th className="py-2">Request</th><th>Reason</th><th>Approvals</th><th>Wait until</th><th>Expires</th><th>State</th><th /></tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.id} className="border-t border-ink-100">
                <td className="py-2"><button type="button" className="text-left font-medium text-ink-900 underline-offset-2 hover:underline"
                  onClick={() => void open(r.id)}>{KIND_LABEL[r.kind] ?? r.kind}</button>
                  <div className="text-xs text-ink-500">{r.target_type} {r.target_id}</div></td>
                <td>{r.reason_code.replaceAll("_", " ")}</td>
                <td className="tabular-nums">{r.approvals} of {r.approvals_required}</td>
                <td><LocalTime iso={r.wait_until} /></td>
                <td><LocalTime iso={r.expires_at} /></td>
                <td><StatusBadge status={r.state} /></td>
                <td className="space-x-1 text-right whitespace-nowrap">
                  {r.state === "requested" && <>
                    <Button variant="secondary" onClick={() => void act(r.id, "approve")}>Approve</Button>
                    <Button variant="ghost" onClick={() => void act(r.id, "reject")}>Reject</Button>
                  </>}
                  {["requested", "approved", "waiting", "executable"].includes(r.state) &&
                    <Button variant="ghost" onClick={() => void act(r.id, "cancel")}>Cancel</Button>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {detail && (
        <Modal title={KIND_LABEL[detail.kind] ?? detail.kind} onClose={() => { setDetail(null); }}>
          <dl className="grid grid-cols-2 gap-2 text-sm">
            <dt className="text-ink-500">State</dt><dd><StatusBadge status={detail.state} /></dd>
            <dt className="text-ink-500">Approvals</dt><dd className="tabular-nums">{detail.approvals} of {detail.approvals_required}</dd>
            <dt className="text-ink-500">Required roles</dt>
            <dd>{Object.entries(detail.required_roles).map(([role, n]) => `${n} × ${role.replaceAll("_", " ")}`).join(", ") || "none"}</dd>
            <dt className="text-ink-500">Wait until</dt><dd><LocalTime iso={detail.wait_until} /></dd>
            <dt className="text-ink-500">Expires</dt><dd><LocalTime iso={detail.expires_at} /></dd>
          </dl>
          <ul className="mt-3 space-y-1 text-sm">
            {detail.decisions.map((d, i) => (
              <li key={i}>{d.decision} by {d.approver_kind}{d.approver_role ? ` (${d.approver_role.replaceAll("_", " ")})` : ""} at <LocalTime iso={d.created_at} /></li>
            ))}
          </ul>
        </Modal>
      )}
    </div>
  );
}
