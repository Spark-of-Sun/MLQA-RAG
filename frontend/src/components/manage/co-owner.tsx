"use client";

import { Check, Copy, ShieldCheck, UserPlus } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { LocalTime } from "@/components/local-time";
import { Alert, Badge, Button, Card, ConfirmButton, ErrorAlert, Modal } from "@/components/ui";
import { api, ApiError, failure, type Failure } from "@/lib/api-client";

/** `GET /v1/org/co-owner` (task 23.2): state and dates only, never the invitee's email or the code. */
interface CoOwnerStatus {
  state: "none" | "invited" | "cooling_off" | "active" | "suspended";
  you_are_co_owner: boolean;
  designate_prompt: boolean;
  lookup_id?: string;
  invited_at?: string;
  expires_at?: string;
  accepted_at?: string | null;
  effective_at?: string | null;
  since?: string | null;
}

interface CoOwnerInvite {
  code: string;
  lookup_id: string;
  expires_at: string;
}

/** Whole hours and minutes until `iso`, refreshed every 30 seconds. */
function useCountdown(iso: string | null | undefined): string | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!iso) return;
    const t = setInterval(() => { setNow(Date.now()); }, 30_000);
    return () => { clearInterval(t); };
  }, [iso]);
  if (!iso) return null;
  const left = Math.max(0, new Date(iso).getTime() - now);
  const hours = Math.floor(left / 3_600_000);
  const minutes = Math.floor((left % 3_600_000) / 60_000);
  return left === 0 ? "any moment now" : `${hours} h ${minutes} min`;
}

/**
 * Co-owner management in Manage Admins (R-15, R-81.3): invite by email with step-up, the pending invitation, the
 * 72-hour cooling-off after the invitee accepts, and removal. Hidden while `governance_requests` is off (404).
 */
export function CoOwnerCard() {
  const [status, setStatus] = useState<CoOwnerStatus | null | undefined>(undefined);
  const [email, setEmail] = useState("");
  const [fresh, setFresh] = useState<CoOwnerInvite | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | Failure | null>(null);

  const load = useCallback(async () => {
    try {
      setStatus(await api.get<CoOwnerStatus>("org/co-owner"));
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) setStatus(null);
      else setError(failure(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const countdown = useCountdown(status?.state === "cooling_off" ? status.effective_at : null);

  async function invite() {
    setBusy(true);
    setError(null);
    try {
      setFresh(await api.post<CoOwnerInvite>("org/co-owner/invite", { email: email.trim() }));
      setEmail("");
      await load();
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    setError(null);
    try {
      await api.del("org/co-owner");
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  if (status === null) return null; // the feature is off: the route does not exist
  return (
    <Card className="p-5">
      <div className="flex items-start gap-3">
        <div className="rounded-lg bg-ink-100 p-2 text-ink-600">
          <ShieldCheck className="size-4" aria-hidden />
        </div>
        <div className="flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="font-semibold text-ink-950">Co-owner</h2>
            {status?.state === "active" && <Badge tone="green">active</Badge>}
            {status?.state === "suspended" && <Badge tone="red">suspended</Badge>}
            {status?.state === "invited" && <Badge tone="amber">invited</Badge>}
            {status?.state === "cooling_off" && <Badge tone="amber">waiting period</Badge>}
          </div>
          <p className="mt-0.5 text-sm text-ink-500">
            A co-owner is a second person with owner rights. They approve two-person requests and can approve an
            owner-linked admin. They accept with a passkey, and their access starts 72 hours later. Every admin is told.
          </p>
          {status?.designate_prompt && (
            <div className="mt-3">
              <Alert tone="amber">Your organization has had no co-owner for 14 days. Designate one now.</Alert>
            </div>
          )}
          {status?.state === "none" && !status.you_are_co_owner && (
            <form onSubmit={(e) => { e.preventDefault(); void invite(); }} className="mt-3 flex flex-wrap items-center gap-2">
              <label htmlFor="co-owner-email" className="sr-only">
                Co-owner email
              </label>
              <input
                id="co-owner-email"
                type="email"
                required
                autoComplete="off"
                maxLength={254}
                value={email}
                onChange={(e) => { setEmail(e.target.value); }}
                placeholder="co-owner@example.com"
                className="min-w-64 flex-1 rounded-lg border border-ink-200 bg-transparent px-3 py-2 text-sm"
              />
              <Button type="submit" busy={busy} disabled={!email.trim()}>
                <UserPlus className="size-4" aria-hidden /> Invite co-owner
              </Button>
            </form>
          )}
          {status?.state === "invited" && (
            <p className="mt-3 text-xs text-ink-600">
              Invitation <span className="font-mono">{status.lookup_id}</span> sent{" "}
              <LocalTime iso={status.invited_at ?? null} format="ago" />. It expires{" "}
              <LocalTime iso={status.expires_at ?? null} />. Only the invited email address can accept it.
            </p>
          )}
          {status?.state === "cooling_off" && (
            <p className="mt-3 text-xs text-ink-600">
              Accepted <LocalTime iso={status.accepted_at ?? null} format="ago" />. Co-ownership starts in{" "}
              <span className="font-medium tabular-nums">{countdown}</span> (
              <LocalTime iso={status.effective_at ?? null} />
              ). Remove it before then if you did not expect this.
            </p>
          )}
          {(status?.state === "active" || status?.state === "suspended") && (
            <p className="mt-3 text-xs text-ink-600">
              {status.you_are_co_owner ? "You are the co-owner" : "Co-owner"} since{" "}
              <LocalTime iso={status.since ?? null} format="date" />.
            </p>
          )}
          {error && (
            <div className="mt-3">
              <ErrorAlert error={error} />
            </div>
          )}
        </div>
        {status && status.state !== "none" && !status.you_are_co_owner && (
          <ConfirmButton
            label={status.state === "active" || status.state === "suspended" ? "Remove co-owner" : "Cancel invitation"}
            onConfirm={remove}
          />
        )}
      </div>
      {fresh && <InviteDialog invite={fresh} onClose={() => { setFresh(null); }} />}
    </Card>
  );
}

/** Shown once; the code leaves state when the dialog closes (blueprint 7.6, 17.3). */
function InviteDialog({ invite, onClose }: { invite: CoOwnerInvite; onClose: () => void }) {
  const [copied, setCopied] = useState<"code" | "link" | null>(null);
  // The code travels in the fragment, which browsers never send to a server.
  const link = `${window.location.origin}/onboarding/co-owner#code=${encodeURIComponent(invite.code)}`;
  async function copy(value: string, which: "code" | "link") {
    await navigator.clipboard.writeText(value);
    setCopied(which);
    setTimeout(() => { setCopied(null); }, 2000);
  }
  return (
    <Modal title="Co-owner invitation" onClose={onClose}>
      <Alert tone="amber">This is the only time the code is shown. Copy the link now and send it to the invitee.</Alert>
      <p className="mt-4 rounded-lg bg-inverse px-4 py-3 text-center font-mono text-sm leading-6 tracking-wider break-all text-on-inverse">
        {invite.code}
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button onClick={() => { void copy(link, "link"); }}>
          {copied === "link" ? <Check className="size-4" /> : <Copy className="size-4" />} Copy invite link
        </Button>
        <Button variant="secondary" onClick={() => { void copy(invite.code, "code"); }}>
          {copied === "code" ? <Check className="size-4" /> : <Copy className="size-4" />} Copy code
        </Button>
      </div>
      <p className="mt-3 text-xs text-ink-500">
        Valid until <LocalTime iso={invite.expires_at} />, for the invited email address only.
      </p>
      <div className="mt-5 flex justify-end">
        <Button variant="secondary" onClick={onClose}>
          Done
        </Button>
      </div>
    </Modal>
  );
}
