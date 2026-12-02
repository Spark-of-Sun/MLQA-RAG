import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { AccountSecurity, accountPageVisible } from "@/components/account/account-security";
import { ProfileForm } from "@/components/account/profile-form";
import { requireMe } from "@/lib/backend";
import { hasFeature } from "@/lib/features";

export const metadata: Metadata = { title: "Profile" };

export default async function ProfilePage() {
  const me = await requireMe();
  // The profile form is a frozen MVP-only feature (DEV-21, pending Q-04): shown only while `profiles` is on, like its
  // API. The sign-in methods and sessions (task 23.3) follow their own features; with none of them on, no page.
  const profiles = hasFeature(me, "profiles");
  if (!accountPageVisible(me, profiles)) notFound();
  return (
    <>
      {profiles && <ProfileForm role={me.membership?.role ?? "tenant"} />}
      <AccountSecurity me={me} header={!profiles} />
    </>
  );
}
