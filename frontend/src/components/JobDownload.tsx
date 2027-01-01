import { useQueryClient } from "@tanstack/react-query";
import { jobQuery } from "../api/jobs";
import { outputReady } from "../state/jobView";
import type { Job } from "../types";
import DownloadLink from "./DownloadLink";
import { DownloadIcon } from "./Icons";

type JobFile = "pdf" | "html" | "report" | "repair" | "findings";

const FILES: Record<JobFile, { path: string; name: (stem: string) => string; there: (job: Job) => boolean }> = {
  pdf: { path: "", name: (stem) => `accessible_${stem}.pdf`, there: outputReady },
  html: { path: "/document.html", name: (stem) => `accessible_${stem}.html`, there: (job) => job.has_html === true },
  report: { path: "/report.html", name: (stem) => `report_${stem}.html`, there: outputReady },
  repair: { path: "/repair.pdf", name: (stem) => `repaired_${stem}.pdf`, there: (job) => job.has_repair_check === true },
  findings: { path: "/repair-check.json", name: (stem) => `repair_check_${stem}.json`, there: (job) => job.has_repair_check === true },
};

/** A link to one of the files made from a PDF. */
export default function JobDownload({ job, file }: { job: Job; file: JobFile }) {
  const client = useQueryClient();
  const { path, name, there } = FILES[file];
  const labels: Record<JobFile, string> = {
    pdf: job.status === "complete" ? "Download accessible PDF" : "Download PDF so far",
    html: "Accessible HTML",
    report: "Download report",
    repair: "Download the checked PDF",
    findings: "Download the details",
  };
  return (
    <DownloadLink
      path={`/jobs/${job.id}/download${path}`}
      name={name(job.original_filename.replace(/\.pdf$/i, ""))}
      ready={async () => there(await client.fetchQuery({ ...jobQuery(job.id), retry: false }))}
      className={file !== "pdf" ? "link" : job.status === "complete" ? "btn btn-primary" : "btn btn-secondary"}
    >
      {file === "pdf" && <DownloadIcon size={16} />}
      {labels[file]}
    </DownloadLink>
  );
}
