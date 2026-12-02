"use client";

import { X } from "lucide-react";
import { createContext, useContext, useEffect, useRef, type ComponentProps, type ReactNode } from "react";

import { cn } from "@/lib/utils";

// shadcn/ui Dialog API (Dialog, DialogContent, DialogHeader, DialogTitle, DialogBody). Implemented without Radix:
// Radix's scroll lock injects <style> tags without the CSP nonce, which the strict style-src (lib/csp.ts) blocks.
// Escape and a click on the backdrop close it; focus moves into the dialog when it opens.

const DialogContext = createContext<{ close: () => void }>({ close: () => undefined });

export function Dialog({ open, onOpenChange, children }: { open: boolean; onOpenChange: (open: boolean) => void; children: ReactNode }) {
  if (!open) return null;
  return <DialogContext.Provider value={{ close: () => { onOpenChange(false); } }}>{children}</DialogContext.Provider>;
}

export function DialogContent({ className, children, title, ...props }: ComponentProps<"div"> & { title: string }) {
  const { close } = useContext(DialogContext);
  const ref = useRef<HTMLDivElement>(null);
  // The latest close callback, so a parent re-render (a new inline onClose) neither re-binds nor steals focus.
  const closeRef = useRef(close);
  useEffect(() => { closeRef.current = close; }, [close]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") closeRef.current(); };
    window.addEventListener("keydown", onKey);
    ref.current?.focus();
    return () => { window.removeEventListener("keydown", onKey); };
  }, []);
  return (
    <div data-slot="dialog-overlay" className="fixed inset-0 z-50 flex items-center justify-center bg-overlay p-4 backdrop-blur-[2px]" onMouseDown={close}>
      <div
        ref={ref}
        data-slot="dialog-content"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        onMouseDown={(e) => { e.stopPropagation(); }}
        className={cn("w-full max-w-lg rounded-2xl border border-transparent bg-raised shadow-xl outline-none dark:border-ink-200", className)}
        {...props}
      >
        {children}
      </div>
    </div>
  );
}

export function DialogHeader({ className, children, ...props }: ComponentProps<"div">) {
  const { close } = useContext(DialogContext);
  return (
    <div data-slot="dialog-header" className={cn("flex items-center justify-between border-b border-ink-100 px-5 py-4", className)} {...props}>
      {children}
      <button type="button" onClick={close} className="rounded-md p-1 text-ink-400 hover:bg-ink-100" aria-label="Close">
        <X className="size-4" />
      </button>
    </div>
  );
}

export function DialogTitle({ className, ...props }: ComponentProps<"h2">) {
  return <h2 data-slot="dialog-title" className={cn("font-semibold text-ink-950", className)} {...props} />;
}

export function DialogBody({ className, ...props }: ComponentProps<"div">) {
  return <div data-slot="dialog-body" className={cn("px-5 py-4", className)} {...props} />;
}
