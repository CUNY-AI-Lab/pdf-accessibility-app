import type { Ref } from "react";
import { Link } from "react-router-dom";
import { useDeleteConfirmation } from "../hooks/useDeleteConfirmation";
import { announce } from "../state/announcer";
import { jobProgress, knownJobStatus, OUTCOME_TITLES, waitingNote } from "../state/jobView";
import { formatDate, jobFacts } from "../utils/format";
import ConfirmDialog from "./ConfirmDialog";
import type { Job, JobStatus } from "../types";
import { CheckIcon } from "./Icons";

const STATUS_CONFIG: Record<
  JobStatus,
  { label: string; color: string; bg: string; dot: string }
> = {
  queued: {
    label: "Queued",
    color: "text-ink-muted",
    bg: "bg-tint",
    dot: "bg-ink-muted",
  },
  processing: {
    label: "Processing",
    color: "text-accent-deep",
    bg: "bg-accent-light",
    dot: "bg-accent animate-pulse",
  },
  manual_remediation: {
    label: "Needs fixes",
    color: "text-warning",
    bg: "bg-warning-light",
    dot: "bg-warning",
  },
  complete: {
    label: "Complete",
    color: "text-success",
    bg: "bg-success-light",
    dot: "bg-success",
  },
  failed: {
    label: "Failed",
    color: "text-error",
    bg: "bg-error-light",
    dot: "bg-error",
  },
};

/** Still held, but a person has been through every issue. */
const REVIEWED = { label: "Reviewed", color: "text-ink", bg: "bg-tint", dot: "bg-ink-muted" };

interface JobCardProps {
  job: Job;
  linkRef?: Ref<HTMLAnchorElement>;
}

export default function JobCard({ job, linkRef }: JobCardProps) {
  const status = knownJobStatus(job.status);
  const config = job.issues_resolved ? REVIEWED : status === "unknown" ? { label: "Unknown status", color: "text-ink-muted", bg: "bg-tint", dot: "bg-ink-muted" } : STATUS_CONFIG[status];
  const deletion = useDeleteConfirmation(job.id, () => announce(`Deleted ${job.original_filename}.`));
  const { completed: completedSteps, total, percent: progress } = jobProgress(job);

  const waiting = waitingNote(job);
  const isCompliant = job.validation_compliant ?? null;
  const linkTo = `/jobs/${job.id}`;

  return (
    <>
      <article
        className="card group relative p-5 transition-colors hover:border-accent"
      >
        {/* Top row: filename + status */}
        <div className="flex items-start justify-between gap-3 mb-3">
          <div className="min-w-0 flex-1">
            <h2 className="font-body text-sm tracking-normal wrap-anywhere">
              <Link ref={linkRef} to={linkTo} className="text-ink no-underline group-hover:text-accent after:absolute after:inset-0 after:rounded-2xl focus-visible:outline-none focus-visible:after:outline-3 focus-visible:after:outline-offset-2 focus-visible:after:outline-accent">
                {job.original_filename}
              </Link>
            </h2>
            <p className="mt-1 text-xs text-ink-muted">{jobFacts(job)}</p>
          </div>

          <span
            className={`
              inline-flex shrink-0 items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium
              ${config.color} ${config.bg}
            `}
          >
            <span className={`w-1.5 h-1.5 rounded-full ${config.dot}`} />
            {config.label}
          </span>
        </div>

        {waiting && <p className="text-xs text-ink-muted mb-3">{waiting}</p>}

        {/* Progress bar */}
        {!waiting && (job.status === "processing" || job.status === "queued") && (
          <div className="mb-3">
            <div className="h-2 bg-tint rounded-full overflow-hidden forced-color-adjust-none">
              <div
                className="h-full bg-accent rounded-full transition-colors"
                style={{ width: `${Math.max(progress, 8)}%` }}
              />
            </div>
            <p className="text-xs text-ink-muted mt-1">
              {completedSteps} of {total} steps complete
            </p>
          </div>
        )}

        {/* Outcome summary for finished jobs */}
        {job.status === "complete" && isCompliant === true && (
          <p className="text-xs text-success font-medium mb-3 flex items-center gap-1.5">
            <CheckIcon size={12} />
            Passed the PDF/UA check
          </p>
        )}
        {job.status === "complete" && isCompliant === false && (
          <p className="text-xs text-warning font-medium mb-3">
            Some issues remain
          </p>
        )}

        {job.issues_resolved && (
          <p className="text-xs font-medium mb-3 text-ink-muted">{OUTCOME_TITLES.resolved}</p>
        )}
        {job.has_repair_check && (
          <p className="text-xs font-medium mb-3 text-ink-muted">Your repaired copy has been checked</p>
        )}

        {job.error && (
          <p className="text-xs text-error bg-error-light rounded-lg px-3 py-2 mb-3 wrap-anywhere">
            {job.error}
          </p>
        )}

        {/* Footer */}
        <div className="flex items-center justify-between">
          <span className="text-xs text-ink-muted">
            {formatDate(job.updated_at)}
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={deletion.show}
              className="relative -my-1.5 grid size-8 place-items-center rounded-lg text-ink-muted transition-colors hover:bg-error-light hover:text-error"
              aria-label={`Delete ${job.original_filename}`}
            >
              <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="3 6 5 6 21 6" />
                <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
              </svg>
            </button>
            <span className="text-sm text-accent font-medium">
              View &rarr;
            </span>
          </div>
        </div>
      </article>
      <ConfirmDialog
        open={deletion.open}
        title="Delete this PDF?"
        message={`"${job.original_filename}" and everything made from it will be deleted. This can't be undone.`}
        confirmLabel="Delete"
        confirmPending={deletion.pending}
        errorMessage={deletion.error}
        onConfirm={deletion.confirm}
        onCancel={deletion.cancel}
      />
    </>
  );
}
