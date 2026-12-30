import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { Job, JobStatus } from "../types";
import { useMachine } from "../hooks/useMachine";
import { announce } from "../state/announcer";
import { filterTransition, type DashboardFilter } from "../state/modes";
import { Link } from "react-router-dom";
import { jobListQuery, useJobs } from "../api/jobs";
import DownloadLink from "../components/DownloadLink";
import { DownloadIcon } from "../components/Icons";
import JobCard from "../components/JobCard";
import { outputReady } from "../state/jobView";
import { countOf } from "../utils/format";

const FILTERS: { label: string; value: JobStatus | undefined }[] = [
  { label: "All", value: undefined },
  { label: "Queued", value: "queued" },
  { label: "Processing", value: "processing" },
  { label: "Needs fixes", value: "manual_remediation" },
  { label: "Complete", value: "complete" },
  { label: "Failed", value: "failed" },
];

export default function DashboardPage() {
  const { state: filter, send: setFilter } = useMachine<DashboardFilter, DashboardFilter>(undefined, filterTransition);
  // The whole list, so that what finishes is noticed whichever part of it is shown.
  const { data, isLoading, error } = useJobs();
  // One that a person has been through no longer needs fixes from them.
  const shown = data?.jobs.filter((job) => filter === undefined || (job.status === filter && !job.issues_resolved)) ?? [];

  // Say which PDFs finish while the list is open.
  const lastStatus = useRef(new Map<string, string>());
  useEffect(() => {
    const finished: string[] = [];
    for (const job of data?.jobs ?? []) {
      const before = lastStatus.current.get(job.id);
      const ended = job.status !== "queued" && job.status !== "processing";
      if (ended && (before === "queued" || before === "processing")) {
        finished.push(`${job.original_filename}: ${FILTERS.find((f) => f.value === job.status)?.label ?? job.status}.`);
      }
      lastStatus.current.set(job.id, job.status);
    }
    if (finished.length > 0) announce(finished.join(" "));
  }, [data]);

  // A card that goes, because its PDF was deleted or no longer fits the filter,
  // takes the focus with it. The focus moves to the nearest card that is left.
  const heading = useRef<HTMLHeadingElement>(null);
  const links = useRef(new Map<string, HTMLAnchorElement>());
  const focused = useRef<string | null>(null);
  const before = useRef<string[]>([]);
  useEffect(() => {
    const ids = before.current;
    before.current = shown.map((job) => job.id);
    const gone = focused.current;
    if (gone === null || links.current.has(gone) || document.activeElement !== document.body) return;
    focused.current = null;
    const index = ids.indexOf(gone);
    const nearest = [...ids.slice(index + 1), ...ids.slice(0, index).reverse()].find((id) => links.current.has(id));
    ((nearest && links.current.get(nearest)) || heading.current)?.focus();
  });

  const count = (matches: (job: Job) => boolean) => data?.jobs.filter(matches).length ?? 0;
  const waiting = count((job) => job.status === "queued");
  const working = count((job) => job.status === "processing");
  const finished = count(outputReady);
  const complete = count((job) => job.status === "complete");
  const total = countOf(data?.total ?? 0, "PDF");

  const client = useQueryClient();
  /** Asks for the list before a download made from it. */
  const listHas = (matches: (job: Job) => boolean) => async () =>
    (await client.fetchQuery({ ...jobListQuery, retry: false })).jobs.some(matches);

  return (
    <div>
      {/* Header */}
      <div className="flex flex-wrap items-end justify-between gap-4 mb-8">
        <div>
          <h1 ref={heading} tabIndex={-1}>Dashboard</h1>
          <p role="status" className="text-sm text-ink-muted mt-1">
            {data ? (filter === undefined ? total : `${shown.length} of ${total}`) : isLoading ? "Loading your PDFs…" : ""}
          </p>
          {waiting > 0 && (
            <p className="text-sm text-ink-muted mt-1">
              {working} being worked on, {waiting} waiting. You can close this page and come back; they keep their place in line.
              If one is still waiting a day from now, open this page again to keep it in line.
            </p>
          )}
          {data && data.jobs.length > 0 && (
            <p className="text-sm text-ink-muted mt-1">Files are deleted 48 hours after they finish.</p>
          )}
          {complete > 0 && (
            <p id="course-pack-holds" className="text-sm text-ink-muted mt-1">
              The course pack holds {complete === 1 ? "the 1 PDF" : `the ${complete} PDFs`} marked Complete.
              {finished > complete && ` It leaves out ${finished - complete} that the app could not fully fix.`}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          {complete > 0 && (
            <DownloadLink
              path="/jobs/download/course-pack.zip"
              name="course-pack.zip"
              ready={listHas((job) => job.status === "complete")}
              describedBy="course-pack-holds"
              className="btn btn-secondary"
            >
              <DownloadIcon size={14} />
              Download course pack
            </DownloadLink>
          )}
          {finished > 0 && (
            <DownloadLink
              path="/jobs/download/batch-report.html"
              name="batch_accessibility_report.html"
              ready={listHas(outputReady)}
              className="btn btn-secondary"
            >
              <DownloadIcon size={14} />
              Download all reports
            </DownloadLink>
          )}
          <Link
            to="/"
            className="btn btn-primary"
          >
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <line x1="12" y1="5" x2="12" y2="19" />
              <line x1="5" y1="12" x2="19" y2="12" />
            </svg>
            Upload
          </Link>
        </div>
      </div>

      {/* Filters */}
      <div role="group" aria-label="Filter by status" className="flex flex-wrap items-center gap-1 mb-6 pb-1">
        {FILTERS.map((f) => (
          <button
            key={f.label}
            type="button"
            aria-pressed={filter === f.value}
            onClick={() => setFilter(f.value)}
            className={`
              px-3.5 py-1.5 rounded-lg text-sm font-medium whitespace-nowrap
              transition-colors
              ${
                filter === f.value
                  ? "bg-accent-light text-accent-deep forced-colors:underline"
                  : "text-ink-muted hover:text-ink hover:bg-tint"
              }
            `}
          >
            {f.label}
          </button>
        ))}
      </div>

      {/* Content */}
      {isLoading ? (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {[1, 2, 3].map((i) => (
            <div
              key={i}
              className="card p-5 animate-pulse"
            >
              <div className="h-4 bg-tint rounded w-3/4 mb-3" />
              <div className="h-3 bg-tint rounded w-1/2 mb-4" />
              <div className="h-6 bg-tint rounded-full w-24" />
            </div>
          ))}
        </div>
      ) : error && !data ? (
        <div role="alert" className="text-center py-16">
          <p className="text-sm text-error font-medium">Your PDFs can't be shown right now</p>
          <p className="text-xs text-ink-muted mt-1">
            {error instanceof Error ? error.message : "Unknown error"}
          </p>
        </div>
      ) : shown.length === 0 ? (
        <div className="py-16 text-center">
          <h2 className="text-xl mb-2">{filter === undefined ? "No PDFs yet" : "No PDFs with this status"}</h2>
          {filter === undefined && (
            <>
              <p className="text-sm text-ink-muted mb-6">PDFs you upload are listed here.</p>
              <Link to="/" className="btn btn-primary">Upload a PDF</Link>
            </>
          )}
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {shown.map((job) => (
            <div
              key={job.id}
              className="grid"
              onFocus={() => { focused.current = job.id; }}
              onBlur={() => { focused.current = null; }}
            >
              <JobCard
                job={job}
                // The router's Link calls this with null instead of the cleanup it could return.
                linkRef={(node) => {
                  if (node) links.current.set(job.id, node);
                  else links.current.delete(job.id);
                }}
              />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
