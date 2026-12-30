import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { announce } from "../state/announcer";
import { editorTransition, type EditorState } from "../state/editor";
import { showToastGlobal } from "../hooks/useToast";
import { useMachine } from "../hooks/useMachine";
import { useUnsavedWork } from "../hooks/useUnsavedWork";
import { actionLeavesReview, reviewActionTransition, type ReviewAction, type ReviewOperation } from "../state/reviewAction";
import { downloadCapabilities, jobRevision, LOAD_FAILED, OUTCOME_TITLES, outputReady, projectJobView } from "../state/jobView";
import { Link, useNavigate, useParams } from "react-router-dom";
import { apiFetch, apiUrl } from "../api/client";
import {
  useEditAppliedChange,
  useJob,
  useReviewContext,
  useKeepAppliedChange,
  useMarkReviewTask,
  useReviseAppliedChange,
  useUndoAppliedChange,
} from "../api/jobs";
import AppliedChangeCard from "../components/AppliedChangeCard";
import DownloadButton from "../components/DownloadButton";
import FidelityIssueCard from "../components/FidelityIssueCard";
import { ChevronLeftIcon } from "../components/Icons";
import ReviewTaskCard from "../components/ReviewTaskCard";
import type { AppliedChange, ValidationViolation } from "../types";

const FIDELITY_TASK_TYPES = new Set([
  "content_fidelity",
  "reading_order",
  "table_semantics",
  "form_semantics",
  "font_text_fidelity",
]);

const CATEGORY_LABELS: Record<string, string> = {
  fonts: "Font issues",
  structure: "Document structure",
  metadata: "Document metadata",
  images: "Image accessibility",
  color: "Color contrast",
  language: "Language tagging",
  annotations: "Annotations",
};

const RECHECKING = "The app is checking the PDF again.";

function categoryLabel(category: string | undefined): string {
  return (category && CATEGORY_LABELS[category]) ?? "Accessibility issue";
}

/** Plain-language descriptions for common fix_hint patterns. */
function plainFixDescription(violation: ValidationViolation): string {
  if (violation.fix_hint) return violation.fix_hint;
  return violation.description;
}

function UnremediatedViolations({ violations }: { violations: ValidationViolation[] }) {
  if (violations.length === 0) return null;

  // Group by category for cleaner display
  const byCategory = new Map<string, ValidationViolation[]>();
  for (const v of violations) {
    const cat = v.category ?? "other";
    const group = byCategory.get(cat) ?? [];
    group.push(v);
    byCategory.set(cat, group);
  }

  const totalCount = violations.reduce((sum, v) => sum + v.count, 0);

  return (
    <div className="mt-4 space-y-3">
      <h3 className="text-sm font-semibold text-ink">
        {totalCount} remaining {totalCount === 1 ? "error" : "errors"} found by the validator
      </h3>
      {[...byCategory.entries()].map(([cat, items]) => (
        <div key={cat} className="rounded-lg border border-ink/8 bg-white/70 px-4 py-3">
          <h4 className="text-xs font-semibold uppercase tracking-wide text-ink-muted mb-1">
            {categoryLabel(cat)}
          </h4>
          <ul className="space-y-2">
            {items.map((v) => (
              <li key={v.rule_id} className="text-sm text-ink">
                <p>{plainFixDescription(v)}</p>
                <p className="text-xs text-ink-muted mt-0.5">
                  {v.count} {v.count === 1 ? "occurrence" : "occurrences"}
                  {v.location ? ` \u00b7 ${v.location}` : ""}
                </p>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

export default function ReviewPage() {
  const { id } = useParams<{ id: string }>();
  return <ReviewJob key={id} id={id!} />;
}

function ReviewJob({ id }: { id: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [batch, setBatch] = useState<{ updated: string; edits: Record<number, string> } | null>(null);
  const [tab, setTab] = useState<"pdf" | "html">("pdf");
  const batchFull = batch !== null && Object.keys(batch.edits).length >= 256;
  const [batchError, setBatchError] = useState("");
  const [applying, setApplying] = useState(false);
  const [repairFile, setRepairFile] = useState<File | null>(null);
  const [repairError, setRepairError] = useState("");
  const {
    data: job,
    isLoading: jobLoading,
    error: jobError,
  } = useJob(id!);
  const canInspectOutput = outputReady(job);
  const capabilities = downloadCapabilities(job);
  const view = projectJobView(job, jobLoading, jobError);
  const context = useReviewContext(job);
  // While a decision is being taken in, the page stays as it was, with whatever is typed on it.
  const shown = context.status === "ready" ? context.data : context.status === "loading" ? context.previous : undefined;
  const reviewTasks = shown?.tasks;
  const appliedChanges = shown?.changes;
  const figureChanges = shown?.figures;
  const validationReport = shown?.validation;
  const keepAppliedChange = useKeepAppliedChange(id!);
  const undoAppliedChange = useUndoAppliedChange(id!);
  const reviseAppliedChange = useReviseAppliedChange(id!);
  const editAppliedChange = useEditAppliedChange(id!);
  const markReviewTask = useMarkReviewTask(id!);

  const actions = useMachine<ReviewAction, Parameters<typeof reviewActionTransition>[1]>({ status: "idle" }, reviewActionTransition);
  const editor = useMachine<EditorState, Parameters<typeof editorTransition>[1]>({ status: "viewing" }, editorTransition);
  const draftOwner = editor.state.status === "viewing" ? null : editor.state.target;
  useUnsavedWork(draftOwner !== null || repairFile !== null || (batch !== null && Object.keys(batch.edits).length > 0));
  const busy = applying || actions.state.status === "pending" || context.status === "loading";
  const isLoading = view.status === "loading" || (context.status === "loading" && shown === undefined);
  const isManualRemediation = job?.status === "manual_remediation";
  const reviewContextError = context.status === "unavailable" ? context.error : null;
  const busyId = (operation: ReviewOperation) => actions.state.status === "pending" && actions.state.operation === operation ? actions.state.target : null;
  const keepingChangeId = busyId("keep");
  const undoingChangeId = busyId("undo");
  const revisingChangeId = busyId("revise");
  const editingChangeId = busyId("edit");
  const marking = (taskId: number) => (["resolve", "reopen"] as const).find((verb) => busyId(verb) === taskId);
  const markError = actions.state.status === "failed" && (actions.state.operation === "resolve" || actions.state.operation === "reopen") ? actions.state.error : null;
  const changeActionErrorId = actions.state.status === "failed" && markError === null ? actions.state.target : null;
  const changeActionError = actions.state.status === "failed" ? actions.state.error : null;
  const pendingAppliedChanges = appliedChanges?.filter((change) => change.review_status === "pending_review") ?? [];
  const pendingIds = new Set(pendingAppliedChanges.map((c) => c.id));
  const keptFigureChanges = figureChanges?.filter((c) => !pendingIds.has(c.id) && c.review_status === "kept") ?? [];
  const hasFigureCards = pendingAppliedChanges.some((c) => c.change_type === "figure_semantics") || keptFigureChanges.length > 0;
  const allOpenTasks = reviewTasks?.filter((task) => task.status === "pending_review") ?? [];
  const resolvedTasks = reviewTasks?.filter((task) => task.status === "resolved") ?? [];
  // Whatever holds the output is an issue to settle here, a figure's included.
  const blockingTasks = allOpenTasks.filter((task) => task.blocking);
  const everyIssueResolved = blockingTasks.length === 0 && resolvedTasks.some((task) => task.blocking);
  const nonBlockingFidelityTasks = allOpenTasks.filter(
    (task) => !task.blocking && FIDELITY_TASK_TYPES.has(task.task_type),
  );
  const optionalReviewTasks = allOpenTasks
    .filter((task) => !task.blocking && !FIDELITY_TASK_TYPES.has(task.task_type))
    .filter((task) => !(task.task_type === "alt_text" && hasFigureCards));
  const additionalCheckTasks = [...nonBlockingFidelityTasks, ...optionalReviewTasks];
  const unremediatedViolations = validationReport?.violations?.filter(
    (v) => v.remediation_status === "needs_remediation" && v.severity === "error",
  ) ?? [];
  const hasReviewItems = pendingAppliedChanges.length > 0 || allOpenTasks.length > 0 || unremediatedViolations.length > 0;

  // An action disables or removes the button that started it. Once the page
  // settles, focus goes to the first of these that is still on it.
  const focusNext = useRef<(string | Element | null)[] | null>(null);
  useEffect(() => {
    if (focusNext.current === null || busy || isLoading) return;
    const choices = [...focusNext.current, "review-title", "main-content"];
    focusNext.current = null;
    if (document.activeElement !== document.body) return;
    for (const choice of choices) {
      const element = typeof choice === "string" ? document.getElementById(choice) : choice;
      if (!(element instanceof HTMLElement) || !element.isConnected) continue;
      element.focus();
      if (document.activeElement === element) return;
    }
  });
  /** The items after this one, then the items before it, nearest first. */
  const neighbors = (ids: string[], id: string) => {
    const index = ids.indexOf(id);
    return [...ids.slice(index + 1), ...ids.slice(0, Math.max(index, 0)).reverse()];
  };

  const runAction = async (
    operation: ReviewOperation, target: number, permitted: boolean,
    request: () => Promise<{ job_status: string }>,
    done: { message: string; next?: string[] },
  ) => {
    const requestId = crypto.randomUUID();
    const control = document.activeElement;
    const draft = editor.read();
    const owner = draft.status === "viewing" ? null : draft.target;
    try {
      actions.send({ type: "start", requestId, operation, target, revision: job ? jobRevision(job) : "", permitted: permitted && context.status === "ready" && (owner === null || (operation === "edit" && owner === target)) });
    } catch (error) {
      if (operation === "edit") throw error;
      showToastGlobal(error instanceof Error ? error.message : "Review action unavailable");
      return;
    }
    let result: { job_status: string };
    try {
      result = await request();
    } catch (error) {
      focusNext.current = [control];
      actions.send({ type: "failed", requestId, error: error instanceof Error ? error : new Error("Review action failed") });
      if (operation === "edit") throw error;
      return;
    }
    focusNext.current = done.next ?? [];
    announce(done.message);
    const completed = actions.send({ type: "done", requestId });
    if (completed.status === "done" && completed.requestId === requestId && actionLeavesReview(result.job_status)) navigate(`/jobs/${id}`);
  };
  const handleKeepAppliedChange = (change: AppliedChange) => runAction("keep", change.id, change.reviewable, () => keepAppliedChange.mutateAsync({ changeId: change.id }), {
    message: `Kept: ${change.title}.`,
    next: neighbors(pendingAppliedChanges.map((item) => `change-${item.id}`), `change-${change.id}`),
  });
  const handleUndoAppliedChange = (change: AppliedChange) => runAction("undo", change.id, change.reviewable, () => undoAppliedChange.mutateAsync({ changeId: change.id }), { message: `Undone: ${change.title}. ${RECHECKING}` });
  const handleReviseAppliedChange = (change: AppliedChange, feedback?: string) => runAction("revise", change.id, change.reviewable, () => reviseAppliedChange.mutateAsync({ changeId: change.id, feedback }), { message: `Writing a new description: ${change.title}. ${RECHECKING}` });
  const handleEditAppliedChange = (change: AppliedChange, text: string) => {
    if (batch) {
      setBatch({ ...batch, edits: { ...batch.edits, [change.id]: text } });
      announce(`Draft saved: ${change.title}.`);
      return;
    }
    const permitted = change.reviewable || (change.change_type === "figure_semantics" && change.review_status === "kept");
    return runAction("edit", change.id, permitted, () => editAppliedChange.mutateAsync({ changeId: change.id, text }), { message: `Description saved: ${change.title}. ${RECHECKING}` });
  };
  const taskTitle = (taskId: number) => reviewTasks?.find((task) => task.id === taskId)?.title ?? "issue";
  const handleResolveTask = (taskId: number) => runAction("resolve", taskId, canInspectOutput, () => markReviewTask.mutateAsync({ taskId, verb: "resolve" }), {
    message: `Marked as resolved: ${taskTitle(taskId)}. You can reopen it below.`,
    next: neighbors([...blockingTasks, ...nonBlockingFidelityTasks].map((task) => `task-${task.id}`), `task-${taskId}`),
  });
  const handleReopenTask = (taskId: number) => runAction("reopen", taskId, canInspectOutput, () => markReviewTask.mutateAsync({ taskId, verb: "reopen" }), {
    message: `Reopened: ${taskTitle(taskId)}.`,
    next: [`task-${taskId}`],
  });

  if (isLoading) {
    return (
      <div className="max-w-3xl mx-auto animate-pulse-soft">
        <h1 className="sr-only">Loading review</h1>
        <div className="h-6 bg-paper-warm rounded w-48 mb-8" />
        <div className="space-y-4">
          {[1, 2].map((i) => (
            <div key={i} className="h-48 bg-paper-warm rounded-xl" />
          ))}
        </div>
      </div>
    );
  }

  if (view.status === "unavailable" || !job) {
    return (
      <div className="text-center py-20">
        <h1 className="text-xl font-display text-ink mb-2">Review unavailable</h1>
        <p className="text-sm text-ink-muted mb-6">
          {view.status === "unavailable" && view.reason === "request" ? LOAD_FAILED : "This job may have expired, been deleted, or never existed."}
        </p>
        <Link
          to="/dashboard"
          className="text-sm text-accent font-medium no-underline hover:underline"
        >
          &larr; Back to dashboard
        </Link>
      </div>
    );
  }

  if (!canInspectOutput) {
    return (
      <div className="text-center py-20">
        <h1 className="text-xl font-display text-ink mb-2">Review not ready</h1>
        <p className="text-sm text-ink-muted mb-6">
          Review is available once processing completes.
        </p>
        <Link
          to={`/jobs/${id}`}
          className="text-sm text-accent font-medium no-underline hover:underline"
        >
          &larr; Back to job
        </Link>
      </div>
    );
  }

  return (
    <div className="max-w-3xl mx-auto animate-fade-in pb-12">
      <Link
        to={`/jobs/${id}`}
        className="inline-flex items-center gap-1.5 text-sm text-ink-muted hover:text-ink transition-colors no-underline mb-6"
      >
        <ChevronLeftIcon size={14} />
        Back to job
      </Link>

      <div className="flex items-end justify-between mb-8">
        <div>
          <h1 id="review-title" tabIndex={-1} className="text-2xl md:text-3xl text-ink tracking-tight mb-1">
            Review
          </h1>
          <p className="text-sm text-ink-muted wrap-anywhere">
            {job?.original_filename}
          </p>
        </div>
      </div>

      {capabilities.html && <div role="tablist" aria-label="Document review" className="flex gap-4 mb-4">
        {(["pdf", "html"] as const).map(view => (
          <button type="button" key={view} id={`tab-${view}`} role="tab" aria-controls={`panel-${view}`}
            aria-selected={tab === view} tabIndex={tab === view ? 0 : -1}
            className="px-2 py-2 text-accent aria-selected:border-b-2 aria-selected:font-semibold"
            onClick={() => setTab(view)}
            onKeyDown={event => {
              if (!["Home", "End", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
              event.preventDefault();
              const next = event.key === "Home" ? "pdf" : event.key === "End" || view === "pdf" ? "html" : "pdf";
              setTab(next);
              document.getElementById(`tab-${next}`)?.focus();
            }}>
            {view === "pdf" ? "PDF review" : "Screen-reader preview"}
          </button>
        ))}
      </div>}
      {capabilities.html && <div role="tabpanel" id="panel-html" aria-labelledby="tab-html" hidden={tab !== "html"}>
        {tab === "html" && <iframe title="Accessible document HTML" sandbox="" src={apiUrl(`/jobs/${id}/preview/document.html`)} className="w-full h-96 border" />}
      </div>}
      <div role={capabilities.html ? "tabpanel" : undefined} id="panel-pdf"
        aria-labelledby={capabilities.html ? "tab-pdf" : undefined} hidden={capabilities.html && tab !== "pdf"}>
      {isManualRemediation && job.has_review_state !== false && <section className="mb-6 rounded-xl border border-ink/10 p-5">
        <h2 className="text-lg">Check an externally repaired PDF</h2>
        <p className="mb-3 text-sm">Run veraPDF on your edited file and keep its result alongside the original output.</p>
        <label className="block" htmlFor="repair-file">Repaired PDF</label>
        <input type="file" id="repair-file" className="max-w-full" accept=".pdf,application/pdf" disabled={busy}
          onChange={event => setRepairFile(event.target.files?.[0] ?? null)} />
        <button type="button" className="mt-2 block text-accent underline" disabled={!repairFile || busy || batch !== null || draftOwner !== null}
          onClick={async () => {
            if (!repairFile) return;
            const control = document.activeElement;
            setApplying(true);
            setRepairError("");
            try {
              await apiFetch(`/jobs/${id}/check-repair?filename=${encodeURIComponent(repairFile.name)}&updated_at=${encodeURIComponent(job.updated_at)}`, {
                method: "POST", body: repairFile,
                headers: { "Content-Type": "application/pdf" },
              });
              await queryClient.invalidateQueries({ queryKey: ["jobs"] });
              navigate(`/jobs/${id}`);
            } catch (error) {
              focusNext.current = [control];
              setRepairError(error instanceof Error ? error.message : "Repair check failed");
              // It may have been refused because the output changed, which this page then has to show.
              void queryClient.invalidateQueries({ queryKey: ["jobs"] });
            }
            finally { setApplying(false); }
          }}>Check repaired PDF</button>
        {repairError && <p role="alert">{repairError}</p>}
      </section>}
      {job.has_repair_check && context.status === "ready" && context.data.repair && <section className="mb-6">
        <h2 className="text-lg">External repair result</h2>
        <p>{context.data.repair.compliant ? "Passed PDF/UA validation" : "Needs fixes"} · {context.data.repair.page_count} pages</p>
        <a className="mr-4 text-accent underline" href={apiUrl(`/jobs/${id}/download/repair.pdf`)}>Download checked PDF</a>
        <a className="text-accent underline" href={apiUrl(`/jobs/${id}/download/repair-check.json`)}>Download veraPDF findings</a>
      </section>}

      {hasFigureCards && job.has_review_state !== false && <section className="mb-6">
        {batch === null ? <button type="button" id="batch-start" className="underline" disabled={busy || draftOwner !== null} onClick={() => { focusNext.current = ["batch-drafts"]; setBatchError(""); setBatch({ updated: job.updated_at, edits: {} }); }}>Edit multiple figure descriptions</button> : <>
          <p role="status" id="batch-drafts" tabIndex={-1}>{Object.keys(batch.edits).length} draft descriptions. Apply them together to run validation once.</p>
          {batchFull && <p role="status">This batch has reached 256 descriptions. Apply it before editing more figures.</p>}
          <ul>{Object.entries(batch.edits).map(([key, value]) => <li key={key}>{figureChanges?.find(change => change.id === Number(key))?.title}: {value}</li>)}</ul>
          <button type="button" className="underline mr-4" disabled={applying || !Object.keys(batch.edits).length || editor.state.status !== "viewing" || job.updated_at !== batch.updated} onClick={async () => {
            const control = document.activeElement;
            setApplying(true);
            try {
              await apiFetch(`/jobs/${id}/figure-edits`, { method: "POST", body: JSON.stringify({ type: "batch_edit", updated_at: batch.updated,
                edits: Object.entries(batch.edits).map(([key, text]) => ({ change_id: Number(key), text })) }) });
              setBatch(null);
              focusNext.current = ["batch-start"];
              announce(`Descriptions saved. ${RECHECKING}`);
              await queryClient.invalidateQueries({ queryKey: ["jobs"] });
            } catch (error) {
              focusNext.current = [control];
              setBatchError(error instanceof Error ? error.message : "Could not apply edits");
              void queryClient.invalidateQueries({ queryKey: ["jobs"] });
            }
            finally { setApplying(false); }
          }}>Apply all descriptions</button>
          <button type="button" disabled={applying || draftOwner !== null} onClick={() => { focusNext.current = ["batch-start"]; setBatch(null); setBatchError(""); }}>Cancel batch</button>
          {job.updated_at !== batch.updated && <p role="alert">The output changed. Copy your drafts before starting a new batch.</p>}
          {batchError && <p role="alert">{batchError}</p>}
        </>}
      </section>}
      {editor.state.status !== "viewing" && <div className="mb-4 rounded-lg border border-ink/10 p-3 text-sm">
        A description draft is open. Finish or cancel it before another review action.
        <button type="button" className="ml-3 text-accent" disabled={editor.state.status === "saving"} onClick={() => editor.send({ type: "cancel" })}>Cancel draft</button>
      </div>}
      {markError && <p role="alert" className="mb-4 text-error">{markError.message}</p>}
      {reviewContextError && (
        <div className="mb-8 rounded-xl border border-warning/30 bg-warning-light/20 p-5">
          <p className="text-sm text-ink-muted">
            Could not load review details. Download links still reflect the current output.
          </p>
        </div>
      )}

      {blockingTasks.length > 0 && (
        <section className="space-y-4 mb-8">
          <div className="rounded-xl border border-error/20 bg-error-light/10 p-6">
            <h2 className="text-lg text-ink mb-1">
              Issues to review
            </h2>
            <p className="text-sm text-ink-muted">
              {blockingTasks.length === 1
                ? "1 issue needs your attention."
                : `${blockingTasks.length} issues need your attention.`}
              {" "}Review each one below and either resolve it or fix it in an external tool like Adobe Acrobat Pro.
            </p>
            <div className="mt-4 flex flex-wrap items-center gap-4">
              <a
                href={apiUrl(`/jobs/${id}/download`)}
                download={job ? `accessible_${job.original_filename}` : undefined}
                className="inline-flex items-center gap-2 rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white no-underline hover:bg-accent-deep"
              >
                Download Accessible PDF
              </a>
              {capabilities.html && <DownloadButton jobId={job.id} filename={job.original_filename} type="html" />}
              <a
                href={apiUrl(`/jobs/${id}/download/report.html`)}
                download={job ? `report_${job.original_filename.replace(/\.pdf$/i, "")}.html` : undefined}
                className="text-sm text-accent font-medium no-underline hover:underline"
              >
                Download report
              </a>
            </div>
            <UnremediatedViolations violations={unremediatedViolations} />
          </div>
          {blockingTasks.map((task) => (
            <FidelityIssueCard
              key={task.id}
              jobId={id!}
              task={task}
              onResolve={handleResolveTask}
              marking={marking(task.id)}
              disabled={busy || draftOwner !== null || batch !== null}
            />
          ))}
        </section>
      )}

      {isManualRemediation && blockingTasks.length === 0 && (
        <div className={`mb-8 rounded-xl border p-6 ${everyIssueResolved ? "border-ink/10 bg-cream" : "border-warning/30 bg-warning-light/30"}`}>
          <h2 className="text-lg text-ink mb-1">
            {OUTCOME_TITLES[everyIssueResolved ? "resolved" : "needs_fixes"]}
          </h2>
          <p className="text-sm text-ink-muted">
            {everyIssueResolved
              ? "Marking an issue doesn't change the PDF. Make any fixes you planned in an external tool like Adobe Acrobat Pro."
              : unremediatedViolations.length > 0
              ? "The validator found issues that could not be fixed automatically. Download the PDF and fix them in an external tool like Adobe Acrobat Pro."
              : "Some issues could not be fixed automatically. Download the report and current PDF to continue in an external tool."}
          </p>
          <div className="mt-4 flex flex-wrap items-center gap-4">
            <a
              href={apiUrl(`/jobs/${id}/download`)}
              download={job ? `accessible_${job.original_filename}` : undefined}
              className="inline-flex items-center gap-2 rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white no-underline hover:bg-accent-deep"
            >
              Download Accessible PDF
            </a>
            {capabilities.html && <DownloadButton jobId={job.id} filename={job.original_filename} type="html" />}
            <a
              href={apiUrl(`/jobs/${id}/download/report.html`)}
              download={job ? `report_${job.original_filename.replace(/\.pdf$/i, "")}.html` : undefined}
              className="text-sm text-accent font-medium no-underline hover:underline"
            >
              Download report
            </a>
          </div>
          <UnremediatedViolations violations={unremediatedViolations} />
        </div>
      )}

      {pendingAppliedChanges.length > 0 && (
        <section className="space-y-4 mb-8">
          <div className="rounded-xl border border-accent/20 bg-accent-glow/20 p-5">
            <h2 className="text-lg text-ink mb-1">
              Image descriptions
            </h2>
            <p className="text-sm text-ink-muted">
              Review image descriptions the app generated. Keep, undo, or revise each one.
            </p>
          </div>
          {pendingAppliedChanges.map((change) => (
            <AppliedChangeCard
              key={change.id}
              jobId={id!}
              change={change}
              revision={jobRevision(job)}
              disabled={job.has_review_state === false || busy || (draftOwner !== null && draftOwner !== change.id) || (batchFull && batch?.edits[change.id] === undefined)}
              batchMode={batch !== null}
              draftText={batch?.edits[change.id]}
              editor={editor}
              onKeep={handleKeepAppliedChange}
              onUndo={handleUndoAppliedChange}
              onRevise={handleReviseAppliedChange}
              onEdit={handleEditAppliedChange}
              keeping={keepingChangeId === change.id}
              undoing={undoingChangeId === change.id}
              revising={revisingChangeId === change.id}
              editing={editingChangeId === change.id}
              actionError={changeActionErrorId === change.id ? changeActionError : null}
            />
          ))}
        </section>
      )}

      {keptFigureChanges.length > 0 && (
        <section className="space-y-4 mb-8">
          <div className="rounded-xl border border-ink/6 bg-cream p-5">
            <h2 className="text-lg text-ink mb-1">
              Image descriptions
            </h2>
            <p className="text-sm text-ink-muted">
              Review and edit the alt text applied to each figure.
            </p>
          </div>
          {keptFigureChanges.map((change) => (
            <AppliedChangeCard
              key={change.id}
              jobId={id!}
              change={change}
              revision={jobRevision(job)}
              disabled={job.has_review_state === false || busy || (draftOwner !== null && draftOwner !== change.id) || (batchFull && batch?.edits[change.id] === undefined)}
              batchMode={batch !== null}
              draftText={batch?.edits[change.id]}
              editor={editor}
              onKeep={handleKeepAppliedChange}
              onUndo={handleUndoAppliedChange}
              onRevise={handleReviseAppliedChange}
              onEdit={handleEditAppliedChange}
              keeping={keepingChangeId === change.id}
              undoing={undoingChangeId === change.id}
              revising={revisingChangeId === change.id}
              editing={editingChangeId === change.id}
              actionError={changeActionErrorId === change.id ? changeActionError : null}
            />
          ))}
        </section>
      )}

      {additionalCheckTasks.length > 0 && (
        <section className="space-y-4 mb-8">
          <div className="rounded-xl border border-ink/6 bg-cream p-5">
            <h2 className="text-lg text-ink mb-1">Additional checks</h2>
            <p className="text-sm text-ink-muted">
              Optional checks for extra confidence in the output.
            </p>
          </div>
          <div className="space-y-4">
            {additionalCheckTasks.map((task) =>
              FIDELITY_TASK_TYPES.has(task.task_type) ? (
                <FidelityIssueCard
                  key={task.id}
                  jobId={id!}
                  task={task}
                  onResolve={handleResolveTask}
                  marking={marking(task.id)}
                  disabled={busy || draftOwner !== null || batch !== null}
                />
              ) : (
                <ReviewTaskCard key={task.id} jobId={id!} task={task} />
              ),
            )}
          </div>
        </section>
      )}

      {resolvedTasks.length > 0 && (
        <section className="space-y-4 mb-8">
          <div className="rounded-xl border border-ink/6 bg-cream p-5">
            <h2 className="text-lg text-ink mb-1">Resolved</h2>
            <p className="text-sm text-ink-muted">Issues you marked as resolved. Reopen one to put it back on your list.</p>
          </div>
          {resolvedTasks.map((task) => (
            <FidelityIssueCard
              key={task.id}
              jobId={id!}
              task={task}
              onReopen={handleReopenTask}
              marking={marking(task.id)}
              disabled={busy || draftOwner !== null || batch !== null}
            />
          ))}
        </section>
      )}

      {!hasReviewItems && !isManualRemediation && context.status === "ready" && validationReport?.compliant === true && job.validation_compliant === true && (
        <div className="rounded-xl border border-success/25 bg-success-light/20 p-6">
          <h2 className="text-2xl text-ink tracking-tight mb-2">
            Nothing to review
          </h2>
          <p className="text-sm text-ink-muted">
            This PDF passed all checks. For extra assurance, test with a screen reader or PAC.
          </p>
          <a
            href={apiUrl(`/jobs/${id}/download/report.html`)}
            download={job ? `report_${job.original_filename.replace(/\.pdf$/i, "")}.html` : undefined}
            className="inline-flex mt-4 text-sm text-accent font-medium no-underline hover:underline"
          >
            Download report
          </a>
        </div>
      )}
      </div>
    </div>
  );
}
