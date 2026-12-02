"use client";

import { useCallback, useEffect, useState } from "react";

import { Alert, Button, Card, ErrorAlert } from "@/components/ui";
import { Input, Label, NativeSelect } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";
import type { components } from "@/lib/api-schema";

/** `GET /v1/workspace/policy` (§15.6). `admin_can_read_private` is governed by a `private_read_enable` request. */
interface Policy {
  join_policy: JoinPolicy;
  allowed_domains: string[];
  emergency_access: boolean;
  emergency_available: boolean;
  admin_can_read_private: boolean;
  deployment_type: string;
}

type JoinPolicy = "manual" | "domain_allowlist" | "auto";

const JOIN_LABELS: Record<JoinPolicy, string> = {
  manual: "I approve every request",
  domain_allowlist: "Approve automatically for allowed email domains",
  auto: "Approve everyone with the code automatically",
};

function usePolicy() {
  const [policy, setPolicy] = useState<Policy | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setPolicy(await api.get<Policy>("workspace/policy"));
    } catch (e) {
      setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function save(changes: components["schemas"]["PolicyBody"]) {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      // PATCH steps up (matrix): the client signs in again and returns here when the sign-in is not fresh.
      setPolicy(await api.patch<Policy>("workspace/policy", changes));
      setSaved(true);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return { policy, error, saved, busy, save };
}

/** The join-policy selector of the Admin Code panel (R-81.4): how requests made with the code are approved. */
export function JoinPolicySelector() {
  const { policy, error, saved, busy, save } = usePolicy();
  const [mode, setMode] = useState<JoinPolicy>("manual");
  const [domains, setDomains] = useState("");

  useEffect(() => {
    if (!policy) return;
    setMode(policy.join_policy);
    setDomains(policy.allowed_domains.join(", "));
  }, [policy]);

  if (!policy) return error ? <ErrorAlert error={error} /> : null;
  const list = domains.split(/[\s,]+/).map((d) => d.trim()).filter(Boolean);
  return (
    <div className="mt-4 border-t border-ink-100 pt-4">
      <Label className="block" htmlFor="join-policy">Join policy</Label>
      <NativeSelect id="join-policy" className="mt-1 w-full" value={mode}
        onChange={(e) => { setMode(e.target.value as JoinPolicy); }}>
        {(Object.keys(JOIN_LABELS) as JoinPolicy[]).map((k) => <option key={k} value={k}>{JOIN_LABELS[k]}</option>)}
      </NativeSelect>
      {mode === "domain_allowlist" && (
        <>
          <Label className="mt-3 block" htmlFor="join-domains">Allowed email domains</Label>
          <Input id="join-domains" className="mt-1 w-full" placeholder="example.com, clinic.example.org" value={domains}
            onChange={(e) => { setDomains(e.target.value); }} />
        </>
      )}
      <Button className="mt-3" variant="secondary" busy={busy}
        disabled={mode === "domain_allowlist" && list.length === 0}
        onClick={() => void save({ join_policy: mode, ...(mode === "domain_allowlist" ? { allowed_domains: list } : {}) })}>
        Save join policy
      </Button>
      <div className="mt-2" aria-live="polite">
        <ErrorAlert error={error} />
        {saved && <Alert tone="green">Join policy saved.</Alert>}
      </div>
    </div>
  );
}

/** The workspace policy tab of Manage Members (R-7.1, R-81.4): emergency access and the private-reading state. */
export function WorkspacePolicyPanel() {
  const { policy, error, saved, busy, save } = usePolicy();
  if (!policy) return error ? <ErrorAlert error={error} /> : null;
  return (
    <Card className="p-5">
      <h3 className="text-base font-semibold text-ink-950">Access policy</h3>
      <dl className="mt-3 space-y-2 text-sm">
        <div className="flex justify-between gap-4">
          <dt className="text-ink-600">Admin can read members&apos; private documents</dt>
          <dd className="font-medium text-ink-900">{policy.admin_can_read_private ? "Enabled (by approval)" : "Off"}</dd>
        </div>
        <div className="flex justify-between gap-4">
          <dt className="text-ink-600">Join policy</dt>
          <dd className="font-medium text-ink-900">{JOIN_LABELS[policy.join_policy]}</dd>
        </div>
      </dl>
      {(policy.emergency_available || policy.emergency_access) && (
        <div className="mt-4 border-t border-ink-100 pt-4">
          <p className="text-sm font-medium text-ink-800">Clinical emergency access</p>
          <p className="mt-1 text-xs text-ink-500">
            Lets members without a grant open a patient&apos;s records for 60 minutes with a reason. Each use notifies you
            and creates a review task.
          </p>
          <Button className="mt-2" variant={policy.emergency_access ? "danger" : "secondary"} busy={busy}
            onClick={() => void save({ emergency_access: !policy.emergency_access })}>
            {policy.emergency_access ? "Turn off emergency access" : "Turn on emergency access"}
          </Button>
        </div>
      )}
      <div className="mt-2" aria-live="polite">
        <ErrorAlert error={error} />
        {saved && <Alert tone="green">Policy saved.</Alert>}
      </div>
    </Card>
  );
}
