"use client";

import { Building2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { Button, Card, ErrorAlert, Spinner, StatusBadge } from "@/components/ui";
import { api, failure, type Failure } from "@/lib/api-client";
import type { components } from "@/lib/api-schema";

/** `GET /v1/org` (task 23.1, §15.4): metadata, state and settings; never tenant or content data. */
export interface OrgInfo {
  id: string;
  name: string;
  status: string;
  deployment_type: "legal" | "medical" | "both";
  data_region: string;
  tenancy: string;
  approval_mode: "manual" | "invite_only";
  retention_days: number;
  legal_hold: boolean;
  sso_connection: string | null;
  delivery_mode: "sentence" | "buffered";
  on_fail: "strip" | "regenerate";
  editable: { deployment_type: boolean; data_region: boolean };
}

type Settings = Pick<
  OrgInfo,
  "approval_mode" | "retention_days" | "deployment_type" | "data_region" | "sso_connection" | "delivery_mode" | "on_fail"
>;

const FIELDS: (keyof Settings)[] = [
  "approval_mode",
  "retention_days",
  "deployment_type",
  "data_region",
  "sso_connection",
  "delivery_mode",
  "on_fail",
];
// As identity.saga.DATA_REGIONS.
const REGIONS = ["us-east-1", "us-west-2", "eu-west-1", "eu-central-1"];

function settingsOf(org: OrgInfo): Settings {
  return {
    approval_mode: org.approval_mode,
    retention_days: org.retention_days,
    deployment_type: org.deployment_type,
    data_region: org.data_region,
    sso_connection: org.sso_connection,
    delivery_mode: org.delivery_mode,
    on_fail: org.on_fail,
  };
}

const inputClass =
  "mt-1.5 w-full rounded-lg border border-ink-200 bg-transparent px-3 py-2 text-sm outline-none focus:border-brand-400 disabled:opacity-60";

/**
 * The Organization settings panel in Manage Admins (R-72.1, R-81.3). Saving sends only the changed fields to
 * `PATCH /v1/org/settings`, which steps up; deployment type and region are editable only while the organization is
 * still being provisioned (R-12).
 */
export function OrgSettings() {
  const [org, setOrg] = useState<OrgInfo | null>(null);
  const [form, setForm] = useState<Settings | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | Failure | null>(null);

  const load = useCallback(async () => {
    try {
      const info = await api.get<OrgInfo>("org");
      setOrg(info);
      setForm(settingsOf(info));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  function set<K extends keyof Settings>(key: K, value: Settings[K]) {
    setSaved(false);
    setForm((f) => (f ? { ...f, [key]: value } : f));
  }

  async function save() {
    if (!org || !form) return;
    const before = settingsOf(org);
    const changes: components["schemas"]["OrgSettingsBody"] = {};
    for (const key of FIELDS) {
      if (form[key] !== before[key]) Object.assign(changes, { [key]: form[key] });
    }
    if (Object.keys(changes).length === 0) return;
    setBusy(true);
    setError(null);
    try {
      const info = await api.patch<OrgInfo>("org/settings", changes);
      setOrg(info);
      setForm(settingsOf(info));
      setSaved(true);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="p-5">
      <div className="flex items-start gap-3">
        <div className="rounded-lg bg-ink-100 p-2 text-ink-600">
          <Building2 className="size-4" aria-hidden />
        </div>
        <div className="flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="font-semibold text-ink-950">Organization settings</h2>
            {org && <StatusBadge status={org.status} />}
          </div>
          <p className="mt-0.5 text-sm text-ink-500">
            Saving asks for a fresh sign-in. New workspaces start with the delivery defaults below.
          </p>
          {error && (
            <div className="mt-3">
              <ErrorAlert error={error} />
            </div>
          )}
          {!org || !form ? (
            !error && (
              <div className="mt-3">
                <Spinner label="Loading…" />
              </div>
            )
          ) : (
            <form
              className="mt-4 grid gap-4 sm:grid-cols-2"
              onSubmit={(e) => {
                e.preventDefault();
                void save();
              }}
            >
              <div>
                <label htmlFor="org-approval" className="text-sm font-medium text-ink-800">
                  Admin requests
                </label>
                <select
                  id="org-approval"
                  value={form.approval_mode}
                  onChange={(e) => { set("approval_mode", e.target.value as Settings["approval_mode"]); }}
                  className={inputClass}
                >
                  <option value="manual">Organization Code or invite, then your approval</option>
                  <option value="invite_only">Email invites only, then your approval</option>
                </select>
              </div>
              <div>
                <label htmlFor="org-retention" className="text-sm font-medium text-ink-800">
                  Retention (days)
                </label>
                <input
                  id="org-retention"
                  type="number"
                  min={365}
                  max={36500}
                  value={form.retention_days}
                  onChange={(e) => { set("retention_days", Number(e.target.value)); }}
                  className={inputClass}
                />
                {org.legal_hold && <p className="mt-1 text-xs text-amber-700">On legal hold: retention cannot be shortened.</p>}
              </div>
              <div>
                <label htmlFor="org-deployment" className="text-sm font-medium text-ink-800">
                  Deployment type
                </label>
                <select
                  id="org-deployment"
                  value={form.deployment_type}
                  disabled={!org.editable.deployment_type}
                  onChange={(e) => { set("deployment_type", e.target.value as Settings["deployment_type"]); }}
                  className={inputClass}
                >
                  <option value="legal">Legal</option>
                  <option value="medical">Medical</option>
                  <option value="both">Legal and medical</option>
                </select>
              </div>
              <div>
                <label htmlFor="org-region" className="text-sm font-medium text-ink-800">
                  Data region
                </label>
                <select
                  id="org-region"
                  value={form.data_region}
                  disabled={!org.editable.data_region}
                  onChange={(e) => { set("data_region", e.target.value); }}
                  className={inputClass}
                >
                  {(REGIONS.includes(form.data_region) ? REGIONS : [form.data_region, ...REGIONS]).map((r) => (
                    <option key={r} value={r}>
                      {r}
                    </option>
                  ))}
                </select>
                {!org.editable.data_region && (
                  <p className="mt-1 text-xs text-ink-500">Fixed once the organization was provisioned.</p>
                )}
              </div>
              <div>
                <label htmlFor="org-delivery" className="text-sm font-medium text-ink-800">
                  Answer delivery for new workspaces
                </label>
                <select
                  id="org-delivery"
                  value={form.delivery_mode}
                  onChange={(e) => { set("delivery_mode", e.target.value as Settings["delivery_mode"]); }}
                  className={inputClass}
                >
                  <option value="sentence">Sentence by sentence</option>
                  <option value="buffered">Whole answer</option>
                </select>
              </div>
              <div>
                <label htmlFor="org-onfail" className="text-sm font-medium text-ink-800">
                  When a sentence fails validation
                </label>
                <select
                  id="org-onfail"
                  value={form.on_fail}
                  onChange={(e) => { set("on_fail", e.target.value as Settings["on_fail"]); }}
                  className={inputClass}
                >
                  <option value="strip">Remove the sentence</option>
                  <option value="regenerate">Regenerate the answer</option>
                </select>
              </div>
              <div className="sm:col-span-2">
                <label htmlFor="org-sso" className="text-sm font-medium text-ink-800">
                  SSO connection
                </label>
                <input
                  id="org-sso"
                  value={form.sso_connection ?? ""}
                  maxLength={128}
                  placeholder="Auth0 connection name (needs Auth0 Organizations)"
                  onChange={(e) => { set("sso_connection", e.target.value.trim() || null); }}
                  className={inputClass}
                />
              </div>
              <div className="flex items-center gap-3 sm:col-span-2">
                <Button type="submit" busy={busy}>
                  Save settings
                </Button>
                {saved && <span className="text-xs text-emerald-700">Saved.</span>}
              </div>
            </form>
          )}
        </div>
      </div>
    </Card>
  );
}
