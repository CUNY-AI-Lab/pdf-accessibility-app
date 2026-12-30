import { apiUrl } from "../api/client";

interface DownloadButtonProps {
  jobId: string;
  filename: string;
  type?: "pdf" | "report" | "html";
}

export default function DownloadButton({
  jobId,
  filename,
  type = "pdf",
}: DownloadButtonProps) {
  const stem = filename.replace(/\.pdf$/i, "");
  if (type === "html") {
    return (
      <a
        href={apiUrl(`/jobs/${jobId}/download/document.html`)}
        download={`accessible_${stem}.html`}
        className="link"
      >
        Accessible HTML
      </a>
    );
  }
  const href =
    type === "pdf"
      ? apiUrl(`/jobs/${jobId}/download`)
      : apiUrl(`/jobs/${jobId}/download/report.html`);

  const label = type === "pdf" ? "Download Accessible PDF" : "Download Report";

  return (
    <a
      href={href}
      download={type === "pdf" ? `accessible_${filename}` : `report_${stem}.html`}
      className="btn btn-primary"
    >
      <svg aria-hidden="true"
        width="16"
        height="16"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
        <polyline points="7 10 12 15 17 10" />
        <line x1="12" y1="15" x2="12" y2="3" />
      </svg>
      {label}
    </a>
  );
}
