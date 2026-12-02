import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

// shadcn/ui Alert. Red is announced as an alert; the other tones as a status.
export const alertVariants = cva("rounded-lg border px-3.5 py-2.5 text-sm", {
  variants: {
    tone: {
      red: "border-rose-200 bg-rose-50 text-rose-800",
      amber: "border-amber-200 bg-amber-50 text-amber-900",
      green: "border-emerald-200 bg-emerald-50 text-emerald-800",
      blue: "border-brand-200 bg-brand-50 text-brand-900",
    },
  },
  defaultVariants: { tone: "red" },
});

export type AlertTone = NonNullable<VariantProps<typeof alertVariants>["tone"]>;

export function Alert({ className, tone, role, ...props }: ComponentProps<"div"> & VariantProps<typeof alertVariants>) {
  return (
    <div
      data-slot="alert"
      role={role ?? ((tone ?? "red") === "red" ? "alert" : "status")}
      className={cn(alertVariants({ tone }), className)}
      {...props}
    />
  );
}

export function AlertTitle({ className, ...props }: ComponentProps<"p">) {
  return <p data-slot="alert-title" className={cn("font-medium", className)} {...props} />;
}

export function AlertDescription({ className, ...props }: ComponentProps<"div">) {
  return <div data-slot="alert-description" className={cn("mt-0.5", className)} {...props} />;
}
