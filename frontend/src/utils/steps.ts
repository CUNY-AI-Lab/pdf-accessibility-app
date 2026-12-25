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
