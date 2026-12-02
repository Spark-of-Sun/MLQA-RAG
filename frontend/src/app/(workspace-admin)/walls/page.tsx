import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { GovernanceCenter, WORKSPACE_KINDS } from "@/components/governance/governance-center";
import { Matters } from "@/components/manage/matters";
import { Walls } from "@/components/manage/walls";
import { requireMe } from "@/lib/backend";
import { can } from "@/lib/capabilities";

export const metadata: Metadata = { title: "Matters and walls" };

// Ethical walls and their lift requests, admin only (blueprint 17.1). Lifting a wall is a `wall_lift` governance
// request; `private_read_enable` can be started here too. Both lists show the admin's own requests.
export default async function WallsPage() {
  const me = await requireMe();
  if (!can(me, "walls")) notFound();
  return (
    <div className="mx-auto max-w-6xl space-y-10 px-8 py-8">
      <Matters />
      <Walls canLift={can(me, "workspace_governance")} />
      {can(me, "workspace_governance") && (
        <GovernanceCenter
          embedded
          title="Wall lifts and private reading"
          subtitle="Lifting a wall or enabling admin private reading needs a second approver and a waiting period. Enter the wall ID for a lift."
          kinds={WORKSPACE_KINDS}
        />
      )}
    </div>
  );
}
