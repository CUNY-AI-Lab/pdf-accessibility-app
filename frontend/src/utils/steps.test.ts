import { describe, expect, it } from "vitest";
import type { PipelineStep } from "../types";
import { formatCost } from "./format";
import { modelCost, removedProtection } from "./steps";

const step = (step_name: string, result?: Record<string, unknown>): PipelineStep =>
  ({ step_name, status: "complete", result }) as PipelineStep;

describe("modelCost", () => {
  it("adds up what each step's models charged, once", () => {
    const steps = [
      step("classify"),
      step("structure", {
        structure_intelligence_llm_usage: { cost_usd: 0.02 },
        title_intelligence_assist: { llm_usage: { cost_usd: 0.02 } },
      }),
      step("alt_text", { llm_usage: { cost_usd: 1.4 } }),
    ];
    expect(modelCost(steps)).toBeCloseTo(1.42);
  });

  it("is unknown when no step gives a cost", () => {
    expect(modelCost(undefined)).toBeNull();
    expect(modelCost([step("alt_text", { llm_usage: { cost_usd: 0, prompt_tokens: 900 } })])).toBeNull();
  });
});

it("names the protection the first step took off, and nothing from older or unknown results", () => {
  expect(removedProtection([step("classify", { removed_protection: ["signature", "restrictions"] })])).toEqual([
    "signature",
    "restrictions",
  ]);
  expect(removedProtection([step("classify", { removed_protection: ["seal"] })])).toEqual([]);
  expect(removedProtection([step("classify", { type: "digital" })])).toEqual([]);
  expect(removedProtection(undefined)).toEqual([]);
});

it("says a cost to the cent", () => {
  expect(formatCost(1.416)).toBe("about $1.42");
  expect(formatCost(0.004)).toBe("less than $0.01");
});
