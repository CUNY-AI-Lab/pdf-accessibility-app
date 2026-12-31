import type { PipelineStep, StepName } from "../types";

/** What the app does with a PDF, in order, in the words the pages use for it. */
export const PIPELINE_STEPS: { name: StepName; label: string; description: string; icon: string }[] = [
  {
    name: "classify",
    label: "Look at the file",
    description: "Whether it is a scan, and its language",
    icon: "M9 5H7a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2M9 5a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2M9 5h6",
  },
  {
    name: "ocr",
    label: "Read scanned text",
    description: "Only on pages that are scans",
    icon: "M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8zM12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  },
  {
    name: "structure",
    label: "Find headings and tables",
    description: "Also lists, images and the reading order",
    icon: "M3 3h18v18H3zM3 9h18M3 15h18M9 3v18",
  },
  {
    name: "alt_text",
    label: "Fix each page",
    description: "AI checks every page and describes its images",
    icon: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6M8 13h8M8 17h5",
  },
  {
    name: "tagging",
    label: "Write the changes",
    description: "The tags that screen readers go by",
    icon: "M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82zM7 7h.01",
  },
  {
    name: "validation",
    label: "Check the rules",
    description: "The PDF/UA accessibility standard",
    icon: "M9 12l2 2 4-4m6 2a9 9 0 1 1-18 0 9 9 0 0 1 18 0z",
  },
  {
    name: "fidelity",
    label: "Compare with the original",
    description: "That no words were lost or put out of order",
    icon: "M4 6h16M4 12h10M4 18h7",
  },
];

export type DisplayPipelineStep = Omit<PipelineStep, "step_name"> & { step_name: StepName };

/**
 * What the models charged for a PDF, in dollars, or null when no step gives a
 * cost. A step's `*llm_usage` results already sum their parts.
 */
export function modelCost(steps?: PipelineStep[]): number | null {
  let total = 0;
  for (const step of steps ?? []) {
    if (!step.result || typeof step.result !== "object") continue;
    for (const [key, usage] of Object.entries(step.result as Record<string, unknown>)) {
      if (!key.endsWith("llm_usage") || !usage || typeof usage !== "object") continue;
      const cost = (usage as Record<string, unknown>).cost_usd;
      if (typeof cost === "number" && Number.isFinite(cost)) total += cost;
    }
  }
  return total > 0 ? total : null;
}

export type Protection = "signature" | "restrictions";

/** What the uploaded file was protected with that the result is not. */
export function removedProtection(steps?: PipelineStep[]): Protection[] {
  const removed = steps?.find((step) => step.step_name === "classify")?.result?.removed_protection;
  if (!Array.isArray(removed)) return [];
  return removed.filter((one): one is Protection => one === "signature" || one === "restrictions");
}

/** Every pipeline step in order, pending until the job reports it. */
export function pipelineSteps(steps?: PipelineStep[]): DisplayPipelineStep[] {
  const reported = new Map((steps ?? []).map((step) => [step.step_name, step]));
  return PIPELINE_STEPS.map(({ name }) => {
    const step = reported.get(name);
    return step ? { ...step, step_name: name } : { step_name: name, status: "pending" };
  });
}
