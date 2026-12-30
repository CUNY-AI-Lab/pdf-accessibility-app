import { useEffect, useRef } from "react";
import { useMachine } from "../hooks/useMachine";
import { announce } from "../state/announcer";
import { disclosureTransition, type DisclosureState } from "../state/modes";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useJob, useReviewContext } from "../api/jobs";
import { useDeleteConfirmation } from "../hooks/useDeleteConfirmation";
import { complianceOutcome, LOAD_FAILED, OUTCOME_TITLES, projectJobView, repairSummary, waitingNote } from "../state/jobView";
import ConfirmDialog from "../components/ConfirmDialog";
import { ChevronLeftIcon, ChevronRightIcon } from "../components/Icons";
import OutcomeHero, { OutcomeCard } from "../components/OutcomeHero";
import PipelineProgress from "../components/PipelineProgress";
import RemediationSummary from "../components/RemediationSummary";
import RepairResult from "../components/RepairResult";
import ValidationReport from "../components/ValidationReport";
import { jobFacts } from "../utils/format";
import { modelCost, pipelineSteps, removedProtection } from "../utils/steps";
import { asNumber } from "../utils/typeGuards";

export default function JobDetailPage() {
  const { id } = useParams<{ id: string }>();
  return <JobDetail key={id} id={id!} />;
}

function JobDetail({ id }: { id: string }) {
  const navigate = useNavigate();
  const { data: job, isLoading, error } = useJob(id);
  const deletion = useDeleteConfirmation(id, () => {
    announce(`Deleted ${job?.original_filename ?? "the PDF"}.`);
    navigate("/dashboard");
  });
  const view = projectJobView(job, isLoading, error);
  const waiting = job ? waitingNote(job) : null;
  const context = useReviewContext(job);
  const review = context.status === "ready" ? context.data : null;
  const validationReport = review?.validation;
  const openTasks = review?.tasks.filter((task) => task.status === "pending_review") ?? [];
  const issueCount = openTasks.filter((task) => task.blocking).length;
  const repair = job?.has_repair_check ? review?.repair : null;
  const { state: details, send: toggleDetails } = useMachine<DisclosureState, "toggle">("collapsed", disclosureTransition);
  const showDetails = details === "expanded";

  // The job query polls every few seconds while the job is active.
  const displaySteps = pipelineSteps(job?.steps);
  const taggingResult = displaySteps.find((s) => s.step_name === "tagging")?.result;

  const validationCompliant = job?.validation_compliant === true && validationReport?.compliant === true;
  let result: string | null = null;
  if (view.status === "failed") result = "Processing failed.";
  if (view.status === "output_ready" && context.status !== "loading") {
    const outcome = `${OUTCOME_TITLES[complianceOutcome(view.job.status, validationCompliant, context.status, view.job.issues_resolved)]}.`;
    // Someone who sent a copy they fixed is waiting to hear about that one.
    result = repair ? `${repairSummary(repair)} The app's own version: ${outcome}` : outcome;
  }
  // Say how a PDF ended only to someone who was here while it ran.
  const wasActive = useRef(false);
  useEffect(() => {
    if (view.status === "active") wasActive.current = true;
    if (!wasActive.current || result === null) return;
    wasActive.current = false;
    announce(result);
  }, [view.status, result]);

  if (view.status === "loading") {
    return (
      <div className="max-w-2xl mx-auto animate-pulse">
        <h1 className="sr-only">Loading PDF</h1>
        <div className="h-6 bg-tint rounded w-48 mb-2" />
        <div className="h-4 bg-tint rounded w-32 mb-8" />
        <div className="space-y-4">
          {[1, 2, 3, 4, 5, 6].map((i) => (
            <div key={i} className="flex gap-4">
              <div className="size-8 rounded-full bg-tint" />
              <div className="flex-1 pt-2">
                <div className="h-4 bg-tint rounded w-24 mb-1" />
                <div className="h-3 bg-tint rounded w-48" />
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
        <h1 className="mb-2">{failedToLoad ? "This PDF can't be shown right now" : "PDF not found"}</h1>
        <p className="text-sm text-ink-muted mb-6">
          {failedToLoad ? LOAD_FAILED : "It may have been deleted. Files are deleted 48 hours after they finish."}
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

  return (
    <div className="max-w-2xl mx-auto">
      {/* Breadcrumb */}
      <Link
        to="/dashboard"
        className="inline-flex items-center gap-1.5 text-sm text-ink-muted hover:text-ink transition-colors no-underline mb-6"
      >
        <ChevronLeftIcon size={14} />
        Dashboard
      </Link>

      {/* Header */}
      <div className="mb-8">
        <h1 className="mb-1 wrap-anywhere">
          {job.original_filename}
        </h1>
        <p className="text-sm text-ink-muted">{jobFacts(job)}</p>
      </div>

      {job.notice && (
        <div role="status" className="card border-warning/40 bg-warning-light p-5 mb-6">
          <h2 className="text-lg mb-1">About your last change</h2>
          <p className="text-sm text-ink">{job.notice}</p>
        </div>
      )}

      {view.status === "unknown" && <p role="status" className="mb-6 text-ink-muted">The app doesn't recognize the status of this PDF. It will check again.</p>}

      {view.status === "active" && (
        <div className="card p-6">
          <h2 className="text-lg mb-5">Progress</h2>
          {waiting && (
            <p className="text-sm text-ink-muted mb-5">
              {waiting}. You can close this page and come back; the PDF keeps its place.
            </p>
          )}
          <PipelineProgress steps={displaySteps} />
        </div>
      )}

      {view.status === "output_ready" && (
        <div className="space-y-6">
          {repair && <RepairResult job={job} repair={repair} />}

          <OutcomeHero
            job={job}
            validationCompliant={validationCompliant}
            descriptionCount={review?.changes.filter((change) => change.review_status === "pending_review").length}
            checkCount={openTasks.length - issueCount}
            issueCount={issueCount}
            reviewContextStatus={context.status}
          />

          {context.status === "unavailable" && (
            <div className="card border-warning/40 bg-warning-light p-5">
              <h2 className="text-lg mb-1">
                The details can't be shown right now
              </h2>
              <p className="text-sm text-ink">
                Reload the page to try again.
              </p>
            </div>
          )}

          {validationReport && (
            <RemediationSummary
              report={validationReport}
              classification={job.classification}
              cost={modelCost(job.steps)}
              removed={removedProtection(job.steps)}
            />
          )}

          {validationReport && (
            <div>
              <button
                type="button"
                aria-expanded={showDetails}
                onClick={() => toggleDetails("toggle")}
                className="flex items-center gap-2 text-sm text-ink-muted hover:text-ink transition-colors py-2"
              >
                <ChevronRightIcon
                  size={12}
                  className={`transition-transform duration-200 ${showDetails ? "rotate-90" : ""}`}
                />
                Technical details
              </button>

              {showDetails && (
                <div className="space-y-6 mt-3">
                  <div className="card p-5">
                    <h3 className="text-lg mb-4">
                      About the check
                    </h3>
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
                      <div className="rounded-lg bg-tint px-3 py-2">
                        <p className="text-ink-muted text-xs">Standard</p>
                        <p className="text-ink mt-0.5">
                          {validationReport.standard || "PDF/UA"}
                          {validationReport.profile ? ` (${validationReport.profile})` : ""}
                        </p>
                      </div>
                      <div className="rounded-lg bg-tint px-3 py-2">
                        <p className="text-ink-muted text-xs">Checked with</p>
                        <p className="text-ink mt-0.5">
                          {validationReport.validator || "unknown"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-tint px-3 py-2">
                        <p className="text-ink-muted text-xs">Links tagged</p>
                        <p className="text-ink mt-0.5">
                          {asNumber(taggingResult?.links_tagged) ?? "n/a"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-tint px-3 py-2">
                        <p className="text-ink-muted text-xs">Decorative images skipped</p>
                        <p className="text-ink mt-0.5">
                          {asNumber(taggingResult?.decorative_figures_artifacted) ?? "n/a"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-tint px-3 py-2">
                        <p className="text-ink-muted text-xs">Bookmarks added</p>
                        <p className="text-ink mt-0.5">
                          {asNumber(taggingResult?.bookmarks_added) ?? "n/a"}
                        </p>
                      </div>
                      <div className="rounded-lg bg-tint px-3 py-2">
                        <p className="text-ink-muted text-xs">Checked on</p>
                        <p className="text-ink mt-0.5">
                          {validationReport.generated_at
                            ? new Date(validationReport.generated_at).toLocaleString()
                            : "n/a"}
                        </p>
                      </div>
                    </div>
                    <p className="text-xs text-ink-muted mt-4">
                      These checks are automatic. They don't replace listening to the PDF
                      with a screen reader.
                    </p>
                  </div>

                  <ValidationReport report={validationReport} />
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {view.status === "failed" && (
        <>
          <OutcomeCard tone="error" title="Processing failed">
            {job.error && <p className="text-sm text-ink wrap-anywhere">{job.error}</p>}
            <div className="flex flex-wrap items-center gap-3 mt-4">
              <Link to="/" className="btn btn-primary">Upload again</Link>
              <button type="button" onClick={deletion.show} className="btn btn-secondary">
                Delete
              </button>
            </div>
          </OutcomeCard>
          <ConfirmDialog
            open={deletion.open}
            title="Delete this PDF?"
            message="It will be taken off your dashboard. This can't be undone."
            confirmLabel="Delete"
            confirmPending={deletion.pending}
            errorMessage={deletion.error}
            onConfirm={deletion.confirm}
            onCancel={deletion.cancel}
          />
        </>
      )}
    </div>
  );
}
