import { apiUrl } from "../api/client";
import type { ReviewTask } from "../types";

function metadataPageList(task: ReviewTask, key: string): number[] {
  const value = task.metadata?.[key];
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) => (typeof item === "number" ? item : Number(item)))
    .filter((item) => Number.isFinite(item) && item > 0);
}

function pagesFromEntries(task: ReviewTask, key: string): number[] {
  const value = task.metadata?.[key];
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .filter((item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item))
    .map((item) => item.page)
    .filter((item): item is number => typeof item === "number" && Number.isFinite(item) && item > 0);
}

export function previewHighlights(task: ReviewTask, page: number): number[][] {
  const pages = task.metadata?.preview_highlights;
  if (!pages || typeof pages !== "object" || Array.isArray(pages)) return [];
  const boxes = (pages as Record<string, unknown>)[page];
  return Array.isArray(boxes) ? boxes.filter((box): box is number[] =>
    Array.isArray(box) && box.length === 4 && box.every(n => typeof n === "number" && Number.isFinite(n) && n >= 0 && n <= 1)
  ) : [];
}

export function pagePreviewUrl(jobId: string, pageNumber: number): string {
  return apiUrl(`/jobs/${jobId}/pages/${pageNumber}/preview`);
}

export function previewPagesForTask(task: ReviewTask): number[] {
  const pages = new Set<number>();

  for (const page of metadataPageList(task, "pages_to_check")) {
    if (page > 0) {
      pages.add(page);
    }
  }

  for (const key of ["poor_links", "broken_links", "table_review_targets", "targets", "field_review_targets"]) {
    for (const page of pagesFromEntries(task, key)) {
      if (page > 0) {
        pages.add(page);
      }
    }
  }

  return Array.from(pages).sort((a, b) => a - b).slice(0, 3);
}

/** Two of the checks describe how they work. For those the page says what to do. */
export function taskDetail(task: ReviewTask): string {
  if (task.metadata.grounded_text_candidate) return "Compare these words with the page.";
  if (task.task_type === "reading_order" && !task.blocking) return "The reading order may differ from the page. Listen to a page or two to check.";
  return task.detail;
}

/** Words in the PDF that look unlike what is printed on the page. */
export function suspiciousWords(task: ReviewTask): { page: number; stored: string; printed: string }[] {
  const blocks = task.metadata.flagged_blocks;
  if (!Array.isArray(blocks)) return [];
  return blocks.flatMap(({ page, native_text_candidate: stored, ocr_text_candidate: printed }: Record<string, unknown>) =>
    typeof page === "number" && typeof stored === "string" && typeof printed === "string" ? [{ page, stored, printed }] : []);
}
