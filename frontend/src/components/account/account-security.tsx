import { Authenticators } from "@/components/account/authenticators";
import { Sessions } from "@/components/account/sessions";
import { PageHeader } from "@/components/ui";
import type { Me } from "@/lib/types";

/**
 * The account page's security sections (task 23.3, R-81.5): the authenticator list with the backup prompt while
 * `auth0_organizations` is on, and the active sessions while `server_side_sessions` is on (their routes 404 otherwise).
 */
export function AccountSecurity({ me, header }: { me: Me; header: boolean }) {
  const features = new Set(me.features ?? []);
  const authenticators = features.has("auth0_organizations");
  const sessions = features.has("server_side_sessions");
  if (!authenticators && !sessions) return null;
  return (
    <div className="mx-auto max-w-3xl px-8 pb-8">
      {header && <div className="pt-8"><PageHeader title="Account" subtitle="Your sign-in methods and sessions." /></div>}
      <div className="space-y-6">
        {authenticators && <Authenticators role={me.membership?.role ?? null} />}
        {sessions && <Sessions />}
      </div>
    </div>
  );
}

/** Whether the account page has anything to show for `me` (the profile form or a security section). */
export function accountPageVisible(me: Me, profiles: boolean): boolean {
  const features = new Set(me.features ?? []);
  return profiles || features.has("auth0_organizations") || features.has("server_side_sessions");
}
