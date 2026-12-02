// Sign out one session of the signed-in user by its handle (task 23.3; R-20.4, R-81.5). Another user's handle, an
// expired one and a malformed one all answer the same 404. The next request with the deleted session is not signed in.
import { NextResponse, type NextRequest } from "next/server";

import { HANDLE, caller, fail } from "../common";

export async function DELETE(request: NextRequest, context: { params: Promise<{ handle: string }> }) {
  const who = await caller(request);
  if (who instanceof NextResponse) return who;
  const { handle } = await context.params;
  if (!HANDLE.test(handle) || !(await who.store.deleteHandle(who.sub, handle))) {
    return fail(request, 404, "not_found", "Not Found");
  }
  return NextResponse.json({ signed_out: 1, current: handle === who.handle }, { headers: { "cache-control": "no-store" } });
}
