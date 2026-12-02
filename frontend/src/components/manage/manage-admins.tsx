"use client";

import { UserCog } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { AdminDrawer } from "@/components/manage/admin-drawer";
import { CodePanel } from "@/components/manage/code-panel";
import { CoOwnerCard } from "@/components/manage/co-owner";
import { InviteDialog } from "@/components/manage/invite-dialog";
import { OrgSettings } from "@/components/manage/org-settings";
import { OperatorApprovals } from "@/components/manage/operator-approvals";
import { ReasonButton, type Reason } from "@/components/manage/reason-dialog";
import { Button, Card, ConfirmButton, EmptyState, ErrorAlert, PageHeader, Spinner, StatusBadge } from "@/components/ui";
import { LocalTime } from "@/components/local-time";
import { api, failure, type Failure } from "@/lib/api-client";
import type { AdminRow } from "@/lib/types";

/** `usage` is the frozen `usage_counts` feature (DEV-21): while it is off the gateway sends no counts. */
export function ManageAdmins({ orgName, usage }: { orgName: string; usage: boolean }) {
  const [rows, setRows] = useState<AdminRow[] | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [drawer, setDrawer] = useState<AdminRow | null>(null);

  const load = useCallback(async () => {
    try {
      // Pending requests are pinned to the top (blueprint 17.2); the order is otherwise the server's.
      const admins = await api.get<AdminRow[]>("org/admins");
      setRows(admins.sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending")));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function act(id: string, action: string, body?: { owner_linked?: boolean } & Partial<Reason>) {
    setError(null);
    try {
      // §15.4: removal is DELETE on the membership; the other decisions are POST .../{action}.
      await (action === "remove" ? api.del(`org/admins/${id}`, body) : api.post(`org/admins/${id}/${action}`, body));
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  const pending = rows?.filter((r) => r.status === "pending").length ?? 0;
  return (
    <div className="mx-auto max-w-6xl px-8 py-8">
      <PageHeader
        title="Manage admins"
        subtitle={
          <>
            Each admin runs one isolated workspace in {orgName}. As Super Admin you approve and suspend admins
            {usage ? " and see usage totals" : ""}, but never their documents, members or questions.
          </>
        }
      />
      <div className="space-y-6">
        <CodePanel kind="org" />
        <InviteDialog />
        <CoOwnerCard />
        {error && <ErrorAlert error={error} />}
        <Card>
          <div className="flex items-center justify-between border-b border-ink-100 px-5 py-3">
            <h2 className="font-semibold text-ink-950">Admins and workspaces</h2>
            {pending > 0 && <span className="text-xs font-medium text-amber-700">{pending} awaiting approval</span>}
          </div>
          {rows === null ? (
            <div className="p-6">
              <Spinner label="Loading…" />
            </div>
          ) : rows.length === 0 ? (
            <EmptyState icon={<UserCog className="size-5" />} title="No admins yet">
              Generate an Organization Code above and share it with the people who will run workspaces.
            </EmptyState>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="border-b border-ink-100 text-xs text-ink-500">
                  <tr>
                    <th className="px-5 py-3 font-medium">Admin</th>
                    <th className="px-3 py-3 font-medium">Workspace</th>
                    <th className="px-3 py-3 font-medium">Status</th>
                    <th className="px-3 py-3 text-right font-medium">Members</th>
                    {usage && <th className="px-3 py-3 text-right font-medium">Documents</th>}
                    {usage && <th className="px-3 py-3 text-right font-medium">Questions (30 d)</th>}
                    <th className="px-3 py-3 font-medium">Last active</th>
                    <th className="px-5 py-3" />
                  </tr>
                </thead>
                <tbody className="divide-y divide-ink-100">
                  {rows.map((r) => (
                    <tr key={r.id} className={r.status === "pending" ? "bg-amber-50/40" : undefined}>
                      <td className="px-5 py-3">
                        <button type="button" onClick={() => { setDrawer(r); }} className="text-left font-medium text-ink-900 hover:underline">
                          {r.name || r.email}
                        </button>
                        {r.name && <p className="text-xs text-ink-500">{r.email}</p>}
                      </td>
                      <td className="px-3 py-3 text-ink-700">{r.workspace_name}</td>
                      <td className="px-3 py-3">
                        <StatusBadge status={r.status} />
                      </td>
                      <td className="px-3 py-3 text-right tabular-nums text-ink-700">
                        {r.tenants}
                        {r.tenants_pending > 0 && <span className="text-xs text-amber-700"> +{r.tenants_pending}</span>}
                      </td>
                      {usage && <td className="px-3 py-3 text-right tabular-nums text-ink-700">{r.documents ?? 0}</td>}
                      {usage && <td className="px-3 py-3 text-right tabular-nums text-ink-700">{r.queries_30d ?? 0}</td>}
                      <td className="px-3 py-3 text-xs text-ink-500"><LocalTime iso={r.last_seen_at} format="ago" empty="never" /></td>
                      <td className="px-5 py-3">
                        <div className="flex justify-end gap-2">
                          {r.status === "pending" && (
                            <>
                              <Button className="px-2.5 py-1.5 text-xs" onClick={() => void act(r.id, "approve")}>
                                Approve
                              </Button>
                              <ConfirmButton
                                label="Approve as owner-linked"
                                onConfirm={() => act(r.id, "approve", { owner_linked: true })}
                              />
                              <ReasonButton label="Reject" title={`Reject ${r.name || r.email || "admin"}`} onConfirm={(why) => act(r.id, "reject", why)} />
                            </>
                          )}
                          {r.status === "active" && <ReasonButton label="Suspend" title={`Suspend ${r.name || r.email || "admin"}`} onConfirm={(why) => act(r.id, "suspend", why)} />}
                          {r.status === "suspended" && (
                            <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => void act(r.id, "reactivate")}>
                              Reactivate
                            </Button>
                          )}
                          {(r.status === "active" || r.status === "suspended") && (
                            <ReasonButton label="Remove" title={`Remove ${r.name || r.email || "admin"}`} onConfirm={(why) => act(r.id, "remove", why)} />
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
        <OrgSettings />
        <OperatorApprovals scope="org" />
        <p className="text-xs text-ink-500">
          Suspending an admin freezes their workspace at once: the admin and its members lose access on their next request.
          Removing an admin ends their membership for good; the workspace stays frozen for a successor. Approve as
          owner-linked only for the organization owner&apos;s own second identity: its members are told.
        </p>
      </div>
      {drawer && (
        <AdminDrawer id={drawer.id} title={drawer.name || drawer.email || "Admin"} onClose={() => { setDrawer(null); }} />
      )}
    </div>
  );
}
