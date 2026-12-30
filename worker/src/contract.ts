/**
 * Everything that crosses the Worker's boundaries, as parsers: the runner's
 * requests, the views it renders (v1's Pydantic responses), and people's
 * review requests. Field lists follow backend/app/schemas.py.
 */
import { z } from "zod";

export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };

export const jsonValue: z.ZodType<JsonValue> = z.lazy(() =>
  z.union([z.string(), z.number(), z.boolean(), z.null(), z.array(jsonValue), z.record(z.string(), jsonValue)]),
);
const jsonRecord = z.record(z.string(), jsonValue);

/**
 * The two ways the runner can work on a PDF. In `model_led` a vision model
 * fixes each page with tools and checks how it reads. Counterpart:
 * backend/app/runner/client.py.
 */
export const PIPELINES = ["standard", "model_led"] as const;
export const pipelineSchema = z.enum(PIPELINES);
export type Pipeline = z.infer<typeof pipelineSchema>;

export const PIPELINE_STEPS = ["classify", "ocr", "structure", "alt_text", "tagging", "validation", "fidelity"];
export const RERUN_STEPS = ["tagging", "validation", "fidelity"];
export const OUTPUT_READY_STATUSES = ["complete", "manual_remediation"];
// Optional revision output; older runners omit it. Counterpart: backend/app/runner/views.py.
export const DOCUMENT_HTML_FILE = "document.html";
export const ACTIVE_STATUSES = ["queued", "processing"];
export const jobStatusSchema = z.enum(["queued", "processing", "complete", "manual_remediation", "failed"]);
export const terminalJobStatusSchema = z.enum(["complete", "manual_remediation", "failed"]);

export const stepSchema = z.object({
  step_name: z.string(),
  status: z.string(),
  started_at: z.string().nullable(),
  completed_at: z.string().nullable(),
  error: z.string().nullable(),
  result: jsonRecord.nullable(),
});
export type Step = z.infer<typeof stepSchema>;
export const stepsSchema = z.array(stepSchema);

/** The runner's rendering of v1's JobResponse; the Worker owns the other fields. */
export const jobViewSchema = z.object({
  status: jobStatusSchema,
  classification: z.string().nullable(),
  ocr_language: z.string().nullable(),
  page_count: z.number().int().nullable(),
  error: z.string().nullable(),
  validation_compliant: z.boolean().nullable(),
  steps: stepsSchema,
});
export type JobView = z.infer<typeof jobViewSchema>;

export const claimRequestSchema = z.object({
  runner: z.string().min(1).max(200),
  review_actions: z.array(z.string().max(32)).max(16).optional(),
});

export const progressEventSchema = z.object({
  step: z.string().optional(),
  status: z.string().optional(),
  result: jsonRecord.optional(),
  message: z.string().optional(),
});
export type ProgressEvent = z.infer<typeof progressEventSchema>;

/**
 * Why a task or a step failed (backend pipeline/step_work.describe_failure):
 * the kind of error, what caused it, and the calls that led to it. It goes to the log, so
 * anything that could be a sentence, and so quote a document, does not fit.
 */
export const failureDetailSchema = z.object({
  reason: z.string().regex(/^[\w.:<-]{1,200}$/),
  where: z.string().regex(/^[\w.:> ]{0,1000}$/),
});
export type FailureDetail = z.infer<typeof failureDetailSchema>;
/** A detail that does not fit must not keep the failure itself from being recorded. */
const reportedFailure = failureDetailSchema.nullish().catch(null);

export const completeRequestSchema = z.union([
  z.object({ review_refused: z.string().max(2000), overrides_version: z.number().int().min(0) }),
  z.object({
    job: jobViewSchema.extend({ status: terminalJobStatusSchema }),
    figures: z.array(z.number().int().min(0)),
    previews: z.array(z.number().int().min(1)),
    files: z.array(z.string()),
    has_state: z.boolean(),
    review_restored: z.literal(true).optional(),
    /** With review_restored: why the change failed, and its steps. `job` has the result it left alone. */
    failure: reportedFailure,
    failed_steps: stepsSchema.nullish(),
    overrides_version: z.number().int().min(0),
  }),
]);
export type CompleteRequest = z.infer<typeof completeRequestSchema>;

export const failRequestSchema = z.object({ error: z.string().min(1).max(2000), failure: reportedFailure });

export const overridesSchema = z.object({
  changes: z.record(z.string(), z.literal("kept")),
  tasks: z.record(z.string(), z.enum(["resolved", "pending_review"])),
});
export type Overrides = z.infer<typeof overridesSchema>;

export const appliedChangeSchema = z.object({
  id: z.number().int(),
  change_type: z.string(),
  title: z.string(),
  detail: z.string(),
  importance: z.string(),
  review_status: z.string(),
  reviewable: z.boolean(),
  metadata: jsonRecord,
  before: jsonRecord,
  after: jsonRecord,
});
export type AppliedChange = z.infer<typeof appliedChangeSchema>;
export const appliedChangesSchema = z.array(appliedChangeSchema);

export const reviewTaskSchema = z.object({
  id: z.number().int(),
  task_type: z.string(),
  title: z.string(),
  detail: z.string(),
  severity: z.string(),
  blocking: z.boolean(),
  status: z.string(),
  source: z.string(),
  metadata: jsonRecord,
});
export type ReviewTask = z.infer<typeof reviewTaskSchema>;
export const reviewTasksSchema = z.array(reviewTaskSchema);

export const batchPartsSchema = z.object({
  styles: z.string(),
  header: z.string(),
  footer: z.string(),
  row: z.string(),
  section: z.string(),
});
export type BatchParts = z.infer<typeof batchPartsSchema>;

export const reviseRequestSchema = z.object({ feedback: z.string().max(4000).nullable().optional() }).nullable();
export const editRequestSchema = z.object({ text: z.string().max(4000) });

export const batchEditSchema = z.object({
  type: z.literal("batch_edit"),
  updated_at: z.string().datetime(),
  edits: z.array(z.object({ change_id: z.number().int().positive(), text: z.string().trim().min(1).max(4000) })).min(1).max(256),
});
export const reviewActionSchema = z.union([batchEditSchema, z.object({ type: z.literal("check_repair"), upload_id: z.string().uuid(), updated_at: z.string().datetime() }), z.object({
  type: z.enum(["undo", "revise", "edit"]),
  change_id: z.number().int().min(1),
  feedback: z.string().optional(),
  text: z.string().optional(),
})]);
export type ReviewAction = z.infer<typeof reviewActionSchema>;

/** Files a runner may write for a revision. */
export function isRunnerFileName(name: string): boolean {
  return name === DOCUMENT_HTML_FILE || name === "repair.pdf" || name === "repair-check.json" || /^(?:views\/(?:review-tasks|applied-changes|figure-changes|report|batch-parts)\.json|report\.html|output\.pdf|state\.tar\.gz|figures\/\d{1,4}|previews\/\d{1,4})$/.test(
    name,
  );
}
