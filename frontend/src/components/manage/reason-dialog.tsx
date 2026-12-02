"use client";

import { useState } from "react";

import { Button, Modal } from "@/components/ui";
import { Label, NativeSelect, Textarea } from "@/components/ui/input";

/**
 * The fixed reason list of the Manage Admins and Manage Tenants row actions (R-81.3), as the gateway accepts it
 * (`gateway.app.RowReason`). The code goes to audit metadata; the optional note only to the sealed audit payload
 * (R-60.5), so it never shows in the audit list.
 */
export const MEMBERSHIP_REASONS = {
  identity_verified: "Identity verified",
  policy_violation: "Policy violation",
  security_concern: "Security concern",
  left_organization: "Left the organization",
  role_change: "Role changed",
  inactive: "Inactive account",
  duplicate_account: "Duplicate account",
  user_request: "At the person's request",
  other: "Other",
} as const;

export type MembershipReason = keyof typeof MEMBERSHIP_REASONS;

export interface Reason {
  reason_code: MembershipReason;
  note?: string;
}

const NOTE_MAX = 1000;

/** A row action that asks for a reason in a dialog before it runs; errors stay with the caller's `ErrorAlert`. */
export function ReasonButton({
  label,
  title,
  onConfirm,
  variant = "danger",
}: {
  label: string;
  /** The dialog title, for example "Suspend Jane Doe". */
  title?: string;
  onConfirm: (reason: Reason) => Promise<void> | void;
  variant?: "primary" | "secondary" | "danger";
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button variant={variant} className="px-2.5 py-1.5 text-xs" onClick={() => { setOpen(true); }}>
        {label}
      </Button>
      {open && (
        <ReasonDialog
          title={title ?? label}
          confirmLabel={label}
          onClose={() => { setOpen(false); }}
          onConfirm={async (reason) => {
            await onConfirm(reason);
            setOpen(false);
          }}
        />
      )}
    </>
  );
}

export function ReasonDialog({
  title,
  confirmLabel,
  onConfirm,
  onClose,
}: {
  title: string;
  confirmLabel: string;
  onConfirm: (reason: Reason) => Promise<void>;
  onClose: () => void;
}) {
  const [code, setCode] = useState<MembershipReason | "">("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit() {
    if (!code) return;
    setBusy(true);
    try {
      const text = note.trim();
      await onConfirm(text ? { reason_code: code, note: text } : { reason_code: code });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={title} onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
        <div className="space-y-1">
          <Label htmlFor="reason-code">Reason</Label>
          <NativeSelect id="reason-code" required value={code}
            onChange={(e) => { setCode(e.target.value as MembershipReason | ""); }}>
            <option value="">Choose a reason…</option>
            {(Object.keys(MEMBERSHIP_REASONS) as MembershipReason[]).map((k) => (
              <option key={k} value={k}>{MEMBERSHIP_REASONS[k]}</option>
            ))}
          </NativeSelect>
        </div>
        <div className="space-y-1">
          <Label htmlFor="reason-note">Note (optional)</Label>
          <Textarea id="reason-note" rows={3} maxLength={NOTE_MAX} value={note}
            onChange={(e) => { setNote(e.target.value); }} />
          <p className="text-xs text-ink-500">
            The reason is recorded in the audit trail. The note is sealed: it is kept with the audit record but not
            shown in the audit list.
          </p>
        </div>
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="danger" busy={busy} disabled={!code}>{confirmLabel}</Button>
        </div>
      </form>
    </Modal>
  );
}
