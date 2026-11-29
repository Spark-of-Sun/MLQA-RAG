import { redirect } from "next/navigation";
import type { ReactNode } from "react";

import { AppShell } from "@/components/app-shell";
import { requireMe } from "@/lib/backend";

export default async function AppLayout({ children }: { children: ReactNode }) {
  const me = await requireMe();
  if (!me.membership?.active) redirect("/onboarding");
  // R-9.2: a weakened control is disclosed, not hidden.
  const ownerLinked = me.membership.role === "tenant" && me.membership.workspace?.owner_linked_admin === true;
  return (
    <AppShell me={me}>
      {ownerLinked && (
        <div role="note" className="border-b border-amber-200 bg-amber-50 px-6 py-2 text-sm text-amber-800">
          This workspace is administered by the organization owner.
        </div>
      )}
      {children}
    </AppShell>
  );
}
