import type { PipelineStep, StepName } from "../types";

const STEP_ORDER: StepName[] = [
  "classify",
  "ocr",
  "structure",
  "alt_text",
  "tagging",
  "validation",
  "fidelity",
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
  return STEP_ORDER.map(
    (step_name) => {
      const step = reported.get(step_name);
      return step ? { ...step, step_name } : { step_name, status: "pending" };
    },
  );
}
