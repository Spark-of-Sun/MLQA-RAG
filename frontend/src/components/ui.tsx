"use client";

// The app's screen primitives, built on the shadcn/ui components in `components/ui/` (task 17.2). Screens import from
// here so their props stay as they were; new code may also use `components/ui/*` directly. The shared error details
// (`ErrorDetails`, `ErrorAlert`, task 0.4) live here and show the verbose fields through `useVerboseErrors()`.
import { useEffect, useState, type ButtonHTMLAttributes, type ReactNode } from "react";

import { Alert as AlertBase, type AlertTone } from "@/components/ui/alert";
import { Badge as BadgeBase, type BadgeTone } from "@/components/ui/badge";
import { Button as ButtonBase } from "@/components/ui/button";
import { Card as CardBase } from "@/components/ui/card";
import { Dialog, DialogBody, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { SpinnerIcon } from "@/components/ui/spinner";
import { useVerboseErrors } from "@/components/verbose-errors";
import type { ErrorInfo, Failure } from "@/lib/api-client";
import { redact } from "@/lib/redact";

type Variant = "primary" | "secondary" | "ghost" | "danger";

const VARIANT = { primary: "default", secondary: "secondary", ghost: "ghost", danger: "destructive" } as const;

export function Button({
  variant = "primary",
  busy = false,
  className = "",
  children,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; busy?: boolean }) {
  return (
    <ButtonBase {...props} variant={VARIANT[variant]} disabled={props.disabled || busy} className={className}>
      {busy && <SpinnerIcon />}
      {children}
    </ButtonBase>
  );
}

export function Card({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <CardBase className={className}>{children}</CardBase>;
}

export function PageHeader({ title, subtitle, actions }: { title: string; subtitle?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="mb-6 flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-ink-950">{title}</h1>
        {subtitle && <p className="mt-1 max-w-2xl text-sm text-ink-500">{subtitle}</p>}
      </div>
      {actions}
    </header>
  );
}

export function Badge({ tone = "gray", children }: { tone?: BadgeTone; children: ReactNode }) {
  return <BadgeBase tone={tone}>{children}</BadgeBase>;
}

export function StatusBadge({ status }: { status: string }) {
  const tone =
    status === "active" || status === "ready"
      ? "green"
      : status === "pending" || status === "processing"
        ? "amber"
        : status === "suspended" || status === "failed" || status === "frozen"
          ? "red"
          : "gray";
  return <Badge tone={tone}>{status}</Badge>;
}

export function Alert({ tone = "red", children }: { tone?: AlertTone; children: ReactNode }) {
  return <AlertBase tone={tone}>{children}</AlertBase>;
}

/** The exact error fields (status, code, detail, endpoint, request id) when verbose errors are on; masked first. */
export function ErrorDetails({ info }: { info?: ErrorInfo }) {
  const verbose = useVerboseErrors();
  if (!verbose || !info) return null;
  const exception = info.exception && (info.status ?? 0) >= 500 ? info.exception : undefined;
  const rows: [string, string | number | undefined][] = [
    ["Status", info.status],
    ["Code", info.code],
    ["Detail", info.detail],
    ["Endpoint", info.endpoint],
    ["Request id", info.requestId],
    ["Exception", exception?.type],
    ["Message", exception?.message],
  ];
  return (
    <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 font-mono text-xs opacity-80">
      {rows.filter(([, value]) => value !== undefined && value !== "").map(([name, value]) => (
        <div key={name} className="contents">
          <dt>{name}</dt>
          <dd className="break-all">{redact(String(value))}</dd>
        </div>
      ))}
    </dl>
  );
}

/** `<Alert>` for a caught error: the same message as before, plus `<ErrorDetails>` under it when verbose. */
export function ErrorAlert({ error, tone = "red" }: { error?: string | Failure | null; tone?: "red" | "amber" }) {
  if (!error) return null;
  const shown = typeof error === "string" ? { message: error } : error;
  return (
    <Alert tone={tone}>
      {shown.message}
      <ErrorDetails info={shown.info} />
    </Alert>
  );
}

export function Spinner({ label }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 text-sm text-ink-500">
      <SpinnerIcon />
      {label}
    </div>
  );
}

export function EmptyState({ icon, title, children }: { icon: ReactNode; title: string; children?: ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center px-6 py-14 text-center">
      <div className="mb-3 rounded-full bg-ink-100 p-3 text-ink-500">{icon}</div>
      <p className="font-medium text-ink-800">{title}</p>
      {children && <div className="mt-1 max-w-md text-sm text-ink-500">{children}</div>}
    </div>
  );
}

export function Modal({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent title={title}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        <DialogBody>{children}</DialogBody>
      </DialogContent>
    </Dialog>
  );
}

/** A destructive action that asks for confirmation inline, without a native dialog. */
export function ConfirmButton({
  label,
  confirmLabel,
  onConfirm,
  variant = "danger",
}: {
  label: string;
  confirmLabel?: string;
  onConfirm: () => Promise<void> | void;
  variant?: Variant;
}) {
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!armed) return;
    const t = setTimeout(() => { setArmed(false); }, 4000);
    return () => { clearTimeout(t); };
  }, [armed]);
  return (
    <Button
      variant={armed ? "danger" : variant}
      busy={busy}
      className="px-2.5 py-1.5 text-xs"
      onClick={() => {
        if (!armed) { setArmed(true); return; }
        setBusy(true);
        void (async () => {
          try {
            await onConfirm();
          } finally {
            setBusy(false);
            setArmed(false);
          }
        })();
      }}
    >
      {armed ? (confirmLabel ?? `Confirm ${label.toLowerCase()}`) : label}
    </Button>
  );
}
