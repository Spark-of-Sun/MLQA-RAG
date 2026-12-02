import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { GovernanceCenter, ORG_KINDS } from "@/components/governance/governance-center";
import { requireMe } from "@/lib/backend";
import { can } from "@/lib/capabilities";

export const metadata: Metadata = { title: "Governance" };

// Organization-level governance requests, Super Admin only (the layout answers 404 for other roles, blueprint 17.1).
export default async function OrganizationGovernancePage() {
  if (!can(await requireMe(), "org_governance")) notFound();
  return (
    <div className="mx-auto max-w-6xl px-8 py-8">
      <GovernanceCenter title="Organization governance" kinds={ORG_KINDS} />
    </div>
  );
}
