import { useEffect, useRef, useState } from "react";
import type { Job, JobStatus } from "../types";
import { useMachine } from "../hooks/useMachine";
import { announce } from "../state/announcer";
import { filterTransition, type DashboardFilter } from "../state/modes";
import { Link } from "react-router-dom";
import { apiUrl } from "../api/client";
import { useJobs } from "../api/jobs";
import JobCard from "../components/JobCard";
import { pluralize } from "../utils/format";


const FILTERS: { label: string; value: JobStatus | undefined }[] = [
  { label: "All", value: undefined },
  { label: "Queued", value: "queued" },
  { label: "Processing", value: "processing" },
  { label: "Needs Fixes", value: "manual_remediation" },
  { label: "Complete", value: "complete" },
  { label: "Failed", value: "failed" },
];

export default function DashboardPage() {
  const { state: filter, send: setFilter } = useMachine<DashboardFilter, DashboardFilter>(undefined, filterTransition);
  const { data, isLoading, error } = useJobs(filter);

  // Say which documents finish while the list is open.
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

  // Deleting a card removes the focused button, so focus moves to a neighbor
  // once the list no longer has the card.
  const heading = useRef<HTMLHeadingElement>(null);
  const links = useRef(new Map<string, HTMLAnchorElement>());
  const [deleted, setDeleted] = useState<{ id: string; neighbor?: string } | null>(null);
  const movedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!deleted || movedFor.current === deleted.id || !data || data.jobs.some((job) => job.id === deleted.id)) return;
    movedFor.current = deleted.id;
    ((deleted.neighbor && links.current.get(deleted.neighbor)) || heading.current)?.focus();
  }, [deleted, data]);
  const handleDeleted = (job: Job) => {
    const jobs = data?.jobs ?? [];
    const index = jobs.findIndex((item) => item.id === job.id);
    setDeleted({ id: job.id, neighbor: (jobs[index + 1] ?? jobs[index - 1])?.id });
  };

  const waiting = data?.jobs.filter((job) => job.status === "queued").length ?? 0;
  const working = data?.jobs.filter((job) => job.status === "processing").length ?? 0;
  const hasCompletedJobs = data?.jobs.some(
    (j) => j.status === "complete" || j.status === "manual_remediation",
  );

  return (
    <div className="animate-fade-in">
      {/* Header */}
      <div className="flex flex-wrap items-end justify-between gap-4 mb-8">
        <div>
          <h1 ref={heading} tabIndex={-1} className="text-3xl text-ink tracking-tight">Dashboard</h1>
          <p role="status" className="text-sm text-ink-muted mt-1">
            {data ? `${data.total} ${pluralize(data.total, "document")}` : isLoading ? "Loading documents…" : ""}
          </p>
          {waiting > 0 && (
            <p className="text-sm text-ink-muted mt-1">
              {working} being worked on, {waiting} waiting. You can close this page and come back; files keep their place.
              If one is still waiting a day from now, open this page again to keep it in line.
            </p>
          )}
          {data && data.jobs.length > 0 && (
            <p className="text-sm text-ink-muted mt-1">Files are deleted 48 hours after they finish.</p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          {data?.jobs.some(job => job.status === "complete") && (
            <a href={apiUrl("/jobs/download/course-pack.zip")} download="course-pack.zip"
              className="rounded-lg border border-ink/10 bg-white px-3 py-2 text-sm text-accent">
              Download completed course pack
            </a>
          )}
          {hasCompletedJobs && (
            <a
              href={apiUrl("/jobs/download/batch-report.html")}
              download="batch_accessibility_report.html"
              className="
                inline-flex items-center gap-2 px-4 py-2.5 rounded-xl
                border border-ink/10 bg-white text-ink text-sm font-medium
                hover:border-ink/20 hover:bg-paper-warm
                shadow-sm hover:shadow-card
                transition-all duration-200 no-underline
              "
            >
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                <polyline points="7 10 12 15 17 10" />
                <line x1="12" y1="15" x2="12" y2="3" />
              </svg>
              Download All Reports
            </a>
          )}
          <Link
            to="/"
            className="
              inline-flex items-center gap-2 px-4 py-2.5 rounded-xl
              bg-accent text-white text-sm font-medium
              hover:bg-accent-deep shadow-sm hover:shadow-md
              transition-all duration-200 no-underline
            "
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
              transition-all duration-200
              ${
                filter === f.value
                  ? "bg-accent-light text-accent"
                  : "text-ink-muted hover:text-ink hover:bg-paper-warm"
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
              className="rounded-xl bg-cream border border-ink/6 p-5 animate-pulse-soft"
            >
              <div className="h-4 bg-paper-warm rounded w-3/4 mb-3" />
              <div className="h-3 bg-paper-warm rounded w-1/2 mb-4" />
              <div className="h-6 bg-paper-warm rounded-full w-24" />
            </div>
          ))}
        </div>
      ) : error && !data ? (
        <div role="alert" className="text-center py-16">
          <div className="w-12 h-12 rounded-2xl bg-error-light text-error mx-auto mb-4 flex items-center justify-center">
            <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <circle cx="12" cy="12" r="10" />
              <line x1="12" y1="8" x2="12" y2="12" />
              <line x1="12" y1="16" x2="12.01" y2="16" />
            </svg>
          </div>
          <p className="text-sm text-error font-medium">Failed to load jobs</p>
          <p className="text-xs text-ink-muted mt-1">
            {error instanceof Error ? error.message : "Unknown error"}
          </p>
        </div>
      ) : data?.jobs.length === 0 ? (
        <div className="text-center py-20">
          <div className="w-16 h-16 rounded-2xl bg-paper-warm text-ink-muted mx-auto mb-5 flex items-center justify-center">
            <svg aria-hidden="true" width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
              <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
              <polyline points="14 2 14 8 20 8" />
            </svg>
          </div>
          <h2 className="font-display text-lg text-ink mb-1">No documents yet</h2>
          <p className="text-sm text-ink-muted mb-6">
            Upload your first PDF to get started.
          </p>
          <Link
            to="/"
            className="
              inline-flex items-center gap-2 px-5 py-2.5 rounded-xl
              bg-accent text-white text-sm font-medium
              hover:bg-accent-deep transition-colors no-underline
            "
          >
            Upload a PDF
          </Link>
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4 stagger">
          {data?.jobs.map((job) => (
            <JobCard
              key={job.id}
              job={job}
              onDeleted={() => handleDeleted(job)}
              linkRef={(node) => {
                if (node) links.current.set(job.id, node);
                return () => { links.current.delete(job.id); };
              }}
            />
          ))}
        </div>
      )}
    </div>
  );
}
