"use client";

import { ClipboardCheck } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { Button, ConfirmButton, EmptyState, ErrorAlert, Modal, PageHeader, Spinner, StatusBadge } from "@/components/ui";
import { Label, Textarea } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { LocalTime } from "@/components/local-time";
import { api, failure, type Failure } from "@/lib/api-client";

interface ReviewRow {
  id: string;
  kind: string;
  subject_id: string;
  state: "open" | "closed";
  due_at: string;
  created_at: string;
}

const KIND_LABEL: Record<string, string> = {
  emergency_access: "Emergency access",
  break_glass: "Break-glass session",
  ocr_review: "OCR review",
  citation_failure: "Citation failure",
};

export function Reviews() {
  const [rows, setRows] = useState<ReviewRow[] | null>(null);
  const [error, setError] = useState<string | Failure | null>(null);
  const [closing, setClosing] = useState<ReviewRow | null>(null);
  const [outcome, setOutcome] = useState("");

  const load = useCallback(async () => {
    try {
      setRows(await api.get<ReviewRow[]>("workspace/review-queue"));
    } catch (e) {
      setError(failure(e));
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  async function close() {
    if (!closing) return;
    try {
      await api.post(`workspace/review-queue/${closing.id}/close`, { outcome });
      setClosing(null);
      setOutcome("");
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  // An emergency access still running can be ended from its review item (`subject_id` is the access exception).
  async function revoke(r: ReviewRow) {
    setError(null);
    try {
      await api.post(`access/emergency/${r.subject_id}/end`);
      await load();
    } catch (e) {
      setError(failure(e));
    }
  }

  const overdue = (r: ReviewRow) => r.state === "open" && new Date(r.due_at).getTime() < Date.now();
  return (
    <div>
      <PageHeader title="Review queue" subtitle="Every emergency access must be reviewed within 72 hours; overdue items alert at 48 and 72 hours." />
      {error && <ErrorAlert error={error} />}
      {rows === null ? <Spinner label="Loading reviews" /> : rows.length === 0 ? (
        <EmptyState icon={<ClipboardCheck aria-hidden />} title="Nothing to review" />
      ) : (
        <Table className="mt-4">
          <TableHeader><TableRow><TableHead>Item</TableHead><TableHead>Opened</TableHead><TableHead>Due</TableHead><TableHead>State</TableHead><TableHead /></TableRow></TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.id}>
                <TableCell>{KIND_LABEL[r.kind] ?? r.kind}</TableCell>
                <TableCell><LocalTime iso={r.created_at} /></TableCell>
                <TableCell className={overdue(r) ? "font-medium text-rose-700" : ""}><LocalTime iso={r.due_at} />{overdue(r) ? " (overdue)" : ""}</TableCell>
                <TableCell><StatusBadge status={r.state} /></TableCell>
                <TableCell className="space-x-1 text-right whitespace-nowrap">
                  {r.state === "open" && r.kind === "emergency_access" &&
                    <ConfirmButton label="End access" onConfirm={() => revoke(r)} />}
                  {r.state === "open" && <Button variant="secondary" onClick={() => { setClosing(r); }}>Close</Button>}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {closing && (
        <Modal title={`Close: ${KIND_LABEL[closing.kind] ?? closing.kind}`} onClose={() => { setClosing(null); }}>
          <Label className="block" htmlFor="review-outcome">Outcome</Label>
          <Textarea id="review-outcome" className="mt-1" rows={4}
            value={outcome} maxLength={2000} onChange={(e) => { setOutcome(e.target.value); }} />
          <Button className="mt-3" disabled={outcome.trim().length < 3} onClick={() => void close()}>Record and close</Button>
        </Modal>
      )}
    </div>
  );
}
