import { Link } from "react-router-dom";
import { apiUrl } from "../api/client";
import { complianceOutcome, OUTCOME_TITLES, type ReviewContext } from "../state/jobView";
import type { TerminalJobStatus } from "../types";
import { pluralize } from "../utils/format";
import DownloadButton from "./DownloadButton";
import { ArrowRightIcon, CheckIcon, WarningIcon, XIcon } from "./Icons";

interface OutcomeHeroProps {
  jobId: string;
  filename: string;
  status: TerminalJobStatus;
  hasHtml?: boolean;
  validationCompliant?: boolean;
  appliedChangeCount?: number;
  reviewTaskCount?: number;
  blockingIssueCount?: number | null;
  issuesResolved?: boolean;
  reviewContextStatus?: ReviewContext<unknown>["status"];
  error?: string;
}

function reviewSummary(appliedChangeCount: number, reviewTaskCount: number): string | null {
  if (appliedChangeCount > 0 && reviewTaskCount > 0) {
    return `${appliedChangeCount} image ${pluralize(appliedChangeCount, "description")} and ${reviewTaskCount} additional ${pluralize(reviewTaskCount, "check")}`;
  }
  if (appliedChangeCount > 0) {
    return `${appliedChangeCount} image ${pluralize(appliedChangeCount, "description")}`;
  }
  if (reviewTaskCount > 0) {
    return `${reviewTaskCount} additional ${pluralize(reviewTaskCount, "check")}`;
  }
  return null;
}

function reviewButtonLabel(appliedChangeCount: number, reviewTaskCount: number): string {
  if (appliedChangeCount > 0) return "Review Image Descriptions";
  // With nothing left to settle, it is still where decisions are changed.
  return reviewTaskCount > 0 ? "Review Checks" : "Review";
}

export default function OutcomeHero({
  jobId,
  filename,
  status,
  hasHtml = false,
  validationCompliant = false,
  appliedChangeCount = 0,
  reviewTaskCount = 0,
  blockingIssueCount = null,
  issuesResolved = false,
  reviewContextStatus = "not_applicable",
  error,
}: OutcomeHeroProps) {
  const outcome = complianceOutcome(status, validationCompliant, reviewContextStatus, issuesResolved);
  const summary = reviewSummary(appliedChangeCount, reviewTaskCount);
  const reviewLabel = reviewButtonLabel(appliedChangeCount, reviewTaskCount);

  if (status === "failed") {
    return (
      <div className="card border-error/40 bg-error-light p-6">
        <div className="flex items-start gap-4">
          <div className="size-11 rounded-full bg-error text-white flex items-center justify-center shrink-0">
            <XIcon size={22} />
          </div>
          <div>
            <h2 className="text-xl mb-1">
              Processing failed
            </h2>
            {error && (
              <p className="text-sm text-ink">{error}</p>
            )}
          </div>
        </div>
      </div>
    );
  }

  if (status === "complete") {
    return (
      <div className="card border-success/40 bg-success-light p-6">
        <div className="flex items-start gap-4">
          <div className="size-11 rounded-full bg-success text-white flex items-center justify-center shrink-0">
            <CheckIcon size={24} />
          </div>
          <div className="flex-1">
            <h2 className="text-xl mb-1">
              {OUTCOME_TITLES[outcome]}
            </h2>
            <p className="text-sm text-ink">
              {reviewContextStatus !== "ready"
                ? "Review details and validation are not available yet."
                : outcome !== "passed"
                  ? "The output is available. Check the report for unresolved or unverified compliance issues."
                  : summary
                    ? `Automated compliance checks passed. You can review ${summary}.`
                    : "Automated compliance checks passed. Review the PDF with assistive technologies before sharing."}
            </p>
            <div className="flex flex-wrap items-center gap-3 mt-4">
              <DownloadButton jobId={jobId} filename={filename} type="pdf" />
              {hasHtml && <DownloadButton jobId={jobId} filename={filename} type="html" />}
              <Link
                to={`/jobs/${jobId}/review`}
                className="btn btn-secondary"
              >
                {reviewLabel}
                <ArrowRightIcon size={14} />
              </Link>
              <a
                href={apiUrl(`/jobs/${jobId}/download/report.html`)}
                download={`report_${filename.replace(/\.pdf$/i, "")}.html`}
                className="link"
              >
                Download report
              </a>
            </div>
          </div>
        </div>
      </div>
    );
  }

  // Held for issues: some still open, or all of them marked as resolved.
  const resolved = outcome === "resolved";
  return (
    <div className={`card p-6 ${resolved ? "" : "border-warning/40 bg-warning-light"}`}>
      <div className="flex items-start gap-4">
        <div className={`size-11 rounded-full text-white flex items-center justify-center shrink-0 ${resolved ? "bg-ink-muted" : "bg-warning"}`}>
          {resolved ? <CheckIcon size={24} /> : <WarningIcon size={22} />}
        </div>
        <div className="flex-1">
          <h2 className="text-xl mb-1">
            {OUTCOME_TITLES[outcome]}
          </h2>
          <p className="text-sm text-ink">
            {outcome === "resolved"
              ? "You've been through everything the app could not fix. The PDF itself hasn't changed, so make any fixes you planned in Acrobat or another tool."
              : `${blockingIssueCount ? `${blockingIssueCount} ${pluralize(blockingIssueCount, "issue")}` : "Some issues"} could not be fixed automatically. Download the current PDF and report to continue remediation in Acrobat or another tool.`}
          </p>
          <div className="flex flex-wrap items-center gap-3 mt-4">
            <DownloadButton jobId={jobId} filename={filename} type="pdf" />
            {hasHtml && <DownloadButton jobId={jobId} filename={filename} type="html" />}
            <Link
              to={`/jobs/${jobId}/review`}
              className="btn btn-secondary"
            >
              {reviewLabel}
              <ArrowRightIcon size={14} />
            </Link>
            <a
              href={apiUrl(`/jobs/${jobId}/download/report.html`)}
              download={`report_${filename.replace(/\.pdf$/i, "")}.html`}
              className="link"
            >
              Download report
            </a>
          </div>
        </div>
      </div>
    </div>
  );
}
