"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

import { Alert, Button, ErrorAlert, Spinner } from "@/components/ui";
import { Dialog, DialogBody, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/input";
import { api, failure, type Failure } from "@/lib/api-client";

/** `GET /v1/documents/{id}/pages/{n}` (task 23.5): the page image and the quarantined text on that page. */
interface PageChunk {
  id: string;
  ordinal: number;
  page_start: number | null;
  page_end: number | null;
  char_start: number | null;
  char_end: number | null;
  ocr_confidence: number | null;
  section: string | null;
  text: string;
}

interface PageData {
  document_id: string;
  page: number;
  page_count: number;
  quarantined_pages: number[];
  image: string | null;
  image_type: string | null;
  chunks: PageChunk[];
}

interface ReviewResult {
  released_chunks: number;
  corrected_chunks: number;
  version: number | null;
}

/**
 * OCR review (blueprint 17.2 library, R-42.4, R-81.2): each page read by OCR with low confidence is shown as an image
 * beside its extracted text. The owner or admin corrects the text; submitting creates a new document version whose
 * corrected passages keep their page and character offsets (`text_source = human_corrected`). Submitting with no
 * change accepts the OCR text as it is. Edits on several pages are kept until submitted.
 */
export function OcrReview({
  docId,
  title,
  onClose,
  onDone,
}: {
  docId: string;
  title: string;
  onClose: () => void;
  onDone: (message: string) => void;
}) {
  const [page, setPage] = useState(1);
  const [data, setData] = useState<PageData | null>(null);
  const [original, setOriginal] = useState<Record<string, string>>({});
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | Failure | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(
    async (n: number) => {
      setError(null);
      try {
        const next = await api.get<PageData>(`documents/${docId}/pages/${n}`);
        const first = next.quarantined_pages[0];
        if (n === 1 && first !== undefined && !next.quarantined_pages.includes(1)) {
          setPage(first); // open on the first page that waits for review
          return;
        }
        setData(next);
        setOriginal((prev) => ({ ...prev, ...Object.fromEntries(next.chunks.map((c) => [c.id, c.text])) }));
      } catch (e) {
        setError(failure(e));
      }
    },
    [docId],
  );

  useEffect(() => {
    void load(page);
  }, [load, page]);

  const changed = useMemo(
    () => Object.entries(edits).filter(([id, text]) => text.trim() && text !== original[id]),
    [edits, original],
  );

  async function submit() {
    setBusy(true);
    setError(null);
    try {
      const result = await api.post<ReviewResult>(`documents/${docId}/ocr-review`, {
        corrections: changed.map(([chunk_id, text]) => ({ chunk_id, text: text.trim() })),
      });
      onDone(
        result.corrected_chunks
          ? `Saved ${result.corrected_chunks} corrected passage${result.corrected_chunks === 1 ? "" : "s"} as version ${result.version ?? ""}. “${title}” is searchable now.`
          : `Accepted the OCR text. “${title}” is searchable now.`,
      );
    } catch (e) {
      setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent title={`Review OCR: ${title}`} className="max-w-6xl">
        <DialogHeader>
          <DialogTitle>Review OCR: {title}</DialogTitle>
        </DialogHeader>
        <DialogBody>
          {data === null ? (
            error ? <ErrorAlert error={error} /> : <Spinner label="Loading the page…" />
          ) : (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-2 text-xs text-ink-600">
                <span>Pages waiting for review:</span>
                {data.quarantined_pages.map((n) => (
                  <button
                    key={n}
                    type="button"
                    onClick={() => { setPage(n); }}
                    aria-current={n === data.page ? "page" : undefined}
                    className={`rounded-md px-2 py-1 font-medium ${n === data.page ? "bg-inverse text-on-inverse" : "bg-ink-100 hover:bg-surface-hover"}`}
                  >
                    {n}
                  </button>
                ))}
                <span className="ml-auto">Page {data.page} of {data.page_count}</span>
              </div>
              <div className="grid gap-4 md:grid-cols-2">
                <div className="max-h-[65vh] overflow-auto rounded-lg border border-ink-200 bg-ink-50">
                  {data.image ? (
                    <img
                      src={`data:${data.image_type ?? "image/png"};base64,${data.image}`}
                      alt={`Page ${data.page} of ${title}`}
                      className="w-full"
                    />
                  ) : (
                    <p className="p-4 text-sm text-ink-500">No page image is available for this file type.</p>
                  )}
                </div>
                <div className="max-h-[65vh] space-y-3 overflow-auto">
                  {data.chunks.length === 0 ? (
                    <p className="text-sm text-ink-500">Nothing on this page waits for review.</p>
                  ) : (
                    data.chunks.map((c) => (
                      <label key={c.id} className="block">
                        <span className="mb-1 block text-xs text-ink-500">
                          {c.section ? `${c.section} · ` : ""}
                          {c.ocr_confidence !== null ? `OCR confidence ${Math.round(c.ocr_confidence * 100)}%` : "OCR text"}
                        </span>
                        <Textarea
                          rows={8}
                          maxLength={20000}
                          value={edits[c.id] ?? c.text}
                          onChange={(e) => { setEdits((prev) => ({ ...prev, [c.id]: e.target.value })); }}
                          className="font-mono text-xs"
                        />
                      </label>
                    ))
                  )}
                </div>
              </div>
              {error && <ErrorAlert error={error} />}
              <Alert tone="amber">
                Passages stay out of search until you submit. Corrections keep each passage&apos;s page and position, so
                citations still point to the right place in the original.
              </Alert>
              <div className="flex justify-end gap-2">
                <Button variant="secondary" onClick={onClose}>
                  Cancel
                </Button>
                <Button busy={busy} onClick={() => void submit()}>
                  {changed.length ? `Save ${changed.length} correction${changed.length === 1 ? "" : "s"}` : "Accept OCR text"}
                </Button>
              </div>
            </div>
          )}
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
