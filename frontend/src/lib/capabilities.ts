import { featuresOf, type Feature } from "@/lib/features";
import type { Me, Role } from "@/lib/types";

/**
 * What the signed-in principal may open (blueprint 17.1, R-80.3 and R-80.4). Computed only from the principal the
 * gateway resolved (`/v1/me`: role, status, enabled features), never from a role decoded in the browser. Hiding a
 * route is convenience, not control: the gateway still answers 404 for every route a role or feature does not have.
 *
 * | Route                                   | Super Admin               | Admin     | Member | Pending or suspended |
 * | `/onboarding`                           | redirect home if member   | same      | same   | status page          |
 * | `/chat`, `/library`                     | redirect to Manage Admins | yes       | yes    | blocked              |
 * | `/audit`                                | org and admin events      | workspace | own    | blocked              |
 * | `/manage-admins`, `/governance`         | yes                       | 404       | 404    | blocked              |
 * | `/manage-tenants`, `/walls`, `/review`  | 404                       | yes       | 404    | blocked              |
 */
export type Capability =
  | "chat"
  | "library"
  | "audit"
  | "manage_admins"
  | "org_governance"
  | "manage_tenants"
  | "walls"
  | "review"
  | "workspace_governance"
  | "profile";

interface Rule {
  roles: readonly Role[];
  feature?: Feature;
}

const RULES: Record<Capability, Rule> = {
  chat: { roles: ["admin", "tenant"] },
  library: { roles: ["admin", "tenant"] },
  audit: { roles: ["super_admin", "admin", "tenant"] },
  manage_admins: { roles: ["super_admin"] },
  org_governance: { roles: ["super_admin"], feature: "governance_requests" },
  manage_tenants: { roles: ["admin"] },
  walls: { roles: ["admin"], feature: "matters_walls_tiers" },
  review: { roles: ["admin"], feature: "matters_walls_tiers" },
  // Admin-started requests (`wall_lift`, `private_read_enable`) on /walls and the policy section of /manage-tenants.
  workspace_governance: { roles: ["admin"], feature: "governance_requests" },
  profile: { roles: ["super_admin", "admin", "tenant"], feature: "profiles" },
};

/** The capabilities of an active member; none for a pending, rejected or suspended one, or no membership. */
export function capabilitiesOf(me: Me): ReadonlySet<Capability> {
  const m = me.membership;
  if (!m?.active) return new Set();
  const features = featuresOf(me);
  const granted = (Object.keys(RULES) as Capability[]).filter((c) => {
    const rule = RULES[c];
    return rule.roles.includes(m.role) && (!rule.feature || features.has(rule.feature));
  });
  return new Set(granted);
}

export function can(me: Me, capability: Capability): boolean {
  return capabilitiesOf(me).has(capability);
}
