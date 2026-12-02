import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

const FIELD =
  "w-full rounded-md border border-ink-200 bg-surface p-2 text-sm text-ink-900 placeholder:text-ink-400 disabled:cursor-not-allowed disabled:opacity-60";

// shadcn/ui Input, Textarea and NativeSelect. Native elements on purpose: no portal or injected styles (strict CSP).
export function Input({ className, ...props }: ComponentProps<"input">) {
  return <input data-slot="input" className={cn(FIELD, className)} {...props} />;
}

export function Textarea({ className, ...props }: ComponentProps<"textarea">) {
  return <textarea data-slot="textarea" className={cn(FIELD, className)} {...props} />;
}

export function NativeSelect({ className, ...props }: ComponentProps<"select">) {
  return <select data-slot="native-select" className={cn(FIELD, "w-auto", className)} {...props} />;
}

export function Label({ className, ...props }: ComponentProps<"label">) {
  return <label data-slot="label" className={cn("text-sm font-medium text-ink-700", className)} {...props} />;
}
