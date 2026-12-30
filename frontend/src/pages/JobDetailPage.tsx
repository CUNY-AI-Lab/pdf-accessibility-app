import { useEffect, useRef } from "react";
import { useMachine } from "../hooks/useMachine";
import { announce } from "../state/announcer";
import { disclosureTransition, type DisclosureState } from "../state/modes";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useJob, useReviewContext } from "../api/jobs";
import { useDeleteConfirmation } from "../hooks/useDeleteConfirmation";
import { complianceOutcome, downloadCapabilities, LOAD_FAILED, OUTCOME_TITLES, waitingNote, projectJobView } from "../state/jobView";
import ConfirmDialog from "../components/ConfirmDialog";
import { ChevronLeftIcon, ChevronRightIcon } from "../components/Icons";
import OutcomeHero from "../components/OutcomeHero";
import PipelineProgress from "../components/PipelineProgress";
import RemediationSummary from "../components/RemediationSummary";
import ValidationReport from "../components/ValidationReport";
import { formatBytes, formatClassification } from "../utils/format";
import { modelCost, pipelineSteps, removedProtection } from "../utils/steps";
import { asNumber } from "../utils/typeGuards";

export default function JobDetailPage() {
  const { id } = useParams<{ id: string }>();
  return <JobDetail key={id} id={id!} />;
}

function JobDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const { data: job, isLoading, error } = useJob(id!);
  const deletion = useDeleteConfirmation(id!, () => {
    announce(`Deleted ${job?.original_filename ?? "the job"}.`);
    navigate("/dashboard");
  });
  const view = projectJobView(job, isLoading, error);
  const waiting = job ? waitingNote(job) : null;
  const capabilities = downloadCapabilities(job);
  const hasFinalOutput = capabilities.pdf;
  const context = useReviewContext(job);
  const validationReport = context.status === "ready" ? context.data.validation : undefined;
  const followUpCount = context.status === "ready" ? context.data.tasks.filter((task) => task.status === "pending_review").length : 0;
  const appliedChangeCount = context.status === "ready" ? context.data.changes.filter((change) => change.review_status === "pending_review").length : 0;
  const { state: details, send: toggleDetails } = useMachine<DisclosureState, "toggle">("collapsed", disclosureTransition);
  const showDetails = details === "expanded";
  const reviewContextStatus = context.status;
  const fidelity =
    validationReport?.fidelity && typeof validationReport.fidelity === "object"
      ? (validationReport.fidelity as Record<string, unknown>)
      : {};
  const fidelitySummary =
    fidelity.summary && typeof fidelity.summary === "object"
      ? (fidelity.summary as Record<string, unknown>)
      : {};
  const blockingIssueCount =
    asNumber(fidelitySummary.blocking_tasks) ?? null;

  // The job query polls every few seconds while the job is active.
  const displaySteps = pipelineSteps(job?.steps);
  const taggingResult = displaySteps.find((s) => s.step_name === "tagging")?.result;

  const validationCompliant = job?.validation_compliant === true && validationReport?.compliant === true;
  const result = view.status === "failed"
    ? "Processing failed"
    : view.status === "output_ready" && reviewContextStatus !== "loading"
      ? OUTCOME_TITLES[complianceOutcome(view.job.status, validationCompliant, reviewContextStatus, view.job.issues_resolved)]
      : null;
  // Say how a job ended only to someone who was here while it ran.
  const wasActive = useRef(false);
  useEffect(() => {
    if (view.status === "active") wasActive.current = true;
    if (!wasActive.current || result === null) return;
    wasActive.current = false;
    announce(`${result}.`);
  }, [view.status, result]);

  if (view.status === "loading") {
    return (
      <div className="max-w-2xl mx-auto animate-pulse-soft">
        <h1 className="sr-only">Loading document</h1>
        <div className="h-6 bg-paper-warm rounded w-48 mb-2" />
        <div className="h-4 bg-paper-warm rounded w-32 mb-8" />
        <div className="space-y-4">
          {[1, 2, 3, 4, 5, 6].map((i) => (
            <div key={i} className="flex gap-4">
              <div className="w-10 h-10 rounded-xl bg-paper-warm" />
              <div className="flex-1 pt-2">
                <div className="h-4 bg-paper-warm rounded w-24 mb-1" />
                <div className="h-3 bg-paper-warm rounded w-48" />
              </div>
            </div>
          ))}
        </div>
      </div>
    );
  }

  if (view.status === "unavailable" || !job) {
    const failedToLoad = view.status === "unavailable" && view.reason === "request";
    return (
      <div className="text-center py-20">
        <h1 className="text-xl font-display text-ink mb-2">{failedToLoad ? "Job temporarily unavailable" : "Job not found"}</h1>
        <p className="text-sm text-ink-muted mb-6">
          {failedToLoad ? LOAD_FAILED : "This job may have been deleted or doesn't exist. Files are deleted 48 hours after they finish."}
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

  return (
    <div className="max-w-2xl mx-auto animate-fade-in">
      {/* Breadcrumb */}
      <Link
        to="/dashboard"
        className="
          inline-flex items-center gap-1.5 text-sm text-ink-muted
          hover:text-ink transition-colors no-underline mb-6
        "
      >
        <ChevronLeftIcon size={14} />
        Dashboard
      </Link>

      {/* Header */}
      <div className="mb-8">
        <h1 className="text-2xl md:text-3xl text-ink tracking-tight mb-1 wrap-anywhere">
          {job.original_filename}
        </h1>
        <div className="flex items-center gap-3 text-sm text-ink-muted">
          {job.file_size_bytes && (
            <span>{formatBytes(job.file_size_bytes)}</span>
          )}
          {job.classification && (
            <>
              <span className="opacity-30">&middot;</span>
              <span>{formatClassification(job.classification)}</span>
            </>
          )}
          {job.pipeline === "standard" && (
            <>
              <span className="opacity-30">&middot;</span>
              <span>Quick version</span>
            </>
          )}
          {job.page_count && (
            <>
              <span className="opacity-30">&middot;</span>
              <span>{job.page_count} pages</span>
            </>
          )}
        </div>
      </div>

      {job.notice && (
        <div role="status" className="rounded-xl border border-warning/30 bg-warning-light/20 p-5 mb-6">
          <h2 className="font-display text-lg text-ink mb-1">Job update</h2>
          <p className="text-sm text-ink-muted">{job.notice}</p>
        </div>
      )}

      {view.status === "unknown" && <p role="status" className="mb-6 text-ink-muted">This job has an unrecognized status. Its status will be checked again.</p>}

      {/* Pipeline progress */}
      <div className="rounded-xl border border-ink/6 bg-cream p-6 mb-6">
        <h2 className="text-lg font-display text-ink mb-5">
          Pipeline Progress
        </h2>
        {waiting && (
          <p className="text-sm text-ink-muted mb-5">
            {waiting}. You can close this page and come back; the file keeps its place.
          </p>
        )}
        <PipelineProgress steps={displaySteps} pipeline={job.pipeline} />
      </div>

      {hasFinalOutput && (
        <div className="space-y-6 animate-slide-up">
          {/* Layer 1: Outcome Hero */}
          <OutcomeHero
            jobId={job.id}
            filename={job.original_filename}
            hasHtml={capabilities.html}
            validationCompliant={validationCompliant}
            status={job.status === "complete" ? "complete" : "manual_remediation"}
            appliedChangeCount={appliedChangeCount}
            reviewTaskCount={followUpCount}
            blockingIssueCount={job.status === "manual_remediation" ? blockingIssueCount : null}
            issuesResolved={job.issues_resolved}
            reviewContextStatus={reviewContextStatus}
          />

          {reviewContextStatus === "unavailable" && (
            <div className="rounded-xl border border-warning/30 bg-warning-light/20 p-5">
              <h2 className="font-display text-lg text-ink mb-1">
                Review details unavailable
              </h2>
              <p className="text-sm text-ink-muted">
                Could not load review details right now. Reload the page to try again.
              </p>
            </div>
          )}

          {/* Layer 2: What We Did */}
          {validationReport && (
            <RemediationSummary
              report={validationReport}
              classification={job.classification}
              cost={modelCost(job.steps)}
              removed={removedProtection(job.steps)}
            />
          )}

          {/* Layer 3: Collapsible Technical Details */}
          {validationReport && (
            <div>
              <button
                type="button"
                aria-expanded={showDetails}
                onClick={() => toggleDetails("toggle")}
                className="
                  flex items-center gap-2 text-sm text-ink-muted
                  hover:text-ink transition-colors py-2
                "
              >
                <ChevronRightIcon
                  size={12}
                  className={`transition-transform duration-200 ${showDetails ? "rotate-90" : ""}`}
                />
                Technical Details
              </button>

              {showDetails && (
                <div className="space-y-6 mt-3 animate-fade-in">
                  <div className="rounded-xl border border-ink/6 bg-cream p-5">
                    <h3 className="font-display text-lg text-ink mb-4">
                      Accessibility Metadata
                    </h3>
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
                      <div className="rounded-lg bg-paper-warm/60 px-3 py-2">
                        <p className="text-ink-muted text-xs">Standard</p>
                        <p className="text-ink mt-0.5">
                          {validationReport.standard || "PDF/UA"}
                          {validationReport.profile ? ` (${validationReport.profile})` : ""}
                        </p>
                      </div>
                      <div className="rounded-lg bg-paper-warm/60 px-3 py-2">
                        <p className="text-ink-muted text-xs">Validator</p>
                        <p className="text-ink mt-0.5">
                          {validationReport.validator || "unknown"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-paper-warm/60 px-3 py-2">
                        <p className="text-ink-muted text-xs">Links Tagged</p>
                        <p className="text-ink mt-0.5">
                          {asNumber(taggingResult?.links_tagged) ?? "n/a"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-paper-warm/60 px-3 py-2">
                        <p className="text-ink-muted text-xs">Decorative Figures Artifacted</p>
                        <p className="text-ink mt-0.5">
                          {asNumber(taggingResult?.decorative_figures_artifacted) ?? "n/a"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-paper-warm/60 px-3 py-2">
                        <p className="text-ink-muted text-xs">Bookmarks Added</p>
                        <p className="text-ink mt-0.5">
                          {asNumber(taggingResult?.bookmarks_added) ?? "n/a"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-paper-warm/60 px-3 py-2">
                        <p className="text-ink-muted text-xs">Report Timestamp</p>
                        <p className="text-ink mt-0.5">
                          {validationReport.generated_at
                            ? new Date(validationReport.generated_at).toLocaleString()
                            : "n/a"}
                        </p>
                      </div>
                    </div>
                    <p className="text-xs text-ink-muted mt-4">
                      Automated validation is a strong signal but not a complete substitute
                      for manual assistive-technology testing.
                    </p>
                  </div>

                  <ValidationReport report={validationReport} />
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {job.status === "failed" && (
        <div className="space-y-4">
          <OutcomeHero
            jobId={job.id}
            filename={job.original_filename}
            status="failed"
            appliedChangeCount={0}
            reviewTaskCount={0}
            error={job.error}
          />
          <button
            type="button"
            onClick={() => {
              deletion.show();
            }}
            className="
              px-4 py-2 rounded-lg text-sm font-medium
              bg-paper-warm text-ink-muted
              hover:bg-error-light hover:text-error transition-colors
            "
          >
            Delete Job
          </button>
          <ConfirmDialog
            open={deletion.open}
            title="Delete Job"
            message="Delete this failed job? This action cannot be undone."
            confirmLabel="Delete"
            cancelLabel="Cancel"
            confirmPending={deletion.pending}
            errorMessage={deletion.error}
            onConfirm={deletion.confirm}
            onCancel={deletion.cancel}
          />
        </div>
      )}
    </div>
  );
}
