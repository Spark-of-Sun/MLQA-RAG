"use client";

import { type ReactNode, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { AdminQuotas } from "@/components/manage/admin-quotas";
import { ErrorAlert, Modal, Spinner, StatusBadge } from "@/components/ui";
import { api, failure, type Failure } from "@/lib/api-client";
import { formatTokens } from "@/lib/format";

interface Transition {
  from_status: string | null;
  to_status: string;
  state_reason: string | null;
  actor_kind: string | null;
  at: string;
  source: "log" | "membership";
}

/** `GET /v1/org/admins/{id}` (§15.4, R-72.1): counts only, never a tenant's identity. */
interface AdminDetail {
  id: string;
  status: string;
  state_reason: string | null;
  owner_linked: boolean;
  created_at: string;
  decided_at: string | null;
  last_active: string | null;
  workspace_name: string;
  workspace_status: string;
  tenants: number;
  /** Sent only while the frozen `usage_counts` feature is on. */
  documents?: number;
  queries?: number;
  tokens_30d: number | null;
  usage_refreshed_at: string | null;
  history: Transition[];
}

const ACTOR: Record<string, string> = {
  member: "by the admin",
  approver: "by a Super Admin",
  system: "automatically",
  owner: "by an operator",
};

function words(code: string | null): string {
  return code ? code.replaceAll("_", " ") : "";
}

/** The admin drawer of Manage Admins (blueprint 17.2, R-81.3), opened from an admin's row. */
export function AdminDrawer({ id, title, onClose }: { id: string; title: string; onClose: () => void }) {
  const [detail, setDetail] = useState<AdminDetail | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);

  useEffect(() => {
    let live = true;
    api.get<AdminDetail>(`org/admins/${id}`).then(
      (d) => { if (live) setDetail(d); },
      (e: unknown) => { if (live) setError(failure(e)); },
    );
    return () => { live = false; };
  }, [id]);

  const rows: [string, ReactNode][] = detail
    ? [
        ["Workspace", `${detail.workspace_name} (${detail.workspace_status})`],
        ["Status", <StatusBadge key="s" status={detail.status} />],
        ["Members", detail.tenants],
        ...(detail.documents !== undefined ? [["Documents", detail.documents] as [string, ReactNode]] : []),
        ...(detail.queries !== undefined ? [["Questions", detail.queries] as [string, ReactNode]] : []),
        ["Tokens (30 days)", detail.tokens_30d === null ? "Not tracked yet" : formatTokens(detail.tokens_30d)],
        ["Last active", <LocalTime key="a" iso={detail.last_active} format="ago" empty="never" />],
        ["Requested", <LocalTime key="r" iso={detail.created_at} />],
        ...(detail.owner_linked ? [["Owner-linked", "Yes: its members are told"] as [string, ReactNode]] : []),
      ]
    : [];

  return (
    <Modal title={title} onClose={onClose}>
      {error && <ErrorAlert error={error} />}
      {!detail && !error && <Spinner label="Loading…" />}
      {detail && (
        <>
          <dl className="grid grid-cols-[9rem_1fr] gap-y-1.5 text-sm">
            {rows.map(([k, v]) => (
              <div key={k} className="contents">
                <dt className="text-ink-500">{k}</dt>
                <dd className="text-ink-900 tabular-nums">{v}</dd>
              </div>
            ))}
          </dl>
          <h3 className="mt-5 text-xs font-semibold tracking-wide text-ink-500 uppercase">Status history</h3>
          <ol className="mt-2 space-y-1.5 text-sm">
            {detail.history.map((t, i) => (
              <li key={`${t.at}-${String(i)}`} className="flex flex-wrap gap-x-2">
                <LocalTime iso={t.at} className="text-ink-500" />
                <span className="text-ink-900">
                  {t.from_status ? `${t.from_status} → ` : ""}{t.to_status}
                  {t.state_reason ? ` (${words(t.state_reason)})` : ""}
                  {t.actor_kind ? ` ${ACTOR[t.actor_kind] ?? ""}` : ""}
                </span>
              </li>
            ))}
          </ol>
          {detail.history.some((t) => t.source === "membership") && (
            <p className="mt-2 text-xs text-ink-500">Earlier steps were not recorded; only the request and the latest decision are known.</p>
          )}
          <p className="mt-4 text-xs text-ink-500">
            You see counts only. The admin&apos;s members, documents and questions stay inside their workspace.
          </p>
          <AdminQuotas membershipId={id} />
        </>
      )}
    </Modal>
  );
}
