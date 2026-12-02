import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

// shadcn/ui Button, themed with the app's palette (globals.css). `default` is the solid brand action.
export const buttonVariants = cva(
  "inline-flex items-center justify-center gap-2 rounded-lg text-sm font-medium whitespace-nowrap transition-colors disabled:cursor-not-allowed [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default: "bg-brand-600 text-white hover:bg-accent-hover disabled:bg-brand-600/50",
        secondary: "border border-ink-200 bg-surface text-ink-800 hover:bg-ink-100 disabled:text-ink-400",
        outline: "border border-ink-200 bg-transparent text-ink-800 hover:bg-ink-100 disabled:text-ink-400",
        ghost: "text-ink-600 hover:bg-ink-100 hover:text-ink-900 disabled:text-ink-300",
        destructive: "border border-rose-200 bg-surface text-rose-700 hover:bg-rose-50 disabled:text-rose-300",
        link: "text-link underline-offset-2 hover:underline",
      },
      size: {
        default: "px-3.5 py-2",
        sm: "px-2.5 py-1.5 text-xs",
        icon: "size-8 p-0",
      },
    },
    defaultVariants: { variant: "default", size: "default" },
  },
);

export type ButtonProps = ComponentProps<"button"> & VariantProps<typeof buttonVariants> & { asChild?: boolean };

export function Button({ className, variant, size, asChild = false, type, ...props }: ButtonProps) {
  const Comp = asChild ? Slot : "button";
  return (
    <Comp
      data-slot="button"
      type={asChild ? undefined : (type ?? "button")}
      className={cn(buttonVariants({ variant, size }), className)}
      {...props}
    />
  );
}
