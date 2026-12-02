"use client";

import { useEffect, useState } from "react";

import { ErrorAlert, Spinner } from "@/components/ui";
import { api, failure, type Failure } from "@/lib/api-client";

/** `POST /v1/workspace/tenants/{user_id}/grants/preview` (R-81.4): counts and metadata, never chunk text. */
interface Preview {
  count: number;
  truncated: boolean;
  effective_now: boolean;
  membership_status: string;
  matters: { matter_id: string; label: string; max_tier: number | null; walled: boolean; count: number }[];
  documents: {
    document_id: string;
    title: string | null;
    matter_label: string;
    tier: number;
    page_count: number | null;
    basis: "grant" | "owner";
  }[];
}

/** What the member could retrieve if this grant were saved (walls and tier ceilings applied; private documents and
 *  document text are never part of the preview). Shown in the grants editor. */
export function GrantsPreview({ userId, matterId, maxTier }: { userId: string; matterId: string; maxTier: number | null }) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!userId) return;
    let live = true;
    const timer = window.setTimeout(() => {
      setLoading(true);
      setError(null);
      api
        .post<Preview>(`workspace/tenants/${userId}/grants/preview`, {
          grants: [{ matter_id: matterId, max_tier: maxTier }],
        })
        .then(
          (p) => { if (live) setPreview(p); },
          (e: unknown) => { if (live) setError(failure(e)); },
        )
        .finally(() => { if (live) setLoading(false); });
    }, 300);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [userId, matterId, maxTier]);

  if (!userId) return null;
  const here = preview?.matters.find((m) => m.matter_id === matterId);
  return (
    <div className="mt-3 rounded-lg border border-ink-100 bg-ink-50 p-3 text-sm" aria-live="polite">
      <p className="font-medium text-ink-800">Preview of what this member could retrieve</p>
      {loading && !preview && <Spinner label="Checking access…" />}
      <ErrorAlert error={error} />
      {preview && (
        <>
          <p className="mt-1 text-ink-700">
            {here?.walled
              ? "A wall blocks this member from the matter, so no document here would be retrievable."
              : `${here?.count ?? 0} document${here?.count === 1 ? "" : "s"} in this matter, ${preview.count} across all their matters.`}
          </p>
          {!preview.effective_now && (
            <p className="mt-1 text-xs text-amber-700">
              Access starts once the member&apos;s membership is approved and active.
            </p>
          )}
          {preview.documents.length > 0 && (
            <ul className="mt-2 max-h-40 space-y-1 overflow-y-auto text-xs text-ink-600">
              {preview.documents.map((d) => (
                <li key={d.document_id}>
                  {d.title || "Untitled document"} · {d.matter_label} · tier {d.tier}
                  {d.basis === "owner" ? " · their own" : ""}
                </li>
              ))}
            </ul>
          )}
          {preview.truncated && <p className="mt-1 text-xs text-ink-500">Showing the most recent documents only.</p>}
        </>
      )}
    </div>
  );
}
