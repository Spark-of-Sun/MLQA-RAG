"use client";

import { Clock, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Logo } from "@/components/logo";
import { Alert, Button, Card, ErrorAlert } from "@/components/ui";
import { api, failure, type Failure } from "@/lib/api-client";
import type { Me } from "@/lib/types";

interface Accepted {
  state: "cooling_off";
  organization: string;
  effective_at: string | null;
}

const CODE_KEY = "lmqa:co-owner-code";

/**
 * Accept a co-owner invitation (task 23.2, R-15.3, R-72.2). The link carries the code in the URL fragment: it is read
 * once, removed from the address bar and history, and posted in the body. Accepting needs a fresh passkey sign-in;
 * the step-up round trip returns to this page, so the code waits in session storage until it is posted.
 */
export function CoOwnerAccept({ me }: { me: Me }) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<Accepted | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);

  useEffect(() => {
    const fromLink = new URLSearchParams(window.location.hash.slice(1)).get("code");
    if (window.location.hash) window.history.replaceState(null, "", window.location.pathname);
    const kept = window.sessionStorage.getItem(CODE_KEY);
    const value = fromLink ?? kept ?? "";
    if (value) {
      window.sessionStorage.setItem(CODE_KEY, value);
      setCode(value);
    }
  }, []);

  async function accept() {
    setBusy(true);
    setError(null);
    try {
      const result = await api.post<Accepted>("org/co-owner/accept", { code: code.trim() });
      window.sessionStorage.removeItem(CODE_KEY);
      setCode("");
      setDone(result);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  const m = me.membership;
  const waiting = done !== null || (m?.role === "super_admin" && m.status === "pending");
  return (
    <div className="atmosphere-grid min-h-full bg-page">
      <header className="mx-auto flex max-w-5xl items-center justify-between px-6 py-5">
        <Link href="/" title="Home page">
          <Logo />
        </Link>
        <div className="flex items-center gap-4 text-sm text-ink-500">
          <span className="hidden sm:inline">{me.user.email}</span>
          <a href="/auth/logout" className="font-medium text-ink-700 hover:underline">
            Sign out
          </a>
        </div>
      </header>
      <div className="mx-auto max-w-xl px-6 pt-10 pb-16">
        {waiting ? (
          <Card className="p-8 text-center">
            <div className="mx-auto flex size-12 items-center justify-center rounded-full bg-amber-50 text-amber-600">
              <Clock className="size-6" aria-hidden />
            </div>
            <h1 className="mt-4 text-xl font-semibold text-ink-950">Invitation accepted</h1>
            <p className="mt-2 text-sm text-ink-500">
              You become co-owner of {done?.organization ?? m?.organization.name ?? "the organization"} after a 72-hour
              waiting period
              {done?.effective_at ? (
                <>
                  , on <LocalTime iso={done.effective_at} />
                </>
              ) : null}
              . The organization owner and its admins have been told, and the owner can still cancel it.
            </p>
          </Card>
        ) : m ? (
          <Alert tone="amber">
            You already belong to {m.organization.name}. A co-owner must sign in with an account that has no other
            membership.
          </Alert>
        ) : (
          <Card className="p-8">
            <div className="flex items-center gap-3">
              <div className="rounded-lg bg-ink-100 p-2 text-ink-600">
                <ShieldCheck className="size-5" aria-hidden />
              </div>
              <h1 className="text-xl font-semibold text-ink-950">Accept the co-owner invitation</h1>
            </div>
            <p className="mt-3 text-sm text-ink-500">
              A co-owner shares the organization owner&apos;s approvals. You must be signed in as the invited email
              address, and you will be asked to confirm with your passkey.
            </p>
            <form onSubmit={(e) => { e.preventDefault(); void accept(); }} className="mt-5 space-y-3">
              <label htmlFor="co-owner-code" className="block text-sm font-medium text-ink-800">
                Invitation code
              </label>
              <input
                id="co-owner-code"
                required
                autoComplete="off"
                spellCheck={false}
                maxLength={100}
                value={code}
                onChange={(e) => { setCode(e.target.value); }}
                className="w-full rounded-lg border border-ink-200 bg-transparent px-3 py-2 font-mono text-sm"
              />
              {error && <ErrorAlert error={error} />}
              <Button type="submit" busy={busy} disabled={!code.trim()}>
                Accept with passkey
              </Button>
            </form>
          </Card>
        )}
      </div>
    </div>
  );
}
