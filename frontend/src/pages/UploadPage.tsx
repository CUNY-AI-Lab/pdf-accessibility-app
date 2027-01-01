import { useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Link, useNavigate } from "react-router-dom";
import { useBudget, useCreateJobs, useOptions } from "../api/jobs";
import FileDropzone, { type FileDropzoneHandle } from "../components/FileDropzone";
import { ArrowRightIcon, XIcon } from "../components/Icons";
import { useMachine } from "../hooks/useMachine";
import { useUnsavedWork } from "../hooks/useUnsavedWork";
import { announce } from "../state/announcer";
import { budgetNotice } from "../state/budget";
import { emptyUpload, MAX_UPLOAD_BYTES, runUploadBatch, unsentUploads, uploadKey, uploadTransition, type UploadOutcome } from "../state/upload";
import { countOf, formatBytes } from "../utils/format";
import { countPages } from "../utils/pdfPages";
import { PIPELINE_STEPS } from "../utils/steps";

const OUTCOME_LABELS: Record<UploadOutcome["status"], string> = {
  selected: "ready to send",
  uploading: "sending",
  refused: "can't be sent",
  failed: "wasn't sent",
};

export default function UploadPage() {
  const navigate = useNavigate();
  const createJobs = useCreateJobs();
  const { state, send, read } = useMachine(emptyUpload, uploadTransition);
  const { items, sent, batch, stopped } = state;
  const busy = batch !== null;
  const unsent = unsentUploads(state);
  const unsaved = busy || unsent.length > 0;
  const untried = items.filter(({ outcome }) => outcome.status === "selected" || outcome.status === "uploading").length;
  useUnsavedWork(unsaved);

  // Pages in each chosen file, once counted; null when a file can't be counted.
  const [pageCounts, setPageCounts] = useState<ReadonlyMap<string, number | null>>(new Map());
  const budget = useBudget(items.length > 0);
  const counted = unsent.every(({ id }) => pageCounts.has(id));
  const notice = busy || !counted ? null : budgetNotice(budget, unsent.map(({ id }) => pageCounts.get(id) ?? null));
  const warning = notice?.level === "warning" ? notice.text : null;
  useEffect(() => { if (warning) announce(warning); }, [warning]);
  const emailOffered = useOptions()?.email_when_done === true;
  const [email, setEmail] = useState(false);

  // Someone who leaves partway was asked first; nothing more is sent, and they stay where they went.
  const left = useRef(false);
  useEffect(() => {
    left.current = false;
    return () => { left.current = true; };
  }, []);
  // The move waits until the page holds nothing, or it would be asked about.
  const [next, setNext] = useState<string | null>(null);
  useEffect(() => { if (next !== null && !unsaved) navigate(next); }, [next, unsaved, navigate]);

  const dropzone = useRef<FileDropzoneHandle>(null);
  const removeButtons = useRef(new Map<string, HTMLButtonElement>());
  const handleFiles = (files: File[]) => {
    if (read().batch !== null) return;
    const after = send({ type: "add", files });
    const refused = after.items.length - unsentUploads(after).length;
    announce(`${countOf(unsentUploads(after).length, "PDF")} ready to send.${refused > 0 ? ` ${countOf(refused, "file")} can't be sent.` : ""}`);
    void countAll(files);
  };
  // One at a time: each file is read whole.
  const countAll = async (files: File[]) => {
    for (const file of files) {
      const pages = file.size > MAX_UPLOAD_BYTES ? null : await countPages(file);
      setPageCounts((counts) => new Map(counts).set(uploadKey(file), pages));
    }
  };
  const handleUpload = async () => {
    if (read().batch !== null || unsentUploads(read()).length === 0) return;
    const { length } = unsentUploads(read());
    announce(`Sending ${countOf(length, "PDF")}.`);
    const result = await runUploadBatch(
      read, send,
      (file) => createJobs.mutateAsync({ file, pages: pageCounts.get(uploadKey(file)), email }),
      crypto.randomUUID(),
      () => left.current,
    );
    const { length: remaining } = unsentUploads(result);
    if (remaining === 0) setNext(result.sent.length === 1 ? `/jobs/${result.sent[0].id}` : "/dashboard");
    else if (!left.current) announce([`${length - remaining} sent, ${remaining} not sent.`, result.stopped].filter(Boolean).join(" "));
  };
  const removeFile = (id: string) => {
    if (busy) return;
    const index = items.findIndex((item) => item.id === id);
    const neighbor = items[index + 1] ?? items[index - 1];
    announce(`Removed ${items[index].file.name}.`);
    // Render the removal now so focus can move off the removed button.
    flushSync(() => send({ type: "remove", id }));
    (neighbor ? removeButtons.current.get(neighbor.id) : dropzone.current)?.focus();
  };

  return (
    <div>
      <div className="text-center mb-8">
        <h1 className="mb-3">Make PDFs accessible</h1>
        <p className="sm:text-lg text-ink-muted max-w-xl mx-auto text-balance">
          The app tags your PDF for screen readers, describes its images, and checks
          the result against the PDF/UA standard.
        </p>
      </div>

      <div className="max-w-2xl mx-auto">
        <FileDropzone ref={dropzone} onFiles={handleFiles} disabled={busy} />

        {(items.length > 0 || sent.length > 0) && (
          <section className="mt-6" aria-labelledby="chosen-files">
            <h2 id="chosen-files" className="text-sm font-semibold mb-3">
              Your PDFs
            </h2>

            {sent.length > 0 && (
              <p className="mb-3 text-sm text-ink">
                {sent.length} sent.{!busy && <>{" "}<Link to="/dashboard" className="link">{sent.length === 1 ? "See it" : "See them"} on the dashboard</Link></>}
              </p>
            )}
            {notice && (
              <p className={`mb-3 px-4 py-3 rounded-lg text-sm ${notice.level === "warning" ? "bg-warning-light text-ink border border-warning/40" : "text-ink-muted"}`}>
                {notice.level === "warning" && <strong>Check your budget. </strong>}
                {notice.text}
              </p>
            )}
            {stopped && unsent.length > 0 && (
              <p className="mb-3 px-4 py-3 rounded-lg text-sm bg-warning-light text-ink border border-warning/40">
                <strong>{unsent.length} not sent yet. </strong>
                {stopped}
              </p>
            )}

            {emailOffered && (
              <div className="mb-4 flex items-start gap-3">
                <input
                  id="email-when-done"
                  type="checkbox"
                  checked={email}
                  onChange={(event) => setEmail(event.target.checked)}
                  disabled={busy}
                  aria-describedby="email-when-done-help"
                  className="mt-0.5 size-5 shrink-0 accent-accent"
                />
                <div>
                  <label htmlFor="email-when-done" className="text-sm font-semibold">
                    Email me when they're done
                  </label>
                  <p id="email-when-done-help" className="text-sm text-ink-muted">
                    We'll send one email for all of them to the address you use for the CUNY AI Lab,
                    or write sooner if you need to sign in again. You can close this page once your
                    PDFs are sent.
                  </p>
                </div>
              </div>
            )}

            {/* Before the list, so nobody has to go through every file to reach it. */}
            <button
              type="button"
              onClick={handleUpload}
              // While sending it stays focusable, so a failure leaves focus here to retry.
              aria-disabled={busy}
              disabled={!busy && unsent.length === 0}
              className="btn btn-primary w-full min-h-12"
            >
              {busy ? (
                <>
                  <svg aria-hidden="true" className="animate-spin w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M12 2a10 10 0 0 1 10 10" strokeLinecap="round" />
                  </svg>
                  {batch.total > 1 ? `Sending (${batch.total - untried} of ${batch.total} done)` : "Sending…"}
                </>
              ) : (
                <>
                  Start processing
                  <ArrowRightIcon size={14} />
                </>
              )}
            </button>

            <ul className="mt-4 space-y-2">
              {items.map(({ id, file, outcome }) => {
                const problem = outcome.status === "failed" || outcome.status === "refused" ? outcome.error : null;
                return (
                  <li
                    key={id}
                    className={`flex items-center justify-between gap-3 px-4 py-3 rounded-lg bg-surface border ${problem ? "border-error/40" : "border-line"}`}
                  >
                    <div className="flex items-center gap-3 min-w-0">
                      <div className="w-8 h-8 rounded-lg bg-accent-light text-accent flex items-center justify-center shrink-0">
                        <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                          <polyline points="14 2 14 8 20 8" />
                        </svg>
                      </div>
                      <div className="min-w-0">
                        <p className="text-sm font-medium text-ink wrap-anywhere">
                          {file.name}
                        </p>
                        <p className={`text-xs ${problem ? "text-error" : "text-ink-muted"}`}>
                          {formatBytes(file.size)} · {OUTCOME_LABELS[outcome.status]}{problem && `: ${problem}`}
                        </p>
                      </div>
                    </div>
                    <button
                      ref={(node) => {
                        if (node) removeButtons.current.set(id, node);
                        return () => { removeButtons.current.delete(id); };
                      }}
                      type="button"
                      onClick={() => removeFile(id)}
                      disabled={busy}
                      className="grid size-8 shrink-0 place-items-center rounded-lg text-ink-muted hover:bg-error-light hover:text-error transition-colors"
                      aria-label={`Remove ${file.name}`}
                    >
                      <XIcon size={14} />
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>

      <section className="card max-w-2xl mx-auto mt-10 p-6">
        <h2 className="text-lg mb-2">What to expect</h2>
        <p className="text-sm text-ink-muted mb-5">
          A short PDF takes a few minutes once it starts, and a long one can take an hour or more.
          You get an accessible PDF and a report on what was checked.
        </p>
        <ol className="grid gap-x-6 gap-y-4 sm:grid-cols-2">
          {PIPELINE_STEPS.map((step, index) => (
            <li key={step.name} className="flex items-start gap-3">
              <span aria-hidden="true" className="grid size-7 shrink-0 place-items-center rounded-full bg-accent-deep text-xs font-semibold text-white">
                {index + 1}
              </span>
              <div>
                <p className="text-sm font-semibold">{step.label}</p>
                <p className="text-xs text-ink-muted">{step.description}</p>
              </div>
            </li>
          ))}
        </ol>
      </section>
    </div>
  );
}
