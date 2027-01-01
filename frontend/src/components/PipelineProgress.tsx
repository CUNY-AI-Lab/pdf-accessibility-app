import { PIPELINE_STEPS, type DisplayPipelineStep } from "../utils/steps";
import { CheckIcon, XIcon } from "./Icons";

const STEP_WORDS = Object.fromEntries(PIPELINE_STEPS.map((step) => [step.name, step]));

/** A skipped step shows its status, so it needs no hidden text. */
const STATUS_TEXT: Record<string, string> = {
  complete: "Done",
  running: "In progress",
  failed: "Failed",
  pending: "Not started",
};

interface PipelineProgressProps {
  steps: DisplayPipelineStep[];
}

export default function PipelineProgress({ steps }: PipelineProgressProps) {
  return (
    <>
      <p className="sr-only" role="status">{steps.filter(step => step.status === "running" || step.status === "failed").map(step => `${STEP_WORDS[step.step_name].label}: ${STATUS_TEXT[step.status]}`).join(", ")}</p>
      <ol>
      {steps.map((step, i) => {
        const meta = STEP_WORDS[step.step_name];
        const isLast = i === steps.length - 1;

        return (
          <li key={step.step_name} className="flex items-start gap-4">
            {/* Vertical connector + icon */}
            <div className="flex flex-col items-center self-stretch">
              <div
                className={`
                  size-8 rounded-full flex items-center justify-center forced-colors:border
                  transition-colors
                  ${
                    step.status === "complete"
                      ? "bg-success text-white"
                      : step.status === "running"
                        ? "bg-accent text-white animate-pulse forced-colors:border-4"
                        : step.status === "failed"
                          ? "bg-error text-white"
                          : step.status === "skipped"
                            ? "bg-tint text-ink-muted"
                            : "bg-tint text-ink-muted/50 forced-colors:border-dashed"
                  }
                `}
              >
                {step.status === "complete" ? (
                  <CheckIcon size={16} />
                ) : step.status === "failed" ? (
                  <XIcon size={16} />
                ) : step.status === "skipped" ? (
                  <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M5 4h4l5 8-5 8H5l5-8z" />
                    <path d="M13 4h4l5 8-5 8h-4l5-8z" />
                  </svg>
                ) : (
                  <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
                    <path d={meta.icon} />
                  </svg>
                )}
              </div>
              {!isLast && (
                <div
                  className={`
                    w-0.5 flex-1 min-h-3 my-1 rounded-full
                    ${step.status === "complete" ? "bg-success/40" : "bg-line"}
                  `}
                />
              )}
            </div>

            {/* Content */}
            <div className="pt-1 pb-3 min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <p
                  className={`
                    text-sm font-semibold
                    ${
                      step.status === "running"
                        ? "text-accent"
                        : step.status === "complete"
                          ? "text-ink"
                          : step.status === "failed"
                            ? "text-error"
                            : "text-ink-muted"
                    }
                  `}
                >
                  {meta.label}
                </p>
                {STATUS_TEXT[step.status] && <span className="sr-only">{STATUS_TEXT[step.status]}</span>}
                {step.status === "skipped" && (
                  <span className="text-xs text-ink-muted bg-tint px-2 py-0.5 rounded-full">
                    Skipped
                  </span>
                )}
              </div>
              <p className="text-xs text-ink-muted mt-0.5">
                {step.error ||
                  (step.status === "running" &&
                  step.result &&
                  typeof step.result === "object" &&
                  typeof (step.result as Record<string, unknown>).phase_message === "string"
                    ? ((step.result as Record<string, unknown>).phase_message as string)
                    : meta.description)}
              </p>
            </div>
          </li>
        );
      })}
      </ol>
    </>
  );
}
