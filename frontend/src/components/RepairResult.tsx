import { repairSummary } from "../state/jobView";
import type { Job, RepairCheck } from "../types";
import { countOf } from "../utils/format";
import JobDownload from "./JobDownload";

/** What the check found in a copy the person fixed themselves. */
export default function RepairResult({ job, repair }: { job: Job; repair: RepairCheck }) {
  return (
    <section className={`card mb-6 p-5 ${repair.compliant ? "border-success/40 bg-success-light" : "border-warning/40 bg-warning-light"}`}>
      <h2 className="text-lg mb-1">Your repaired copy</h2>
      <p className="text-sm text-ink">
        {repairSummary(repair)} It has {countOf(repair.page_count, "page")}.
        {!repair.compliant && " The details list what is left to fix."}
        {" "}What is below is the app's own version, which hasn't changed.
      </p>
      <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2">
        <JobDownload job={job} file="repair" />
        <JobDownload job={job} file="findings" />
      </div>
    </section>
  );
}
