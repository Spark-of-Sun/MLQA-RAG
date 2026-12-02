import { Loader2 } from "lucide-react";
import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

// shadcn/ui Spinner: the icon only, hidden from assistive technology; the visible label next to it is what is read.
export function SpinnerIcon({ className, ...props }: ComponentProps<"svg">) {
  return <Loader2 aria-hidden className={cn("size-4 animate-spin", className)} {...props} />;
}
