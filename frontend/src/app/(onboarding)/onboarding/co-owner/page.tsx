import type { Metadata } from "next";
import { redirect } from "next/navigation";

import { CoOwnerAccept } from "@/components/onboarding/co-owner-accept";
import { homeFor, requireMe } from "@/lib/backend";

// The invite link carries the code in the fragment; no-referrer keeps the page URL out of outgoing requests.
export const metadata: Metadata = { title: "Accept co-owner invitation", referrer: "no-referrer" };

export default async function CoOwnerAcceptPage() {
  const me = await requireMe();
  if (me.membership?.active) redirect(homeFor(me));
  return <CoOwnerAccept me={me} />;
}
