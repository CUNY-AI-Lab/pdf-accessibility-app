import type { ValidationChange, ValidationReport as ValidationReportType } from "../types";
import { countOf, pluralize } from "../utils/format";
import { asBool, asNumber, asString } from "../utils/typeGuards";
import { CheckIcon, WarningIcon } from "./Icons";

interface ValidationReportProps {
  report: ValidationReportType;
}

function statusLabel(status: ValidationChange["remediation_status"]): string {
  if (status === "auto_remediated") return "Fixed automatically";
  if (status === "manual_remediated") return "Fixed by hand";
  return "Needs fixes";
}

function statusTone(status: ValidationChange["remediation_status"]): string {
  if (status === "auto_remediated") return "bg-success-light text-success";
  if (status === "manual_remediated") return "bg-accent-light text-accent-deep";
  return "bg-warning-light text-warning";
}

/** The figures behind a check. What is nested deeper has no short form. */
function plainMetrics(metrics: unknown): string {
  const plain = (value: unknown): boolean => value !== null && (Array.isArray(value) ? value.length > 0 && value.every(plain) : typeof value !== "object");
  return Object.entries(metrics && typeof metrics === "object" ? metrics : {})
    .filter(([, value]) => plain(value))
    .map(([key, value]) => `${key}=${Array.isArray(value) ? value.join(", ") : String(value)}`)
    .join(" | ");
}

export default function ValidationReport({ report }: ValidationReportProps) {
  const remediation =
    report.remediation && typeof report.remediation === "object"
      ? (report.remediation as Record<string, unknown>)
      : {};
  const fidelity =
    report.fidelity && typeof report.fidelity === "object"
      ? (report.fidelity as Record<string, unknown>)
      : {};
  const fontRemediation =
    remediation.font_remediation && typeof remediation.font_remediation === "object"
      ? (remediation.font_remediation as Record<string, unknown>)
      : {};
  const fidelitySummary =
    fidelity.summary && typeof fidelity.summary === "object"
      ? (fidelity.summary as Record<string, unknown>)
      : {};
  const fidelityChecks = Array.isArray(fidelity.checks)
    ? (fidelity.checks as Array<Record<string, unknown>>)
    : [];
  const fidelityPassed = asBool(fidelity.passed);
  const blockingTasks = asNumber(fidelitySummary.blocking_tasks);
  const advisoryTasks = asNumber(fidelitySummary.advisory_tasks);

  // Rule-level issue counts (distinct accessibility problems), not raw
  // occurrence sums. veraPDF's per-rule counts can reach the thousands and
  // are not meaningful to users as a single number.
  const baselineIssues = asNumber(remediation.baseline_error_rules);
  const postIssues = asNumber(remediation.post_error_rules);
  const autoFixedIssues = asNumber(remediation.auto_remediated_errors);
  const autoRemediated = asNumber(remediation.auto_remediated);
  const needsRemediation = asNumber(remediation.needs_remediation);
  const issuesReduced =
    baselineIssues !== null && postIssues !== null ? baselineIssues - postIssues : null;
  const fontAttempted = asBool(fontRemediation.attempted);
  const fontApplied = asBool(fontRemediation.applied);
  const selectedLane = asString(fontRemediation.selected_lane);
  const lanesPlanned = Array.isArray(fontRemediation.lanes_planned)
    ? fontRemediation.lanes_planned.length
    : 0;
  const laneResults = Array.isArray(fontRemediation.lane_results)
    ? fontRemediation.lane_results.length
    : 0;
  const changes = [...(report.changes ?? [])].sort((a, b) => {
    const order = {
      needs_remediation: 0,
      manual_remediated: 1,
      auto_remediated: 2,
    };
    return order[a.remediation_status] - order[b.remediation_status];
  });

  return (
    <div className="space-y-4">
      {/* Summary card */}
      <div
        className={`
          card p-5
          ${
            report.compliant
              ? "border-success/40 bg-success-light"
              : "border-warning/40 bg-warning-light"
          }
        `}
      >
        <div className="flex items-center gap-3">
          {report.compliant ? (
            <div className="size-9 rounded-full bg-success text-white flex items-center justify-center">
              <CheckIcon size={20} />
            </div>
          ) : (
            <div className="size-9 rounded-full bg-warning text-white flex items-center justify-center">
              <WarningIcon size={20} />
            </div>
          )}
          <div>
            <h3 className="text-lg font-semibold">
              {report.compliant
                ? "Meets PDF/UA"
                : "Issues found"}
            </h3>
            <p className="text-sm text-ink-muted">
              {report.violations.length === 0
                ? "Every check passed."
                : `${countOf(report.violations.length, "issue")} left to fix.`}
            </p>
          </div>
        </div>
      </div>

      {(baselineIssues !== null || postIssues !== null) && (
        <div className="card p-4">
          <h4 className="text-sm font-semibold text-ink mb-3">
            Before and after
          </h4>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-sm">
            <div className="rounded-lg bg-tint px-3 py-2">
              <p className="text-ink-muted text-xs">Before</p>
              <p className="text-ink mt-0.5">
                {baselineIssues ?? "n/a"} {pluralize(baselineIssues ?? 0, "issue")}
              </p>
            </div>
            <div className="rounded-lg bg-tint px-3 py-2">
              <p className="text-ink-muted text-xs">After</p>
              <p className="text-ink mt-0.5">
                {postIssues ?? "n/a"} {pluralize(postIssues ?? 0, "issue")}
              </p>
            </div>
            <div className="rounded-lg bg-tint px-3 py-2">
              <p className="text-ink-muted text-xs">Difference</p>
              <p className="text-ink mt-0.5">
                {autoFixedIssues !== null
                  ? `${autoFixedIssues} fixed automatically`
                  : issuesReduced !== null
                    ? `${issuesReduced >= 0 ? "+" : ""}${issuesReduced} ${pluralize(Math.abs(issuesReduced), "issue")} reduced`
                    : "n/a"}
              </p>
              {(autoRemediated !== null || needsRemediation !== null) && (
                <p className="text-xs text-ink-muted mt-0.5">
                  auto: {autoRemediated ?? "n/a"} | remaining: {needsRemediation ?? "n/a"}
                </p>
              )}
              {fontAttempted && (
                <p className="text-xs text-ink-muted mt-0.5">
                  font lanes:{" "}
                  {fontApplied
                    ? `applied${selectedLane ? ` (${selectedLane})` : ""}`
                    : "attempted (not applied)"}
                  {lanesPlanned > 0 ? ` | planned: ${lanesPlanned}` : ""}
                  {laneResults > 0 ? ` | attempts: ${laneResults}` : ""}
                </p>
              )}
            </div>
          </div>
        </div>
      )}

      {(fidelityPassed !== null || fidelityChecks.length > 0) && (
        <div className="card p-4">
          <h4 className="text-sm font-semibold text-ink mb-3">
            Comparison with the original
          </h4>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-sm">
            <div className="rounded-lg bg-tint px-3 py-2">
              <p className="text-ink-muted text-xs">Status</p>
              <p className="text-ink mt-0.5">
                {fidelityPassed === null
                  ? "n/a"
                  : fidelityPassed
                    ? "Passed"
                    : "Needs fixes"}
              </p>
            </div>
            <div className="rounded-lg bg-tint px-3 py-2">
              <p className="text-ink-muted text-xs">Must be fixed</p>
              <p className="text-ink mt-0.5">{blockingTasks ?? "n/a"}</p>
            </div>
            <div className="rounded-lg bg-tint px-3 py-2">
              <p className="text-ink-muted text-xs">Suggestions</p>
              <p className="text-ink mt-0.5">{advisoryTasks ?? "n/a"}</p>
            </div>
          </div>
          {fidelityChecks.length > 0 && (
            <div className="mt-4 space-y-2">
              {fidelityChecks.map((check, index) => {
                const status = asString(check.status) ?? "skip";
                const message = asString(check.message) ?? "No detail available.";
                const label = asString(check.check) ?? `check-${index}`;
                const metrics = plainMetrics(check.metrics);
                return (
                  <div
                    key={`${label}-${index}`}
                    className="rounded-lg bg-tint px-3 py-2"
                  >
                    <div className="flex items-center gap-2 justify-between">
                      <p className="text-sm text-ink capitalize">
                        {label.replaceAll("_", " ")}
                      </p>
                      <span
                        className={`
                          text-xs px-2 py-1 rounded-full
                          ${
                            status === "pass"
                              ? "bg-success-light text-success"
                              : status === "fail"
                                ? "bg-error-light text-error"
                                : status === "warning"
                                  ? "bg-warning-light text-warning"
                                  : "bg-tint text-ink-muted"
                          }
                        `}
                      >
                        {status}
                      </span>
                    </div>
                    <p className="text-xs text-ink-muted mt-1">{message}</p>
                    {metrics && <p className="text-xs text-ink-muted mt-1 font-mono wrap-anywhere">{metrics}</p>}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {changes.length > 0 && (
        <div className="card overflow-hidden">
          <div className="px-4 py-3 border-b border-line bg-tint">
            <h4 className="text-sm font-semibold text-ink">
              What happened to each issue
            </h4>
          </div>
          <div className="divide-y divide-ink/5">
            {changes.map((c, i) => (
              <div key={`${c.rule_id}-${i}`} className="px-4 py-3">
                <div className="flex items-start gap-2 justify-between">
                  <div className="min-w-0">
                    <p className="text-sm text-ink">{c.description}</p>
                    {c.fix_hint && (
                      <p className="text-xs text-ink-muted mt-1">
                        Suggested fix: {c.fix_hint}
                      </p>
                    )}
                  </div>
                  <span className={`shrink-0 text-xs px-2 py-1 rounded-full ${statusTone(c.remediation_status)}`}>
                    {statusLabel(c.remediation_status)}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mt-1">
                  <span className="text-xs font-mono text-ink-muted">
                    {c.rule_id}
                  </span>
                  {c.category && (
                    <span className="text-xs text-ink-muted capitalize">
                      {c.category}
                    </span>
                  )}
                  <span className="text-xs text-ink-muted">
                    {c.baseline_count} &rarr; {c.post_count}
                  </span>
                  {c.location && (
                    <span className="text-xs text-ink-muted wrap-anywhere">
                      {c.location}
                    </span>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Violations list */}
      {report.violations.length > 0 && (
        <div className="card overflow-hidden">
          <div className="px-4 py-3 border-b border-line bg-tint">
            <h4 className="text-sm font-semibold text-ink">
              Issues left
            </h4>
          </div>
          <div className="divide-y divide-ink/5">
            {report.violations.map((v, i) => (
              <div key={i} className="px-4 py-3 flex items-start gap-3">
                <span
                  className={`
                    mt-0.5 w-5 h-5 rounded flex items-center justify-center text-[10px] font-bold shrink-0
                    ${v.severity === "error" ? "bg-error-light text-error" : "bg-warning-light text-warning"}
                  `}
                >
                  {v.severity === "error" ? "!" : "?"}
                </span>
                <div className="min-w-0 flex-1">
                  <p className="text-sm text-ink">{v.description}</p>
                  {v.fix_hint && (
                    <p className="text-xs text-ink-muted mt-1">
                      Suggested fix: {v.fix_hint}
                    </p>
                  )}
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mt-1">
                    <span className="text-xs font-mono text-ink-muted">
                      {v.rule_id}
                    </span>
                    {v.category && (
                      <span className="text-xs text-ink-muted capitalize">
                        {v.category}
                      </span>
                    )}
                    {v.remediation_status && (
                      <span className={`text-xs px-1.5 py-0.5 rounded ${statusTone(v.remediation_status)}`}>
                        {statusLabel(v.remediation_status)}
                      </span>
                    )}
                    {v.count > 1 && (
                      <span className="text-xs text-ink-muted">
                        {countOf(v.count, "time")}
                      </span>
                    )}
                    {v.location && (
                      <span className="text-xs text-ink-muted wrap-anywhere">
                        {v.location}
                      </span>
                    )}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
