import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { apiUrl } from "../api/client";
import { useCheckRepair, useDecide, useDescribeSeveral, useJob, useMarkReviewTask, useReviewContext } from "../api/jobs";
import AppliedChangeCard from "../components/AppliedChangeCard";
import ConfirmDialog from "../components/ConfirmDialog";
import FidelityIssueCard from "../components/FidelityIssueCard";
import { ChevronLeftIcon } from "../components/Icons";
import JobDownload from "../components/JobDownload";
import RepairResult from "../components/RepairResult";
import ReviewTaskCard from "../components/ReviewTaskCard";
import { useMachine } from "../hooks/useMachine";
import { useUnsavedWork } from "../hooks/useUnsavedWork";
import { announce } from "../state/announcer";
import { editorTransition, type EditorState } from "../state/editor";
import { jobRevision, LOAD_FAILED, OUTCOME_TITLES, outputReady, projectJobView } from "../state/jobView";
import { actionLeavesReview, reviewActionTransition, type ReviewAction, type ReviewOperation } from "../state/reviewAction";
import type { AppliedChange, ReviewTask, ValidationViolation } from "../types";
import { changeTitle } from "../utils/figures";
import { countOf } from "../utils/format";

const FIDELITY_TASK_TYPES = new Set([
  "content_fidelity",
  "reading_order",
  "table_semantics",
  "form_semantics",
  "font_text_fidelity",
]);

const CATEGORY_LABELS: Record<string, string> = {
  fonts: "Fonts",
  structure: "Structure",
  metadata: "Title and other details",
  images: "Images",
  color: "Color contrast",
  language: "Language",
  annotations: "Links and notes",
};

/** The Worker takes this many descriptions at once. */
const MAX_BATCH = 256;
const REMAKING = "The app is making the PDF again.";

type Question = { title: string; message: string; yes: string; no: string };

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
      <h3 className="text-sm font-semibold">
        The accessibility check still finds {countOf(totalCount, "problem")}
      </h3>
      {[...byCategory.entries()].map(([cat, items]) => (
        <div key={cat} className="rounded-lg border border-line bg-page px-4 py-3">
          <h4 className="text-xs font-semibold text-ink-muted mb-1">
            {CATEGORY_LABELS[cat] ?? "Something else"}
          </h4>
          <ul className="space-y-2">
            {items.map((v) => (
              <li key={v.rule_id} className="text-sm text-ink">
                <p>{v.fix_hint || v.description}</p>
                <p className="text-xs text-ink-muted mt-0.5">
                  {countOf(v.count, "place")}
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
  const { data: job, isLoading: jobLoading, error: jobError } = useJob(id);
  const context = useReviewContext(job);
  const decide = useDecide(id);
  const describeSeveral = useDescribeSeveral(id);
  const markReviewTask = useMarkReviewTask(id);
  const checkRepair = useCheckRepair(id);
  const [tab, setTab] = useState<"pdf" | "html">("pdf");

  // Everything a person has typed or chosen here and not sent yet.
  const editor = useMachine<EditorState, Parameters<typeof editorTransition>[1]>({ status: "viewing" }, editorTransition);
  const [batch, setBatch] = useState<{ updated: string; edits: Record<number, string> } | null>(null);
  const [feedback, setFeedback] = useState<Record<number, string>>({});
  const [repairFile, setRepairFile] = useState<File | null>(null);
  const draftOwner = editor.state.status === "viewing" ? null : editor.state.target;
  const draftCount = batch === null ? 0 : Object.keys(batch.edits).length;
  const unsaved = draftOwner !== null || draftCount > 0 || repairFile !== null || Object.values(feedback).some((text) => text.trim() !== "");
  useUnsavedWork(unsaved);

  // Once an action sends the PDF back for processing there is nothing to review.
  // The move waits until the page holds nothing, or it would be asked about.
  const [leaving, setLeaving] = useState(false);
  useEffect(() => { if (leaving && !unsaved) navigate(`/jobs/${id}`); }, [leaving, unsaved, navigate, id]);

  const [question, setQuestion] = useState<Question & { answer: (yes: boolean) => void } | null>(null);
  const ask = (asked: Question) => new Promise<boolean>((answer) => setQuestion({ ...asked, answer }));
  const reply = (yes: boolean) => {
    question?.answer(yes);
    setQuestion(null);
  };

  const canInspectOutput = outputReady(job);
  const view = projectJobView(job, jobLoading, jobError);
  // While a decision is being taken in, the page stays as it was, with whatever is typed on it.
  const shown = context.status === "ready" ? context.data : context.status === "loading" ? context.previous : undefined;
  const actions = useMachine<ReviewAction, Parameters<typeof reviewActionTransition>[1]>({ status: "idle" }, reviewActionTransition);
  const action = actions.state;
  const busy = action.status === "pending" || context.status === "loading";
  const isLoading = view.status === "loading" || (context.status === "loading" && shown === undefined);
  const isHeld = job?.status === "manual_remediation";
  const canChange = job?.has_review_state !== false;
  const pendingOn = (target: number, operations: ReviewOperation[]) => action.status === "pending" && action.target === target && operations.includes(action.operation) ? action.operation : null;
  const errorOf = (...operations: ReviewOperation[]) => action.status === "failed" && operations.includes(action.operation) ? action.error : null;
  const markError = errorOf("resolve", "reopen");
  const batchError = errorOf("describe-several");
  const repairError = errorOf("check-repair");

  const pendingChanges = shown?.changes.filter((change) => change.review_status === "pending_review") ?? [];
  const pendingIds = new Set(pendingChanges.map((change) => change.id));
  const keptChanges = shown?.figures.filter((change) => change.review_status === "kept" && !pendingIds.has(change.id)) ?? [];
  const hasImages = pendingChanges.length > 0 || keptChanges.length > 0;
  const openTasks = shown?.tasks.filter((task) => task.status === "pending_review") ?? [];
  const resolvedTasks = shown?.tasks.filter((task) => task.status === "resolved") ?? [];
  // Whatever holds the output is an issue to settle here, a figure's included.
  const blockingTasks = openTasks.filter((task) => task.blocking);
  const everyIssueResolved = blockingTasks.length === 0 && resolvedTasks.some((task) => task.blocking);
  const isFidelity = (task: ReviewTask) => FIDELITY_TASK_TYPES.has(task.task_type);
  const optionalTasks = openTasks.filter((task) => !task.blocking && !(task.task_type === "alt_text" && hasImages));
  const additionalTasks = [...optionalTasks.filter(isFidelity), ...optionalTasks.filter((task) => !isFidelity(task))];
  const violations = shown?.validation.violations.filter((v) => v.remediation_status === "needs_remediation" && v.severity === "error") ?? [];
  const hasReviewItems = pendingChanges.length > 0 || openTasks.length > 0 || violations.length > 0;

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

  /** Runs one action at a time. True once it is done; a failure is shown where the action was started. */
  const run = async (
    operation: ReviewOperation, target: number,
    { permitted, request, message, next = [] }: { permitted: boolean; request: () => Promise<{ job_status: string }>; message: string; next?: string[] },
  ): Promise<boolean> => {
    const requestId = crypto.randomUUID();
    const control = document.activeElement;
    const draft = editor.read();
    const free = draft.status === "viewing" || (operation === "edit" && draft.target === target);
    try {
      actions.send({ type: "start", requestId, operation, target, revision: job ? jobRevision(job) : "", permitted: permitted && free && context.status === "ready" });
    } catch {
      // A second press before the button was disabled.
      return false;
    }
    let result: { job_status: string };
    try {
      result = await request();
    } catch (error) {
      focusNext.current = [control];
      actions.send({ type: "failed", requestId, error: error instanceof Error ? error : new Error("That didn't work. Try again.") });
      return false;
    }
    focusNext.current = next;
    announce(message);
    actions.send({ type: "done", requestId });
    if (actionLeavesReview(result.job_status)) {
      setBatch(null);
      setFeedback({});
      setRepairFile(null);
      setLeaving(true);
    }
    return true;
  };
  /** The same, for an action that has the PDF processed again and so ends the review. It asks first if something else typed here would be lost. */
  const runAndLeave = async (...[operation, target, action]: Parameters<typeof run>): Promise<boolean> => {
    const wouldLose = (repairFile !== null && operation !== "check-repair")
      || Object.entries(feedback).some(([key, text]) => Number(key) !== target && text.trim() !== "");
    if (wouldLose && !await ask({
      title: "Lose what you typed?",
      message: "The PDF will be made again, which takes you off this page. Other things you typed or chose here, and haven't sent, will be lost.",
      yes: "Go on", no: "Stay",
    })) return false;
    return run(operation, target, action);
  };

  const handleDecide = async (change: AppliedChange, decision: "keep" | "undo" | "revise" | "mark-decorative") => {
    const title = changeTitle(change);
    const request = () => decide.mutateAsync({ changeId: change.id, decision, ...(decision === "revise" && { body: { feedback: feedback[change.id] } }) });
    if (decision === "keep") {
      const kept = await run("keep", change.id, {
        permitted: change.reviewable, request, message: `Kept: ${title}.`,
        next: neighbors(pendingChanges.map((item) => `change-${item.id}`), `change-${change.id}`),
      });
      if (kept) setFeedback((typed) => ({ ...typed, [change.id]: "" }));
      return;
    }
    const message = { undo: "Undone", revise: "Asked the AI again", "mark-decorative": "Marked as decorative" }[decision];
    await runAndLeave(decision, change.id, {
      permitted: change.reviewable || (decision === "mark-decorative" && change.review_status === "kept"),
      request, message: `${message}: ${title}. ${REMAKING}`,
    });
  };
  const handleEdit = async (change: AppliedChange, text: string) => {
    if (batch) {
      const edits = { ...batch.edits, [change.id]: text };
      setBatch({ ...batch, edits });
      announce(`Draft saved: ${changeTitle(change)}. ${countOf(Object.keys(edits).length, "draft")}.`);
      return;
    }
    const saved = await runAndLeave("edit", change.id, {
      permitted: change.reviewable || change.review_status === "kept",
      request: () => decide.mutateAsync({ changeId: change.id, decision: "edit", body: { text } }),
      message: `Description saved: ${changeTitle(change)}. ${REMAKING}`,
    });
    if (!saved) throw new Error("Not saved");
  };
  const handleApplyBatch = async () => {
    if (batch === null) return;
    await runAndLeave("describe-several", 0, {
      permitted: true, request: () => describeSeveral.mutateAsync(batch),
      message: `Descriptions saved. ${REMAKING}`,
    });
  };
  const handleCancelBatch = async () => {
    if (draftCount > 0 && !await ask({ title: "Cancel these drafts?", message: `You will lose ${countOf(draftCount, "draft")}.`, yes: "Cancel drafts", no: "Keep them" })) return;
    focusNext.current = ["batch-start"];
    setBatch(null);
  };
  const handleCheckRepair = async () => {
    if (repairFile === null || !job) return;
    await runAndLeave("check-repair", 0, {
      permitted: true, request: () => checkRepair.mutateAsync({ file: repairFile, updated: job.updated_at }),
      message: "Sent. The app is checking your copy.",
    });
  };
  const handleMark = (task: ReviewTask, verb: "resolve" | "reopen") => run(verb, task.id, {
    permitted: canInspectOutput,
    request: () => markReviewTask.mutateAsync({ taskId: task.id, verb }),
    message: verb === "resolve" ? `Marked as resolved: ${task.title}. You can reopen it below.` : `Reopened: ${task.title}.`,
    next: verb === "resolve"
      ? neighbors([...blockingTasks, ...additionalTasks.filter(isFidelity)].map((item) => `task-${item.id}`), `task-${task.id}`)
      : [`task-${task.id}`],
  });

  if (isLoading) {
    return (
      <div className="max-w-3xl mx-auto animate-pulse">
        <h1 className="sr-only">Loading review</h1>
        <div className="h-6 bg-tint rounded w-48 mb-8" />
        <div className="space-y-4">
          {[1, 2].map((i) => (
            <div key={i} className="h-48 bg-tint rounded-2xl" />
          ))}
        </div>
      </div>
    );
  }

  if (view.status === "unavailable" || !job) {
    return (
      <div className="text-center py-20">
        <h1 className="mb-2">Review unavailable</h1>
        <p className="text-sm text-ink-muted mb-6">
          {view.status === "unavailable" && view.reason === "request" ? LOAD_FAILED : "This PDF may have been deleted. Files are deleted 48 hours after they finish."}
        </p>
        <Link
          to="/dashboard"
          className="link"
        >
          &larr; Back to dashboard
        </Link>
      </div>
    );
  }

  if (!canInspectOutput) {
    return (
      <div className="text-center py-20">
        <h1 className="mb-2">Review not ready</h1>
        <p className="text-sm text-ink-muted mb-6">
          You can review this PDF once it has been processed.
        </p>
        <Link
          to={`/jobs/${id}`}
          className="link"
        >
          &larr; Back to the PDF
        </Link>
      </div>
    );
  }

  const locked = busy || draftOwner !== null || batch !== null;
  const downloads = (
    <div className="mt-4 flex flex-wrap items-center gap-4">
      <JobDownload job={job} file="pdf" />
      {job.has_html && <JobDownload job={job} file="html" />}
      <JobDownload job={job} file="report" />
    </div>
  );
  const batchControls = canChange && (batch === null ? (
    <button type="button" id="batch-start" className="link" disabled={busy || draftOwner !== null}
      onClick={() => {
        focusNext.current = ["batch-drafts"];
        setBatch({ updated: job.updated_at, edits: {} });
      }}>
      Edit several descriptions at once
    </button>
  ) : (
    <>
      <p id="batch-drafts" tabIndex={-1} className="text-sm text-ink">
        {countOf(draftCount, "draft")}. Edit each description you want to change, then save them all together, so the PDF is made again only once.
        {draftCount >= MAX_BATCH && ` ${MAX_BATCH} is the most that can be saved at once.`}
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        <button type="button" className="btn btn-primary" disabled={busy || draftCount === 0 || draftOwner !== null || job.updated_at !== batch.updated} onClick={handleApplyBatch}>
          {action.status === "pending" ? "Saving..." : "Save all descriptions"}
        </button>
        <button type="button" className="btn btn-secondary" disabled={busy || draftOwner !== null} onClick={handleCancelBatch}>Cancel</button>
      </div>
      {job.updated_at !== batch.updated && (
        <div role="alert" className="mt-3 text-sm text-ink">
          <p>The PDF changed, so these drafts can't be saved. Copy them, cancel, then start again.</p>
          <ul className="mt-2 list-disc pl-5">
            {Object.entries(batch.edits).map(([key, text]) => {
              const change = shown?.figures.find((item) => item.id === Number(key));
              return <li key={key}>{change && `${changeTitle(change)}: `}{text}</li>;
            })}
          </ul>
        </div>
      )}
      {batchError && <p role="alert" className="mt-3 text-sm text-error">{batchError.message}</p>}
    </>
  ));
  const imageCard = (change: AppliedChange) => (
    <AppliedChangeCard
      key={change.id}
      jobId={id}
      change={change}
      revision={jobRevision(job)}
      disabled={!canChange || busy || (draftOwner !== null && draftOwner !== change.id) || (draftCount >= MAX_BATCH && batch?.edits[change.id] === undefined)}
      batchMode={batch !== null}
      draftText={batch?.edits[change.id]}
      feedback={feedback[change.id] ?? ""}
      onFeedback={(text) => setFeedback((typed) => ({ ...typed, [change.id]: text }))}
      editor={editor}
      onDecide={(decision) => handleDecide(change, decision)}
      onEdit={(text) => handleEdit(change, text)}
      pending={pendingOn(change.id, ["keep", "undo", "revise", "edit", "mark-decorative"])}
      actionError={action.status === "failed" && action.target === change.id ? errorOf("keep", "undo", "revise", "edit", "mark-decorative") : null}
    />
  );
  const issueCard = (task: ReviewTask) => {
    const verb = task.status === "resolved" ? "reopen" : "resolve";
    return (
      <FidelityIssueCard
        key={task.id}
        jobId={id}
        task={task}
        onMark={() => handleMark(task, verb)}
        marking={pendingOn(task.id, ["resolve", "reopen"]) !== null}
        disabled={locked}
      />
    );
  };

  return (
    <div className="max-w-3xl mx-auto pb-12">
      <Link
        to={`/jobs/${id}`}
        className="inline-flex items-center gap-1.5 text-sm text-ink-muted hover:text-ink transition-colors no-underline mb-6"
      >
        <ChevronLeftIcon size={14} />
        Back to result
      </Link>

      <div className="mb-8">
        <h1 id="review-title" tabIndex={-1} className="mb-1">
          Review
        </h1>
        <p className="text-sm text-ink-muted wrap-anywhere">
          {job.original_filename}
        </p>
      </div>

      {job.has_html && <div role="tablist" aria-label="Ways to review" className="flex gap-4 mb-6 border-b border-line">
        {(["pdf", "html"] as const).map(view => (
          <button type="button" key={view} id={`tab-${view}`} role="tab" aria-controls={`panel-${view}`}
            aria-selected={tab === view} tabIndex={tab === view ? 0 : -1}
            className="-mb-px border-b-2 border-transparent px-2 py-2 text-sm font-medium text-ink-muted hover:text-ink aria-selected:border-accent aria-selected:text-accent forced-colors:border-[Canvas] forced-colors:aria-selected:border-[Highlight]"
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
      {job.has_html && <div role="tabpanel" id="panel-html" aria-labelledby="tab-html" hidden={tab !== "html"}>
        {tab === "html" && <iframe title="What a screen reader reads" sandbox="" src={apiUrl(`/jobs/${id}/preview/document.html`)} className="w-full h-96 rounded-lg border border-line bg-surface" />}
      </div>}
      <div role={job.has_html ? "tabpanel" : undefined} id="panel-pdf"
        aria-labelledby={job.has_html ? "tab-pdf" : undefined} hidden={job.has_html && tab !== "pdf"}>
        {job.has_repair_check && shown?.repair && <RepairResult job={job} repair={shown.repair} />}
        {draftOwner !== null && <div className="mb-4 rounded-lg border border-line p-3 text-sm">
          You are writing a description. Save or cancel it before you do anything else here.
          <button type="button" className="link ml-3" disabled={editor.state.status === "saving"} onClick={() => editor.send({ type: "cancel" })}>Cancel draft</button>
        </div>}
        {markError && <p role="alert" className="mb-4 text-error">{markError.message}</p>}
        {context.status === "unavailable" && (
          <div className="card mb-8 border-warning/40 bg-warning-light p-5">
            <p className="text-sm text-ink">
              What there is to review can't be shown right now. Reload the page to try again. The downloads still work.
            </p>
            {downloads}
          </div>
        )}

        {(isHeld || blockingTasks.length > 0) && context.status !== "unavailable" && (
          <section className="space-y-4 mb-8">
            <div className={`card p-6 ${blockingTasks.length > 0 ? "border-error/40" : everyIssueResolved ? "" : "border-warning/40 bg-warning-light"}`}>
              <h2 className="text-lg mb-1">
                {blockingTasks.length > 0 ? "Issues to review" : OUTCOME_TITLES[everyIssueResolved ? "resolved" : "needs_fixes"]}
              </h2>
              <p className="text-sm text-ink">
                {blockingTasks.length > 0
                  ? `${countOf(blockingTasks.length, "issue")} could not be fixed automatically. Fix ${blockingTasks.length === 1 ? "it" : "each one"} in Acrobat or another tool, or mark it as resolved if it's fine as it is.`
                  : everyIssueResolved
                    ? "Marking an issue doesn't change the PDF. Make any fixes you planned in Acrobat or another tool."
                    : "Some issues could not be fixed automatically. Download the PDF and the report, then fix them in Acrobat or another tool."}
              </p>
              {downloads}
              <UnremediatedViolations violations={violations} />
            </div>
            {blockingTasks.map(issueCard)}
          </section>
        )}

        {isHeld && canChange && (
          <section className="card mb-8 p-5">
            <h2 className="text-lg">Fixed it yourself?</h2>
            <p className="mb-3 text-sm">Check your copy. We'll run the same accessibility check on it.</p>
            <label className="block mb-1 text-sm font-medium" htmlFor="repair-file">Your repaired PDF</label>
            <input type="file" id="repair-file" className="block max-w-full text-sm file:mr-3 file:rounded-lg file:border file:border-solid file:border-line file:bg-tint file:px-3 file:py-1.5 file:font-medium file:text-ink" accept=".pdf,application/pdf" disabled={busy}
              onChange={event => setRepairFile(event.target.files?.[0] ?? null)} />
            <button type="button" className="btn btn-secondary mt-4" disabled={!repairFile || locked} onClick={handleCheckRepair}>
              {action.status === "pending" && action.operation === "check-repair" ? "Sending..." : "Check my copy"}
            </button>
            {repairError && <p role="alert" className="mt-3 text-sm text-error">{repairError.message}</p>}
          </section>
        )}

        {pendingChanges.length > 0 && (
          <section className="space-y-4 mb-8">
            <div>
              <h2 className="text-xl mb-1">Image descriptions to look over</h2>
              <p className="mb-1 text-sm text-ink-muted">The app wrote these. Keep, undo or change each one.</p>
              {batchControls}
            </div>
            {pendingChanges.map(imageCard)}
          </section>
        )}

        {keptChanges.length > 0 && (
          <section className="space-y-4 mb-8">
            <div>
              <h2 className="text-xl mb-1">Image descriptions in the PDF now</h2>
              <p className="mb-1 text-sm text-ink-muted">You can still change any of these.</p>
              {pendingChanges.length === 0 && batchControls}
            </div>
            {keptChanges.map(imageCard)}
          </section>
        )}

        {additionalTasks.length > 0 && (
          <section className="space-y-4 mb-8">
            <div>
              <h2 className="text-xl mb-1">Optional checks</h2>
              <p className="text-sm text-ink-muted">
                These don't hold up the PDF. Look at them if you want to be more sure of it.
              </p>
            </div>
            {additionalTasks.map((task) => isFidelity(task) ? issueCard(task) : <ReviewTaskCard key={task.id} jobId={id} task={task} />)}
          </section>
        )}

        {resolvedTasks.length > 0 && (
          <section className="space-y-4 mb-8">
            <div>
              <h2 className="text-xl mb-1">Resolved</h2>
              <p className="text-sm text-ink-muted">Issues you marked as resolved. Reopen one to put it back on your list.</p>
            </div>
            {resolvedTasks.map(issueCard)}
          </section>
        )}

        {!hasReviewItems && !isHeld && context.status === "ready" && context.data.validation.compliant && job.validation_compliant === true && (
          <div className="card border-success/40 bg-success-light p-6">
            <h2 className="text-xl mb-2">
              Nothing to review
            </h2>
            <p className="text-sm text-ink mb-4">
              This PDF passed every check. To be more sure of it, listen to it with a screen reader.
            </p>
            <JobDownload job={job} file="report" />
          </div>
        )}
      </div>

      <ConfirmDialog
        open={question !== null}
        title={question?.title ?? ""}
        message={question?.message ?? ""}
        confirmLabel={question?.yes}
        cancelLabel={question?.no}
        onConfirm={() => reply(true)}
        onCancel={() => reply(false)}
      />
    </div>
  );
}
