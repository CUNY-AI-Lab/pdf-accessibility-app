import type { ReviewTask } from "../types";
import { pagePreviewUrl, previewHighlights, previewPagesForTask } from "../pages/reviewHelpers";
import { pluralize } from "../utils/format";
import PreviewImage from "./PreviewImage";

interface ReviewTaskCardProps {
  jobId: string;
  task: ReviewTask;
}

function metadataNumber(task: ReviewTask, key: string): number {
  const value = task.metadata?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function metadataPages(task: ReviewTask): number[] {
  const value = task.metadata?.pages_to_check;
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) => (typeof item === "number" ? item : Number(item)))
    .filter((item) => Number.isFinite(item) && item > 0);
}

function followUpNotes(task: ReviewTask): string[] {
  if (task.task_type === "annotation_description") {
    const poorLinks = Array.isArray(task.metadata?.poor_links) ? task.metadata.poor_links.length : 0;
    const brokenLinks = Array.isArray(task.metadata?.broken_links) ? task.metadata.broken_links.length : 0;
    return [
      poorLinks > 0
        ? `${poorLinks} ${pluralize(poorLinks, "link")} ${pluralize(poorLinks, "uses", "use")} words that don't say where it goes.`
        : "",
      brokenLinks > 0
        ? `${brokenLinks} internal ${pluralize(brokenLinks, "link")} ${pluralize(brokenLinks, "is", "are")} broken.`
        : "",
    ].filter((item) => item.length > 0);
  }

  if (task.task_type === "alt_text") {
    const machineOnlyAlt = metadataNumber(task, "machine_only_alt");
    const captionBackedAlt = metadataNumber(task, "caption_backed_alt");
    return [
      machineOnlyAlt > 0
        ? `${machineOnlyAlt} image ${pluralize(machineOnlyAlt, "description")} written by AI ${pluralize(machineOnlyAlt, "has", "have")} not been looked over by a person.`
        : "",
      captionBackedAlt > 0
        ? `${captionBackedAlt} image ${pluralize(captionBackedAlt, "description")} ${pluralize(captionBackedAlt, "matches", "match")} the caption on the page.`
        : "",
    ].filter((item) => item.length > 0);
  }

  return [];
}

export default function ReviewTaskCard({ jobId, task }: ReviewTaskCardProps) {
  const previewPages = previewPagesForTask(task);
  const pagesToCheck = metadataPages(task);
  const notes = followUpNotes(task);

  return (
    <div className="card p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 basis-48 wrap-anywhere">
          <h3 className="text-lg">{task.title}</h3>
          <p className="mt-1 text-sm text-ink">{task.detail}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 shrink-0">
          <span className="rounded-full bg-accent-light px-2 py-1 text-xs font-medium text-accent-deep">
            Optional
          </span>
          <span className="rounded-full bg-tint px-2 py-1 text-xs text-ink-muted">
            {task.source === "validation" ? "Rules" : "Content"}
          </span>
        </div>
      </div>

      {previewPages.length > 0 && (
        <div className="mt-4">
          {previewPages.map((page) => {
            const previewUrl = pagePreviewUrl(jobId, page);
            return (
              <PreviewImage
                key={`${task.id}-preview-${page}`}
                src={previewUrl}
                href={previewUrl}
                highlights={previewHighlights(task, page)}
                alt={`Preview of page ${page}`}
                title={`Page ${page}`}
              />
            );
          })}
        </div>
      )}

      {(pagesToCheck.length > 0 || notes.length > 0) && (
        <div className="mt-4 rounded-lg border border-line bg-page px-3 py-3">
          {pagesToCheck.length > 0 && (
            <p className="text-xs font-medium text-ink-muted">
              Pages to check: {pagesToCheck.join(", ")}
            </p>
          )}
          {notes.length > 0 && (
            <div className="mt-3 space-y-2">
              {notes.map((note) => (
                <p key={note} className="text-sm text-ink">
                  {note}
                </p>
              ))}
            </div>
          )}
        </div>
      )}

    </div>
  );
}
