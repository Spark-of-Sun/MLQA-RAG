"use client";

import { KeyRound, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Alert, Badge, Card, ErrorAlert, Spinner } from "@/components/ui";
import { api, failure, type Failure } from "@/lib/api-client";
import type { Role } from "@/lib/types";

/** `GET /v1/me/authenticators` (task 23.3, R-71.2): counts and types synced read-only from Auth0, never a secret. */
export interface AuthenticatorSummary {
  count: number | null;
  phishing_resistant: number | null;
  has_backup_authenticator: boolean | null;
  backup_required: boolean;
  types: { type: string; count: number; phishing_resistant: boolean }[];
  synced_at: string | null;
}

const LABEL: Record<string, string> = {
  passkey: "Passkey",
  security_key: "Security key",
  platform_authenticator: "Built-in authenticator (Touch ID, Windows Hello)",
  totp: "Authenticator app (one-time codes)",
  push: "Push notification app",
  phone: "Phone (SMS or voice)",
  email: "Email code",
  recovery_code: "Recovery code",
};

const BACKUP_MINIMUM = 2;

/** The authenticator list and, for Super Admins and admins, the backup prompt (R-21.3, R-21.4, R-81.5). */
export function Authenticators({ role }: { role: Role | null }) {
  const [summary, setSummary] = useState<AuthenticatorSummary | null>(null);
  const [error, setError] = useState<Failure | null>(null);

  useEffect(() => {
    api
      .get<AuthenticatorSummary>("me/authenticators")
      .then(setSummary)
      .catch((e: unknown) => { setError(failure(e, "Could not load your authenticators")); });
  }, []);

  const privileged = role === "super_admin" || role === "admin";
  const resistant = summary?.phishing_resistant ?? null;

  return (
    <Card className="p-6">
      <div className="flex items-center gap-2">
        <KeyRound className="size-4 text-ink-500" aria-hidden />
        <h2 className="text-sm font-semibold text-ink-900">Sign-in methods</h2>
      </div>
      <p className="mt-1 text-xs text-ink-500">
        The kinds of authenticator registered for your account. Secrets and device details are never shown.
      </p>
      <div className="mt-4 space-y-3">
        {error ? (
          <ErrorAlert error={error} />
        ) : summary === null ? (
          <Spinner label="Loading…" />
        ) : summary.count === null ? (
          <p className="text-sm text-ink-600">Your sign-in methods have not been read yet. Check again in a few minutes.</p>
        ) : summary.types.length === 0 ? (
          <p className="text-sm text-ink-600">No authenticator is registered besides your password.</p>
        ) : (
          <ul className="divide-y divide-ink-100 rounded-lg border border-ink-100">
            {summary.types.map((t) => (
              <li key={t.type} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
                <span className="text-ink-800">{LABEL[t.type] ?? t.type}</span>
                <span className="flex items-center gap-2">
                  {t.phishing_resistant && (
                    <Badge tone="green">
                      <ShieldCheck className="size-3" aria-hidden /> Phishing-resistant
                    </Badge>
                  )}
                  <span className="text-ink-500">× {t.count}</span>
                </span>
              </li>
            ))}
          </ul>
        )}
        {summary && privileged && resistant !== null && resistant < BACKUP_MINIMUM && (
          <Alert tone="amber">
            {resistant === 0
              ? "Your role needs two passkeys or security keys. You have none registered."
              : "Your role needs a backup: register a second passkey or security key."}{" "}
            You are asked to add one the next time you sign in. Without a backup, losing your only authenticator means
            a recovery that takes several days.
          </Alert>
        )}
        {summary?.synced_at && (
          <p className="text-xs text-ink-400">
            Last read <LocalTime iso={summary.synced_at} />
          </p>
        )}
      </div>
    </Card>
  );
}
