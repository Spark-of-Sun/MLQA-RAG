import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { Reviews } from "@/components/manage/reviews";
import { requireMe } from "@/lib/backend";
import { can } from "@/lib/capabilities";

export const metadata: Metadata = { title: "Review queue" };

// OCR and emergency-access reviews, admin only (blueprint 17.1).
export default async function ReviewPage() {
  if (!can(await requireMe(), "review")) notFound();
  return (
    <div className="mx-auto max-w-6xl px-8 py-8">
      <Reviews />
    </div>
  );
}
