"use client";

import { Check, Copy, MailPlus } from "lucide-react";
import { useEffect, useState } from "react";

import { Alert, Button, Card, ErrorAlert, Modal } from "@/components/ui";
import { LocalTime } from "@/components/local-time";
import { api, failure, type Failure } from "@/lib/api-client";
import { hasFeature } from "@/lib/features";
import type { Me, NewCode } from "@/lib/types";

type InviteKind = "admin" | "successor";

/** `POST /v1/org/invites` (task 23.1): the plaintext code, returned once. */
interface NewInvite extends NewCode {
  kind: InviteKind;
  workspace: string | null;
}

/** A row of `GET /v1/org/workspaces` (metadata and state only). */
interface WorkspaceRow {
  id: string;
  name: string;
  status: string;
  admin_status: string | null;
}

/**
 * Email-bound invites in Manage Admins (R-16, R-18.1, R-81.3). An `admin` invite lets one person, signed in with that
 * email, request a workspace; a `successor` invite lets them request a frozen workspace that has no admin. Creating
 * one asks for a fresh sign-in. The code is shown once and cleared from memory when the dialog closes.
 */
export function InviteDialog() {
  const [open, setOpen] = useState(false);
  const [fresh, setFresh] = useState<NewInvite | null>(null);
  // Successor invites need the governance_requests feature (the transfer is a governance request); the server
  // answers 404 for them otherwise, so the option is hidden (convenience, not control).
  const [successors, setSuccessors] = useState(false);
  useEffect(() => {
    api.get<Me>("me").then((me) => { setSuccessors(hasFeature(me, "governance_requests")); }, () => undefined);
  }, []);
  return (
    <Card className="p-5">
      <div className="flex items-start gap-3">
        <div className="rounded-lg bg-ink-100 p-2 text-ink-600">
          <MailPlus className="size-4" aria-hidden />
        </div>
        <div className="flex-1">
          <h2 className="font-semibold text-ink-950">Invite by email</h2>
          <p className="mt-0.5 text-sm text-ink-500">
            A one-use code that works only for the person who signs in with that email. You still approve the request.
          </p>
        </div>
        <Button variant="secondary" onClick={() => { setOpen(true); }}>
          <MailPlus className="size-4" aria-hidden />
          New invite
        </Button>
      </div>
      {open && (
        <InviteForm
          successors={successors}
          onClose={() => { setOpen(false); }}
          onCreated={(invite) => {
            setOpen(false);
            setFresh(invite);
          }}
        />
      )}
      {fresh && <InviteCodeDialog invite={fresh} onClose={() => { setFresh(null); }} />}
    </Card>
  );
}

function InviteForm({
  successors,
  onClose,
  onCreated,
}: {
  successors: boolean;
  onClose: () => void;
  onCreated: (invite: NewInvite) => void;
}) {
  const [kind, setKind] = useState<InviteKind>("admin");
  const [email, setEmail] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [frozen, setFrozen] = useState<WorkspaceRow[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | Failure | null>(null);

  useEffect(() => {
    if (kind !== "successor" || frozen !== null) return;
    void (async () => {
      try {
        const rows = await api.get<WorkspaceRow[]>("org/workspaces");
        setFrozen(rows.filter((w) => w.status === "frozen" && w.admin_status === null));
      } catch (e) {
        setError(failure(e));
      }
    })();
  }, [kind, frozen]);

  async function submit() {
    setBusy(true);
    setError(null);
    try {
      const body = kind === "successor" ? { kind, email, workspace } : { kind, email };
      onCreated(await api.post<NewInvite>("org/invites", body));
    } catch (e) {
      setError(failure(e));
      setBusy(false);
    }
  }

  const ready = /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.trim()) && (kind === "admin" || workspace !== "");
  return (
    <Modal title="Invite by email" onClose={onClose}>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        {successors && (
          <fieldset>
            <legend className="text-sm font-medium text-ink-800">Invite as</legend>
            <div className="mt-1.5 flex gap-4 text-sm text-ink-700">
              <label className="flex items-center gap-1.5">
                <input type="radio" name="kind" checked={kind === "admin"} onChange={() => { setKind("admin"); }} />
                A new admin
              </label>
              <label className="flex items-center gap-1.5">
                <input type="radio" name="kind" checked={kind === "successor"} onChange={() => { setKind("successor"); }} />
                A successor for a frozen workspace
              </label>
            </div>
          </fieldset>
        )}
        <div>
          <label htmlFor="invite-email" className="text-sm font-medium text-ink-800">
            Their email
          </label>
          <input
            id="invite-email"
            type="email"
            value={email}
            maxLength={254}
            autoComplete="off"
            onChange={(e) => { setEmail(e.target.value); }}
            className="mt-1.5 w-full rounded-lg border border-ink-200 bg-transparent px-3 py-2 text-sm outline-none focus:border-brand-400"
          />
        </div>
        {kind === "successor" && (
          <div>
            <label htmlFor="invite-workspace" className="text-sm font-medium text-ink-800">
              Frozen workspace
            </label>
            <select
              id="invite-workspace"
              value={workspace}
              onChange={(e) => { setWorkspace(e.target.value); }}
              className="mt-1.5 w-full rounded-lg border border-ink-200 bg-transparent px-3 py-2 text-sm outline-none focus:border-brand-400"
            >
              <option value="">{frozen === null ? "Loading…" : frozen.length ? "Choose a workspace" : "No frozen workspace without an admin"}</option>
              {frozen?.map((w) => (
                <option key={w.id} value={w.id}>
                  {w.name}
                </option>
              ))}
            </select>
            <p className="mt-1 text-xs text-ink-500">
              The successor takes over only after a successor transfer is approved by a second person and its waiting
              period ends.
            </p>
          </div>
        )}
        {error && <ErrorAlert error={error} />}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" busy={busy} disabled={!ready}>
            Create invite
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function InviteCodeDialog({ invite, onClose }: { invite: NewInvite; onClose: () => void }) {
  const [copied, setCopied] = useState<"code" | "link" | null>(null);
  // The code travels after "#", which browsers never send to a server; the onboarding page removes it from history
  // and posts the code in the request body (R-16.9).
  const fragment = new URLSearchParams({ join: "admin", code: invite.code });
  if (invite.kind === "successor") fragment.set("invite", "successor");
  const link = `${window.location.origin}/onboarding#${fragment.toString()}`;
  async function copy(value: string, which: "code" | "link") {
    await navigator.clipboard.writeText(value);
    setCopied(which);
    setTimeout(() => { setCopied(null); }, 2000);
  }
  return (
    <Modal title="New email invite" onClose={onClose}>
      <Alert tone="amber">
        This is the only time the code is shown. Copy it now and send it to the invitee. It works once, and only for the
        person who signs in with the invited email.
      </Alert>
      <p className="mt-4 rounded-lg bg-inverse px-4 py-3 text-center font-mono text-sm leading-6 tracking-wider break-all text-on-inverse">
        {invite.code}
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button onClick={() => void copy(invite.code, "code")}>
          {copied === "code" ? <Check className="size-4" /> : <Copy className="size-4" />} Copy code
        </Button>
        <Button variant="secondary" onClick={() => void copy(link, "link")}>
          {copied === "link" ? <Check className="size-4" /> : <Copy className="size-4" />} Copy invite link
        </Button>
      </div>
      <p className="mt-3 text-xs text-ink-500">
        Lookup ID <span className="font-mono">{invite.lookup_id}</span>. Valid until{" "}
        <LocalTime iso={invite.expires_at} format="date" />. A new invite to the same email replaces this one.
      </p>
      <div className="mt-5 flex justify-end">
        <Button variant="secondary" onClick={onClose}>
          Done
        </Button>
      </div>
    </Modal>
  );
}
