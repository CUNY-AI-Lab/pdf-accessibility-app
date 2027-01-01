import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { complianceOutcome, OUTCOME_TITLES, type ReviewContext } from "../state/jobView";
import type { Job } from "../types";
import { countOf } from "../utils/format";
import { ArrowRightIcon, CheckIcon, WarningIcon, XIcon } from "./Icons";
import JobDownload from "./JobDownload";

interface OutcomeHeroProps {
  job: Job;
  validationCompliant?: boolean;
  /** Image descriptions waiting for a decision. */
  descriptionCount?: number;
  /** Optional checks still open. */
  checkCount?: number;
  /** Issues that hold the PDF and are still open. */
  issueCount?: number;
  reviewContextStatus?: ReviewContext<unknown>["status"];
}

const TONES = {
  success: { card: "border-success/40 bg-success-light", badge: "bg-success", icon: <CheckIcon size={24} /> },
  warning: { card: "border-warning/40 bg-warning-light", badge: "bg-warning", icon: <WarningIcon size={22} /> },
  error: { card: "border-error/40 bg-error-light", badge: "bg-error", icon: <XIcon size={22} /> },
  neutral: { card: "", badge: "bg-ink-muted", icon: <CheckIcon size={24} /> },
};

export function OutcomeCard({ tone, title, children }: { tone: keyof typeof TONES; title: string; children: ReactNode }) {
  const { card, badge, icon } = TONES[tone];
  return (
    <section className={`card p-6 ${card}`}>
      <div className="flex items-start gap-4">
        <div className={`size-11 rounded-full text-white flex items-center justify-center shrink-0 ${badge}`}>
          {icon}
        </div>
        <div className="min-w-0 flex-1">
          <h2 className="text-xl mb-1">{title}</h2>
          {children}
        </div>
      </div>
    </section>
  );
}

/** How a PDF came out, with its files. */
export default function OutcomeHero({
  job,
  validationCompliant = false,
  descriptionCount = 0,
  checkCount = 0,
  issueCount = 0,
  reviewContextStatus = "not_applicable",
}: OutcomeHeroProps) {
  const outcome = complianceOutcome(job.status, validationCompliant, reviewContextStatus, job.issues_resolved);
  const optional = [
    descriptionCount > 0 && countOf(descriptionCount, "image description"),
    checkCount > 0 && countOf(checkCount, "optional check"),
  ].filter(Boolean).join(" and ");

  let text: string;
  if (outcome === "resolved") {
    text = "You've been through everything the app could not fix. The PDF itself hasn't changed, so make any fixes you planned in Acrobat or another tool.";
  } else if (outcome === "needs_fixes") {
    text = `${issueCount > 0 ? countOf(issueCount, "issue") : "Some issues"} could not be fixed automatically. See ${issueCount === 1 ? "it" : "them"} here, then fix ${issueCount === 1 ? "it" : "them"} in Acrobat or another tool.`;
    if (optional) text += ` There ${descriptionCount + checkCount === 1 ? "is" : "are"} also ${optional} to look over.`;
  } else if (outcome === "passed") {
    text = `It passed the automatic accessibility checks. ${optional ? `You can review ${optional}.` : "Listen to it with a screen reader before you share it."}`;
  } else {
    text = reviewContextStatus === "ready"
      ? "It has not passed every check. The report lists what is left."
      : "The results of the checks can't be shown yet.";
  }

  const review = (
    <Link to={`/jobs/${job.id}/review`} className={`btn ${outcome === "needs_fixes" ? "btn-primary" : "btn-secondary"}`}>
      {outcome === "needs_fixes"
        ? issueCount === 1 ? "See the issue" : issueCount > 1 ? `See the ${issueCount} issues` : "See the issues"
        : descriptionCount > 0 ? "Review image descriptions" : checkCount > 0 ? "Review checks" : "Review"}
      <ArrowRightIcon size={14} />
    </Link>
  );
  return (
    <OutcomeCard tone={outcome === "needs_fixes" ? "warning" : outcome === "resolved" ? "neutral" : "success"} title={OUTCOME_TITLES[outcome]}>
      <p className="text-sm text-ink">{text}</p>
      <div className="flex flex-wrap items-center gap-3 mt-4">
        {outcome === "needs_fixes" && review}
        <JobDownload job={job} file="pdf" />
        {outcome !== "needs_fixes" && review}
        {job.has_html && <JobDownload job={job} file="html" />}
        <JobDownload job={job} file="report" />
      </div>
      <p className="mt-4 text-xs text-ink-muted">Files are deleted 48 hours after they finish.</p>
    </OutcomeCard>
  );
}
