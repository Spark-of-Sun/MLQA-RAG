"use client";

import { Download, ScanText, SlidersHorizontal } from "lucide-react";
import { useEffect, useState } from "react";

import { OcrReview } from "@/components/library/ocr-review";
import { Button, ErrorAlert, Modal } from "@/components/ui";
import { Input, Label, NativeSelect } from "@/components/ui/input";
import { ApiError, api, BFF_BASE, errorInfoOf, failure, type Failure } from "@/lib/api-client";
import type { components } from "@/lib/api-schema";
import type { DocumentRow, Me } from "@/lib/types";

/** The fields task 23.5 adds to each library row (`GET /v1/documents`). */
type ControlledDoc = DocumentRow & { lifecycle?: string; matter_id?: string | null; tier?: number };

interface Matter {
  id: string;
  label: string;
  kind: string;
  closed_at?: string | null;
}

export const TIERS: { value: number; label: string }[] = [
  { value: 1, label: "1 · Internal" },
  { value: 2, label: "2 · Confidential" },
  { value: 3, label: "3 · Privileged or PHI" },
  { value: 4, label: "4 · Restricted" },
];

// One `/v1/me` read for every row of the library: the enabled flags decide which controls are shown (convenience
// only; the gateway answers 404 for a disabled feature's routes).
let featureRead: Promise<ReadonlySet<string>> | null = null;
function enabledFeatures(): Promise<ReadonlySet<string>> {
  featureRead ??= api.get<Me>("me").then(
    (me) => new Set(me.features ?? []),
    () => new Set<string>(),
  );
  return featureRead;
}

async function downloadOriginal(doc: DocumentRow) {
  // The gateway answers the original's bytes after re-checking visibility under RLS (R-75.1).
  const response = await fetch(`${BFF_BASE}/documents/${doc.id}/download`, { cache: "no-store" });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    const info = errorInfoOf(body, response, `GET /api/backend/documents/${doc.id}/download`);
    throw new ApiError(response.status, info.detail ?? `Download failed (${response.status}).`, info);
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = doc.filename || doc.title;
  link.click();
  setTimeout(() => { URL.revokeObjectURL(url); }, 10_000);
}

function TierMatterDialog({
  doc,
  isAdmin,
  onClose,
  onSaved,
}: {
  doc: ControlledDoc;
  isAdmin: boolean;
  onClose: () => void;
  onSaved: (message: string) => void;
}) {
  const [title, setTitle] = useState(doc.title);
  const [matter, setMatter] = useState<string>(doc.matter_id ?? "");
  const [tier, setTier] = useState<number>(doc.tier ?? 1);
  const [matters, setMatters] = useState<Matter[] | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    // Only the workspace admin lists matters; a member keeps the document's current matter or makes it private.
    if (!isAdmin) return;
    api.get<Matter[]>("workspace/matters").then(
      (rows) => { setMatters(rows.filter((m) => !m.closed_at)); },
      () => { setMatters([]); },
    );
  }, [isAdmin]);

  async function save() {
    setBusy(true);
    setError(null);
    const body: components["schemas"]["DocumentPatch"] = { confidentiality_tier: tier, matter_id: matter || null };
    if (title.trim() && title.trim() !== doc.title) body.title = title.trim();
    try {
      await api.patch(`documents/${doc.id}`, body);
      onSaved(`Updated “${title.trim() || doc.title}”.`);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  const options = matters ?? (doc.matter_id ? [{ id: doc.matter_id, label: "Current matter", kind: "matter" }] : []);
  return (
    <Modal title="Tier and matter" onClose={onClose}>
      <div className="space-y-4">
        <div>
          <Label htmlFor="doc-title">Title</Label>
          <Input id="doc-title" maxLength={200} value={title} onChange={(e) => { setTitle(e.target.value); }} />
        </div>
        <div>
          <Label htmlFor="doc-matter">Matter</Label>
          <NativeSelect id="doc-matter" value={matter} onChange={(e) => { setMatter(e.target.value); }}>
            <option value="">No matter (private to the owner)</option>
            {options.map((m) => (
              <option key={m.id} value={m.id}>
                {m.label}
              </option>
            ))}
          </NativeSelect>
          <p className="mt-1 text-xs text-ink-500">
            On a matter, everyone with a grant on it at this tier or above can retrieve the document.
          </p>
        </div>
        <div>
          <Label htmlFor="doc-tier">Confidentiality tier</Label>
          <NativeSelect id="doc-tier" value={tier} onChange={(e) => { setTier(Number(e.target.value)); }}>
            {TIERS.map((t) => (
              <option key={t.value} value={t.value}>
                {t.label}
              </option>
            ))}
          </NativeSelect>
          <p className="mt-1 text-xs text-ink-500">You can set a tier up to your own ceiling on the matter.</p>
        </div>
        {error && <ErrorAlert error={error} />}
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button busy={busy} onClick={() => void save()}>
            Save
          </Button>
        </div>
      </div>
    </Modal>
  );
}

/**
 * Per-row document controls in the library (blueprint 17.2, R-81.2, task 23.5): download the original, the owner's
 * tier and matter controls (`matters_walls_tiers`), and OCR review for a document waiting in `ocr_review`
 * (`malware_scan_ocr`; the owner or the workspace admin).
 */
export function DocumentControls({
  doc,
  isAdmin,
  onChanged,
}: {
  doc: DocumentRow;
  isAdmin: boolean;
  onChanged: (message: string) => void | Promise<void>;
}) {
  const row = doc as ControlledDoc;
  const [features, setFeatures] = useState<ReadonlySet<string>>(new Set());
  const [open, setOpen] = useState<"tier" | "ocr" | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    void enabledFeatures().then(setFeatures);
  }, []);

  const canEdit = doc.mine && features.has("matters_walls_tiers") && row.lifecycle !== "held";
  const canReview = features.has("malware_scan_ocr") && row.lifecycle === "ocr_review" && (doc.mine || isAdmin);
  const canDownload = doc.status === "ready";

  async function download() {
    setBusy(true);
    setError(null);
    try {
      await downloadOriginal(doc);
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  function done(message: string) {
    setOpen(null);
    void onChanged(message);
  }

  return (
    <div className="inline-flex flex-col items-end gap-1">
      <div className="flex justify-end gap-1">
        {row.tier !== undefined && features.has("matters_walls_tiers") && (
          <span className="self-center text-[11px] text-ink-500" title="Confidentiality tier">
            Tier {row.tier}
          </span>
        )}
        {canReview && (
          <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => { setOpen("ocr"); }}>
            <ScanText className="size-3.5" aria-hidden /> Review OCR
          </Button>
        )}
        {canEdit && (
          <Button variant="ghost" className="px-2.5 py-1.5 text-xs" onClick={() => { setOpen("tier"); }} title="Tier and matter">
            <SlidersHorizontal className="size-3.5" aria-hidden />
            <span className="sr-only">Tier and matter</span>
          </Button>
        )}
        {canDownload && (
          <Button variant="ghost" busy={busy} className="px-2.5 py-1.5 text-xs" onClick={() => void download()} title="Download the original">
            <Download className="size-3.5" aria-hidden />
            <span className="sr-only">Download</span>
          </Button>
        )}
      </div>
      {error && <ErrorAlert error={error} />}
      {open === "tier" && <TierMatterDialog doc={row} isAdmin={isAdmin} onClose={() => { setOpen(null); }} onSaved={done} />}
      {open === "ocr" && <OcrReview docId={doc.id} title={doc.title} onClose={() => { setOpen(null); }} onDone={done} />}
    </div>
  );
}
