import { useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useMachine } from "../hooks/useMachine";
import { newVersionOffered } from "../state/newVersion";
import { emptyUpload, MAX_UPLOAD_BYTES, retryableUploads, runUploadBatch, uploadKey, uploadTransition } from "../state/upload";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useBudget, useCreateJobs, useOptions } from "../api/jobs";
import { announce } from "../state/announcer";
import { budgetNotice } from "../state/budget";
import { formatBytes, pluralize } from "../utils/format";
import { countPages } from "../utils/pdfPages";
import FileDropzone, { type FileDropzoneHandle } from "../components/FileDropzone";
import { ArrowRightIcon, XIcon } from "../components/Icons";

const PIPELINE_STEPS = [
  { icon: "M9 5H7a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2", label: "Classify", desc: "Detect document type" },
  { icon: "M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z", label: "OCR", desc: "Extract text from scans" },
  { icon: "M3 3h18v18H3zM3 9h18M9 3v18", label: "Structure", desc: "Analyze layout" },
  { icon: "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z", label: "Alt Text", desc: "Describe images" },
  { icon: "M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z", label: "Tag", desc: "Add PDF/UA tags" },
  { icon: "M9 12l2 2 4-4m6 2a9 9 0 1 1-18 0 9 9 0 0 1 18 0z", label: "Validate", desc: "Check compliance" },
  { icon: "M4 6h16M4 12h10M4 18h7", label: "Fidelity", desc: "Verify output quality" },
];

export default function UploadPage() {
  const navigate = useNavigate();
  const createJobs = useCreateJobs();
  const { state, send, read } = useMachine(emptyUpload, uploadTransition);
  const busy = state.requestId !== null;
  const sent = state.items.filter(({ outcome }) => outcome.status === "accepted").length;
  const toSend = state.items.filter(({ outcome }) => outcome.status !== "refused").length;
  const [params] = useSearchParams();
  const [offered] = useState(() => newVersionOffered(params));
  const [newVersion, setNewVersion] = useState(offered);
  const pipeline = offered && newVersion ? "model_led" : "standard";
  // Pages in each chosen file, once counted; null when a file can't be counted.
  const [pageCounts, setPageCounts] = useState<ReadonlyMap<string, number | null>>(new Map());
  const budget = useBudget(state.items.length > 0);
  const unsent = retryableUploads(state);
  const counted = unsent.every(({ id }) => pageCounts.has(id));
  const notice = busy || !counted ? null : budgetNotice(budget, unsent.map(({ id }) => pageCounts.get(id) ?? null), pipeline === "model_led");
  const warning = notice?.level === "warning" ? notice.text : null;
  useEffect(() => { if (warning) announce(warning); }, [warning]);
  const emailOffered = useOptions()?.email_when_done === true;
  const [wantsEmail, setWantsEmail] = useState(true);
  const email = emailOffered && wantsEmail;
  const dropzone = useRef<FileDropzoneHandle>(null);
  const removeButtons = useRef(new Map<string, HTMLButtonElement>());
  const handleFiles = (files: File[]) => {
    if (read().requestId !== null) return;
    send({ type: "add", files });
    const { length } = read().items;
    announce(`${length} ${pluralize(length, "file")} selected.`);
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
    if (read().requestId !== null || retryableUploads(read()).length === 0) return;
    const { length } = retryableUploads(read());
    announce(`Uploading ${length} ${pluralize(length, "file")}.`);
    const result = await runUploadBatch(read, send, (file) => createJobs.mutateAsync({ file, pipeline, pages: pageCounts.get(uploadKey(file)), email }), crypto.randomUUID());
    // A refused file was never sent; it does not hold the user on this page.
    if (result.items.every((item) => item.outcome.status === "accepted" || item.outcome.status === "refused")) {
      const jobs = result.items.flatMap((item) => item.outcome.status === "accepted" ? item.outcome.jobs : []);
      navigate(jobs.length === 1 ? `/jobs/${jobs[0].id}` : "/dashboard");
    }
  };
  const removeFile = (id: string) => {
    const { items, requestId } = read();
    if (requestId !== null) return;
    const index = items.findIndex((item) => item.id === id);
    const next = items[index + 1] ?? items[index - 1];
    announce(`Removed ${items[index].file.name}.`);
    // Render the removal now so focus can move off the removed button.
    flushSync(() => send({ type: "remove", id }));
    (next ? removeButtons.current.get(next.id) : dropzone.current)?.focus();
  };

  return (
    <div className="animate-fade-in">
      {/* Hero heading */}
      <div className="text-center mb-10">
        <h1 className="text-4xl md:text-5xl text-ink mb-3 tracking-tight">
          Make PDFs accessible
        </h1>
        <p className="text-lg text-ink-muted max-w-lg mx-auto leading-relaxed">
          Upload a PDF and we'll analyze its structure, generate alt text
          for images, add accessibility tags, and validate compliance.
        </p>
      </div>

      {/* Dropzone */}
      <div className="max-w-2xl mx-auto">
        <FileDropzone
          ref={dropzone}
          onFiles={handleFiles}
          disabled={busy}
        />

        {offered && (
          <div className="mt-6 flex items-start gap-3 px-4 py-3 rounded-xl bg-cream border border-ink/6">
            <input
              id="new-version"
              type="checkbox"
              checked={newVersion}
              onChange={(event) => setNewVersion(event.target.checked)}
              disabled={busy}
              aria-describedby="new-version-help"
              className="mt-1 w-4 h-4 accent-accent"
            />
            <div>
              <label htmlFor="new-version" className="text-sm font-semibold text-ink">
                Use the new version (trial)
              </label>
              <p id="new-version-help" className="text-sm text-ink-muted">
                An AI model works through every page and checks how it would be read aloud.
                It takes longer: several minutes for a short PDF, and up to an hour for a long one.
              </p>
            </div>
          </div>
        )}

        {/* Selected files list */}
        {state.items.length > 0 && (
          <div className="mt-6 space-y-2 animate-slide-up">
            <h2 className="text-sm font-semibold text-ink-light mb-3">
              Selected files ({state.items.length})
            </h2>
            {state.items.map(({ id, file, outcome }) => (
              <div
                key={id}
                className="
                  flex items-center justify-between gap-3
                  px-4 py-3 rounded-xl bg-cream border border-ink/6
                "
              >
                <div className="flex items-center gap-3 min-w-0">
                  <div className="w-8 h-8 rounded-lg bg-error-light text-error flex items-center justify-center shrink-0">
                    <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                      <polyline points="14 2 14 8 20 8" />
                    </svg>
                  </div>
                  <div className="min-w-0">
                    <p className="text-sm font-medium text-ink truncate">
                      {file.name}
                    </p>
                    <p className="text-xs text-ink-muted">
                      {formatBytes(file.size)} · {outcome.status}
                      {outcome.status === "failed" && outcome.signIn && <a className="underline" href="/launch/pdf-accessibility"> Sign in again</a>}
                      {(outcome.status === "failed" || outcome.status === "refused") && <span role="alert">: {outcome.error}</span>}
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
                  className="text-ink-muted hover:text-error transition-colors p-1"
                  aria-label={`Remove ${file.name}`}
                >
                  <XIcon size={14} />
                </button>
              </div>
            ))}

            {notice && (
              <p className={`mt-4 px-4 py-3 rounded-xl text-sm ${notice.level === "warning" ? "bg-warning-light text-ink border border-warning/40" : "text-ink-muted"}`}>
                {notice.level === "warning" && <strong>Check your budget. </strong>}
                {notice.text}
              </p>
            )}
            {emailOffered && (
              <div className="pt-3 flex items-start gap-3 px-4">
                <input
                  id="email-when-done"
                  type="checkbox"
                  checked={wantsEmail}
                  onChange={(event) => setWantsEmail(event.target.checked)}
                  disabled={busy}
                  aria-describedby="email-when-done-help"
                  className="mt-1 w-4 h-4 accent-accent"
                />
                <div>
                  <label htmlFor="email-when-done" className="text-sm font-semibold text-ink">
                    Email me when they're done
                  </label>
                  <p id="email-when-done-help" className="text-sm text-ink-muted">
                    You can close this page. We'll send one email for all of them to the address you use for CUNY AI Lab.
                  </p>
                </div>
              </div>
            )}

            {/* Upload button */}
            <div className="pt-4">
              <button
                type="button"
                onClick={handleUpload}
                // While uploading it stays focusable, so a failure leaves focus here to retry.
                aria-disabled={busy}
                disabled={!busy && retryableUploads(state).length === 0}
                className="
                  w-full py-3.5 rounded-xl
                  bg-accent text-white font-semibold text-sm
                  hover:bg-accent/90 active:bg-accent
                  shadow-sm hover:shadow-md
                  transition-all duration-200
                  disabled:opacity-50 disabled:cursor-not-allowed
                  aria-disabled:opacity-50 aria-disabled:cursor-not-allowed
                  flex items-center justify-center gap-2
                "
              >
                {busy ? (
                  <>
                    <svg aria-hidden="true" className="animate-spin w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M12 2a10 10 0 0 1 10 10" strokeLinecap="round" />
                    </svg>
                    {toSend > 1 ? `Uploading (${sent} of ${toSend} done)` : "Uploading…"}
                  </>
                ) : (
                  <>
                    Start Processing
                    <ArrowRightIcon size={14} />
                  </>
                )}
              </button>
            </div>


          </div>
        )}
      </div>

      {/* Pipeline overview — full width */}
      <div className="mt-16 mb-4">
        <div className="text-center mb-8">
          <h2 className="text-lg font-display text-ink mb-2">
            What to expect
          </h2>
          <p className="text-sm text-ink-muted leading-relaxed max-w-md mx-auto">
            {pipeline === "standard" && <>Each PDF typically takes 1&ndash;3 minutes once it starts. </>}You'll get an accessible
            PDF with proper structure tags, alt text for images, and a compliance report.
          </p>
        </div>

        {/* Horizontal pipeline as connected steps */}
        <div className="rounded-xl border border-ink/6 bg-cream p-5">
          <div className="flex flex-wrap justify-center gap-3">
            {PIPELINE_STEPS.map((step, i) => (
              <div
                key={step.label}
                className="rounded-lg bg-paper-warm/50 px-4 py-4 text-center flex flex-col items-center gap-2 animate-fade-in min-w-[7rem] flex-1 max-w-[10rem]"
                style={{ animationDelay: `${i * 60}ms` }}
              >
                <div className="w-9 h-9 rounded-xl bg-paper-warm text-ink-muted flex items-center justify-center">
                  <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
                    <path d={step.icon} />
                  </svg>
                </div>
                <div>
                  <p className="text-sm font-semibold text-ink leading-tight">{step.label}</p>
                  <p className="text-xs text-ink-muted mt-0.5">{step.desc}</p>
                </div>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
