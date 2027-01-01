/**
 * JobBoard: every job, its queue position and lease, and the limits across
 * jobs, in one SQLite Durable Object.
 *
 * A job has at most one task at a time: `process` (the whole pipeline),
 * `review` (one review action and a tagging re-run), or `sync` (re-render
 * after keep or resolve). A runner claims a task with an atomic update and
 * holds it with a lease it renews by reporting progress. The lease token is
 * also the credential for that job's model relay; only its hash is stored.
 * The person's Gateway leg is kept only while the job has a task that needs
 * it.
 */
import { DurableObject } from "cloudflare:workers";
import { z } from "zod";
import {
  ACTIVE_STATUSES,
  type CompleteRequest,
  completeRequestSchema,
  type FailureDetail,
  type JobView,
  jobStatusSchema,
  type Overrides,
  OUTPUT_READY_STATUSES,
  overridesSchema,
  PIPELINE_STEPS,
  type ProgressEvent,
  progressEventSchema,
  type ReviewAction,
  reviewActionSchema,
  type Step,
  stepsSchema,
} from "./contract";
import { guardArtifactTransition, guardRetentionTransition, guardUploadTransition } from "./artifacts";
import { CREDENTIAL_LIMITS, credentialEligibility } from "./credential";
import { applyStepProgress, resetSteps, validateSteps, guardStepTransition } from "./steps";
import { isRunnerFileName } from "./contract";
import type { Env } from "./env";
import { type PdfNotice, pdfNoticeSchema, sendNotice } from "./notices";
import { randomToken, sha256Hex } from "./http";
import { type FailureReason, jobFinished, parseReportChecks, parseReviewTasks } from "./outcome";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
export const LIMITS = {
  /** Files one person, and everyone together, may have waiting or being worked on. */
  activePerPerson: 50,
  activeGlobal: 500,
  /**
   * The runners hold six files. A PDF can take an hour or more, so new ones
   * leave a place for review changes, and one person's leave places for
   * everyone else's.
   */
  uploadsAtOnce: 5,
  uploadsPerPerson: 3,
  attempts: 2,
  leaseMs: 3 * MINUTE,
  /** How long models may work on one PDF. After that the runner keeps what is finished. */
  modelsMaxMs: 3 * HOUR,
  /**
   * How long it then has to write, check and send the file. That took just over
   * two minutes at most in 243 jobs, so this only ends a job that is stuck.
   */
  finishMaxMs: HOUR,
  syncMaxMs: 15 * MINUTE,
  ...CREDENTIAL_LIMITS,
  /**
   * How long after its upload a waiting PDF may still start. The bucket deletes
   * every object after four days, and a PDF can take four hours once it starts.
   */
  waitMaxMs: 92 * HOUR,
  /** Kept inside the bucket's own four-day rule (wrangler.jsonc). */
  retentionMs: 48 * HOUR,
  sweepMs: MINUTE,
  /** How many emails one sweep sends. */
  noticesPerSweep: 20,
};

export const MESSAGES = {
  signInEnding:
    "Your sign-in ends before this PDF could finish. Sign in again and upload the PDF again.",
  signInTooShort: "Your sign-in ends too soon for this change to finish. Sign out, sign in again, then make the change.",
  waitedTooLong:
    "Your sign-in ended before this PDF's turn came, and it could not be kept any longer. Upload the PDF again.",
  interrupted: "Processing was interrupted twice. Upload the PDF again.",
  deadline: "Processing took longer than the time limit, so it was stopped.",
  inconsistent: "This PDF's processing record was inconsistent, so it was stopped. Upload the PDF again.",
  reviewNotApplied: "This change could not be applied, so the earlier result was kept. Try the change again.",
  reviewSignInEnding:
    "Your sign-in ended before this change could be applied, so the earlier result was kept. Sign in again and make the change again.",
};

/**
 * The line: every waiting task and its place, 1 being next. Reviews go before
 * whole PDFs. After that people take turns: a person's first waiting task
 * counts as their first turn, or a later one if the runners already hold some
 * of their files, and equal turns go to whoever asked first. So one person's
 * batch never makes someone else wait for all of it. Claims and the places
 * people see both read this.
 *
 * A PDF whose owner's sign-in has run out steps out of the line, so it holds
 * nobody up, and gets its place back when they return (see `renewSignIn`).
 * The one binding is the earliest a sign-in may end for its PDF to start.
 */
const LINE = `line AS (
  SELECT id, owner, ROW_NUMBER() OVER (ORDER BY whole, turn, task_queued_at, id) AS place FROM (
    SELECT id, owner, task_queued_at, task_kind = 'process' AS whole,
      ROW_NUMBER() OVER (PARTITION BY owner ORDER BY task_kind = 'process', task_queued_at, id)
        + (SELECT COUNT(*) FROM jobs AS held WHERE held.task_state = 'claimed' AND held.owner = jobs.owner) AS turn
    FROM jobs WHERE task_state = 'queued' AND (task_kind != 'process' OR gateway_exp >= ?)))`;

/** A signed-in person's Gateway leg, as their latest request brought it. */
export type SignIn = { gatewayJwt: string; gatewayExpiresAt: number };
/** How much longer a new leg must last before it replaces a waiting task's. */
const SIGN_IN_STEP_MS = HOUR;

const jobRowSchema = z.object({
  id: z.string(),
  owner: z.string(),
  original_filename: z.string(),
  file_size_bytes: z.number(),
  // Stored rows parse leniently; transitions are guarded where they are written.
  status: z.string(),
  error: z.string().nullable(),
  notice: z.string().nullable(),
  created_at: z.number(),
  updated_at: z.number(),
  job_json: z.string().nullable(),
  steps_json: z.string(),
  prior_json: z.string().nullable(),
  rev: z.number(),
  files_json: z.string(),
  has_state: z.number(),
  overrides_json: z.string(),
  overrides_version: z.number(),
  synced_version: z.number(),
  task_kind: z.string().nullable(),
  task_state: z.string().nullable(),
  task_action_json: z.string().nullable(),
  task_queued_at: z.number().nullable(),
  pending_review_json: z.string().nullable(),
  attempt: z.number(),
  lease_hash: z.string().nullable(),
  lease_expires: z.number().nullable(),
  deadline: z.number().nullable(),
  next_rev: z.number().nullable(),
  gateway_jwt: z.string().nullable(),
  gateway_exp: z.number().nullable(),
});
type JobRow = z.infer<typeof jobRowSchema>;
/** The columns a job record is made from. */
const recordRowSchema = jobRowSchema.pick({
  id: true,
  owner: true,
  original_filename: true,
  file_size_bytes: true,
  status: true,
  error: true,
  notice: true,
  created_at: true,
  updated_at: true,
  job_json: true,
  steps_json: true,
  rev: true,
  files_json: true,
  overrides_json: true,
  overrides_version: true,
  task_kind: true,
  task_state: true,
  pending_review_json: true,
});
type RecordRow = z.infer<typeof recordRowSchema>;

const priorSchema = z.object({ status: z.string(), steps: stepsSchema });
/**
 * Keep, resolve and reopen, stored as the overrides version each was recorded at. A
 * task's views include every override up to the version it was claimed with;
 * when it completes those give way to the views, and only newer ones stay
 * layered on top.
 */
const storedOverridesSchema = z.object({
  changes: z.record(z.string(), z.number()),
  tasks: z.record(z.string(), z.number()),
  /** Apart from `tasks`, so that an earlier Worker still reads the row. */
  reopened: z.record(z.string(), z.number()).default({}),
});
type StoredOverrides = z.infer<typeof storedOverridesSchema>;
const pendingReviewSchema = z.object({
  action: reviewActionSchema,
  gateway_jwt: z.string(),
  gateway_exp: z.number(),
});
const filesSchema = z.array(z.string());
const jobViewJsonSchema = z.string().transform((raw, ctx) => {
  try {
    return z.record(z.string(), z.union([z.string(), z.number(), z.boolean(), z.null()])).parse(JSON.parse(raw));
  } catch {
    ctx.addIssue({ code: "custom", message: "bad job view" });
    return z.NEVER;
  }
});

/** What the Worker's routes need to answer about one job. */
export interface JobRecord {
  id: string;
  owner: string;
  originalFilename: string;
  fileSizeBytes: number;
  status: string;
  error: string | null;
  notice: string | null;
  createdAt: number;
  updatedAt: number;
  classification: string | null;
  ocrLanguage: string | null;
  pageCount: number | null;
  validationCompliant: boolean | null;
  /** The steps as JSON text: recursive step results do not cross RPC typing. */
  stepsJson: string;
  rev: number;
  files: string[];
  overrides: Overrides;
  /** Someone has kept, resolved or reopened something here. */
  decided: boolean;
  /** A task is queued or running for the job. */
  busy: boolean;
  /** How many tasks go before this waiting PDF; null once its turn has come. */
  ahead: number | null;
  /** Its task waits and no runner is at work, so its turn can't come for now. */
  stalled: boolean;
}

export interface NewJob {
  id: string;
  owner: string;
  originalFilename: string;
  fileSizeBytes: number;
  /** The browser's own count, for the budget warning only. */
  pages?: number | null;
  /** Whether the person asked for an email when it is done. */
  emailWhenDone: boolean;
  gatewayJwt: string;
  gatewayExpiresAt: number;
  now: number;
}

export type Admission = { ok: true } | { ok: false; reason: "per_person" | "global" | "sign_in_ending" | "upload_expired" };

/** The runner's view of a task, in its wire names (backend/app/runner/client.py). */
export type ClaimedTask = {
  job_id: string;
  kind: string;
  lease: string;
  attempt: number;
  deadline: number;
  original_filename: string;
  file_size_bytes: number;
  action: ReviewAction | null;
  overrides: Overrides;
  overrides_version: number;
  attempt_id?: string;
  /**
   * For runner images from before #173, in case one is put back: they had an
   * older way of working too, and fall back to it unless told otherwise.
   */
  pipeline: "model_led";
};

export interface Lease {
  jobId: string;
  kind: string;
  rev: number;
  nextRev: number;
  hasState: boolean;
  repairUpload: string | null;
}

export type QueueResult = { ok: true } | { ok: false; status: number; detail: string };

/** Guards run synchronously with the SQL writes; never await after reading a row. */
const TASK_TRANSITIONS = {
  queue: ["idle", "queued"],
  claim: ["queued"],
  renew: ["claimed"],
  complete: ["claimed"],
  refuse: ["claimed"],
  retry: ["claimed"],
  end: ["queued", "claimed"],
};
type TaskEvent = keyof typeof TASK_TRANSITIONS;

function taskTransitionError(row: JobRow, event: TaskEvent): string | null {
  const state = row.task_state ?? "idle";
  if (event !== "end" && event !== "queue" && !["process", "review", "sync"].includes(row.task_kind ?? "")) return `Illegal task kind: ${row.task_kind}`;
  if (!TASK_TRANSITIONS[event].includes(state)) return `Illegal task transition: ${state} -> ${event}`;
  if (event === "refuse" && row.task_kind !== "review") return "Only a review task may report review_refused";
  if (event === "retry" && row.attempt >= LIMITS.attempts) return "Task retry limit reached";
  if (event === "queue" && row.task_kind !== null && row.task_kind !== "sync") return "Cannot replace an active process or review task";
  return null;
}

function guardTaskTransition(row: JobRow, event: TaskEvent): void {
  const error = taskTransitionError(row, event);
  if (error !== null) throw new Error(error);
}

const JOB_TRANSITIONS = {
  queued: ["processing", "failed"],
  processing: ["queued", "processing", "complete", "manual_remediation", "failed"],
  complete: ["processing", "complete", "manual_remediation", "failed"],
  manual_remediation: ["processing", "complete", "manual_remediation", "failed"],
  failed: ["failed"],
};

function guardJobTransition(row: JobRow, status: string): void {
  // A status outside the vocabulary can only be failed out of, never resumed.
  const current = jobStatusSchema.safeParse(row.status);
  const allowed: readonly string[] = current.success ? JOB_TRANSITIONS[current.data] : ["failed"];
  if (status === row.status && current.success) return;
  if (!jobStatusSchema.safeParse(status).success || !allowed.includes(status)) {
    throw new Error(`Illegal job transition: ${row.status} -> ${status}`);
  }
}

function pendingSteps(): Step[] {
  return PIPELINE_STEPS.map((step_name) => ({
    step_name,
    status: "pending",
    started_at: null,
    completed_at: null,
    error: null,
    result: null,
  }));
}

function parseSteps(raw: string): Step[] {
  return stepsSchema.parse(JSON.parse(raw));
}

/** The steps of a job that is being ended. A record that can't be read must not stop that, so it starts from none done. */
function stepsToEnd(raw: string): Step[] {
  try {
    return parseSteps(raw);
  } catch {
    return pendingSteps();
  }
}

function parseStoredOverrides(raw: string): StoredOverrides {
  return storedOverridesSchema.parse(JSON.parse(raw));
}

function parseOverrides(raw: string): Overrides {
  const stored = parseStoredOverrides(raw);
  return overridesSchema.parse({
    changes: Object.fromEntries(Object.keys(stored.changes).map((id) => [id, "kept"])),
    tasks: Object.fromEntries([
      ...Object.keys(stored.tasks).map((id) => [id, "resolved"]),
      ...Object.keys(stored.reopened).map((id) => [id, "pending_review"]),
    ]),
  });
}

function overridesAfter(stored: StoredOverrides, version: number): StoredOverrides {
  const newer = (entries: { [id: string]: number }) =>
    Object.fromEntries(Object.entries(entries).filter(([, recorded]) => recorded > version));
  return { changes: newer(stored.changes), tasks: newer(stored.tasks), reopened: newer(stored.reopened) };
}

/**
 * When the job last changed, once a task has touched it. A re-render only
 * redraws what a person already decided, so nobody's open drafts go stale.
 */
function changedAt(row: JobRow, now: number): number {
  return row.task_kind === "sync" ? row.updated_at : now;
}

function iso(ms: number): string {
  return new Date(ms).toISOString();
}

function toRecord(row: RecordRow, ahead = new Map<string, number>(), runnerAtWork = true): JobRecord {
  const view = row.job_json === null ? null : jobViewJsonSchema.parse(row.job_json);
  const text = (key: string): string | null => {
    const value = view?.[key];
    return z.string().nullable().catch(null).parse(value ?? null);
  };
  return {
    id: row.id,
    owner: row.owner,
    originalFilename: row.original_filename,
    fileSizeBytes: row.file_size_bytes,
    status: row.status,
    error: row.error,
    notice: row.notice,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    classification: text("classification"),
    ocrLanguage: text("ocr_language"),
    pageCount: z.number().nullable().catch(null).parse(view?.["page_count"] ?? null),
    validationCompliant: z.boolean().nullable().catch(null).parse(view?.["validation_compliant"] ?? null),
    stepsJson: row.steps_json,
    rev: row.rev,
    files: filesSchema.parse(JSON.parse(row.files_json)),
    overrides: parseOverrides(row.overrides_json),
    decided: row.overrides_version > 0,
    busy: row.task_kind !== null || row.pending_review_json !== null,
    ahead: row.status === "queued" ? (ahead.get(row.id) ?? null) : null,
    stalled: !runnerAtWork && row.task_state === "queued" && ACTIVE_STATUSES.includes(row.status),
  };
}

/** Apply one progress event to a job's steps, as v1's _update_step does. */
export function applyProgress(steps: Step[], event: ProgressEvent, now: number): Step[] {
  return applyStepProgress(steps, event, now);
}

function failSteps(steps: Step[], error: string, now: number): Step[] {
  return steps.map((step) =>
    step.status === "pending" || step.status === "running"
      ? (guardStepTransition(step.status, "failed"), { ...step, status: "failed", completed_at: iso(now), error })
      : step,
  );
}

export class JobBoard extends DurableObject<Env> {
  private readonly sql: SqlStorage;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY,
      owner TEXT NOT NULL,
      original_filename TEXT NOT NULL,
      file_size_bytes INTEGER NOT NULL,
      status TEXT NOT NULL,
      error TEXT,
      notice TEXT,
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      job_json TEXT,
      steps_json TEXT NOT NULL,
      prior_json TEXT,
      rev INTEGER NOT NULL DEFAULT 0,
      files_json TEXT NOT NULL DEFAULT '[]',
      has_state INTEGER NOT NULL DEFAULT 0,
      overrides_json TEXT NOT NULL DEFAULT '{"changes":{},"tasks":{}}',
      overrides_version INTEGER NOT NULL DEFAULT 0,
      synced_version INTEGER NOT NULL DEFAULT 0,
      task_kind TEXT,
      task_state TEXT,
      task_action_json TEXT,
      task_queued_at INTEGER,
      pending_review_json TEXT,
      attempt INTEGER NOT NULL DEFAULT 0,
      lease_hash TEXT,
      lease_expires INTEGER,
      deadline INTEGER,
      next_rev INTEGER,
      gateway_jwt TEXT,
      gateway_exp INTEGER
    )`);
    // A lease is the immutable attempt identity already sent by b0d9b79.
    this.sql.exec(`CREATE TABLE IF NOT EXISTS completions (
      job_id TEXT NOT NULL, lease_hash TEXT NOT NULL, result_json TEXT NOT NULL,
      PRIMARY KEY (job_id, lease_hash)
    )`);
    const migratingArtifacts = this.sql.exec("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'artifact_attempts'").toArray().length === 0;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS artifact_attempts (
      job_id TEXT NOT NULL, rev INTEGER NOT NULL, lease_hash TEXT NOT NULL, state TEXT NOT NULL,
      PRIMARY KEY(job_id, rev)
    )`);
    if (migratingArtifacts) {
      // Old Workers reused rev+1. Move their allocation beyond all old revisions,
      // including abandoned revisions no longer named by a job row.
      this.sql.exec("INSERT INTO artifact_attempts SELECT id, MAX(rev, COALESCE(next_rev, 0), ?), 'migration', 'abandoned' FROM jobs", Date.now());
      this.sql.exec("INSERT OR IGNORE INTO artifact_attempts SELECT id, next_rev, lease_hash, 'staging' FROM jobs WHERE task_state = 'claimed' AND next_rev IS NOT NULL AND lease_hash IS NOT NULL");
    }
    this.sql.exec(`CREATE TABLE IF NOT EXISTS cleanup (
      prefix TEXT PRIMARY KEY, state TEXT NOT NULL, not_before INTEGER NOT NULL
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS upload_writes (id TEXT PRIMARY KEY, prefix TEXT NOT NULL)`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS uploads (id TEXT PRIMARY KEY, expires INTEGER NOT NULL, state TEXT NOT NULL)`);
    if (!this.sql.exec("PRAGMA table_info(upload_writes)").toArray().some(column => column["name"] === "expires")) {
      this.sql.exec("ALTER TABLE upload_writes ADD COLUMN expires INTEGER");
      this.sql.exec("UPDATE upload_writes SET expires = ? WHERE id NOT IN (SELECT id FROM uploads)", Date.now() + LIMITS.modelsMaxMs + LIMITS.finishMaxMs);
    }
    if (!this.sql.exec("PRAGMA table_info(uploads)").toArray().some(column => column["name"] === "owner")) this.sql.exec("ALTER TABLE uploads ADD COLUMN owner TEXT");
    if (!this.sql.exec("PRAGMA table_info(jobs)").toArray().some(column => column["name"] === "pages_expected")) this.sql.exec("ALTER TABLE jobs ADD COLUMN pages_expected INTEGER");
    // 'wanted' until the person's email reports this PDF; 'paused' once one said it is on hold.
    if (!this.sql.exec("PRAGMA table_info(jobs)").toArray().some(column => column["name"] === "mail")) this.sql.exec("ALTER TABLE jobs ADD COLUMN mail TEXT");
    // Emails written but not yet accepted by Admission.
    this.sql.exec("CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, notice_json TEXT NOT NULL, next_at INTEGER NOT NULL, expires INTEGER NOT NULL)");
    // One row: when a runner last asked for work, to the minute.
    this.sql.exec("CREATE TABLE IF NOT EXISTS runner_contact (id INTEGER PRIMARY KEY CHECK (id = 1), asked_at INTEGER NOT NULL)");
    this.sql.exec("INSERT OR IGNORE INTO runner_contact VALUES (1, ?)", Date.now());
    this.sql.exec("CREATE INDEX IF NOT EXISTS jobs_owner ON jobs (owner, created_at)");
    this.sql.exec("CREATE INDEX IF NOT EXISTS jobs_queue ON jobs (task_state, task_queued_at)");
  }

  private rows(query: string, ...bindings: (string | number | null)[]): JobRow[] {
    return this.sql
      .exec(query, ...bindings)
      .toArray()
      .map((row) => jobRowSchema.parse(row));
  }

  private row(id: string): JobRow | null {
    return this.rows("SELECT * FROM jobs WHERE id = ?", id)[0] ?? null;
  }

  private owned(owner: string, id: string): JobRow | null {
    const row = this.row(id);
    return row !== null && row.owner === owner ? row : null;
  }

  private async keepSweeping(now: number): Promise<void> {
    const current = await this.ctx.storage.getAlarm();
    if (current === null || current > now + LIMITS.sweepMs) await this.ctx.storage.setAlarm(now + LIMITS.sweepMs);
  }

  /** One person's files, or everyone's. Files out of the line until their owner returns take no one else's room. */
  private activeCount(owner: string | null, now: number): number {
    const placeholders = ACTIVE_STATUSES.map(() => "?").join(", ");
    const query =
      owner === null
        ? `SELECT COUNT(*) AS n FROM jobs WHERE status IN (${placeholders})
             AND NOT (COALESCE(task_state, '') = 'queued' AND task_kind = 'process' AND COALESCE(gateway_exp, 0) < ?)`
        : `SELECT COUNT(*) AS n FROM jobs WHERE status IN (${placeholders}) AND owner = ?`;
    const bindings = [...ACTIVE_STATUSES, owner ?? now + LIMITS.claimMinimumMs];
    return z.object({ n: z.number() }).parse(this.sql.exec(query, ...bindings).one()).n;
  }

  /** Whether a new upload may start: checked before the file is stored and again on create. */
  admit(owner: string, gatewayExpiresAt: number, now: number): Admission {
    if (credentialEligibility("process", "admission", gatewayExpiresAt, now) !== "queue_eligible") return { ok: false, reason: "sign_in_ending" };
    if (this.activeCount(owner, now) >= LIMITS.activePerPerson) return { ok: false, reason: "per_person" };
    if (this.activeCount(null, now) >= LIMITS.activeGlobal) return { ok: false, reason: "global" };
    return { ok: true };
  }

  async createJob(job: NewJob): Promise<{ admission: Admission; record: JobRecord | null }> {
    await this.keepSweeping(job.now);
    const now = Math.max(job.now, Date.now());
    const reservation = this.sql.exec("SELECT expires, state FROM uploads WHERE id = ?", job.id).toArray()[0];
    if (reservation === undefined || z.object({ expires: z.number() }).parse(reservation).expires <= now) {
      return { admission: { ok: false, reason: "upload_expired" }, record: null };
    }
    if (this.sql.exec("SELECT prefix FROM cleanup WHERE prefix = ?", `jobs/${job.id}/`).toArray().length > 0) {
      return { admission: { ok: false, reason: "global" }, record: null };
    }
    const uploadState = z.object({ state: z.string() }).parse(reservation).state;
    guardUploadTransition(uploadState, "admitted");
    const admission = this.admit(job.owner, job.gatewayExpiresAt, now);
    if (!admission.ok) return { admission, record: null };
    this.sql.exec(
      `INSERT INTO jobs (id, owner, original_filename, file_size_bytes, status, created_at, updated_at,
        steps_json, task_kind, task_state, task_queued_at, gateway_jwt, gateway_exp, pages_expected, mail)
       VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, 'process', 'queued', ?, ?, ?, ?, ?)`,
      job.id,
      job.owner,
      job.originalFilename,
      job.fileSizeBytes,
      now,
      now,
      JSON.stringify(pendingSteps()),
      now,
      job.gatewayJwt,
      job.gatewayExpiresAt,
      job.pages ?? null,
      job.emailWhenDone ? "wanted" : null,
    );
    this.sql.exec("UPDATE uploads SET state = 'admitted' WHERE id = ?", job.id);
    this.sql.exec("DELETE FROM uploads WHERE id = ?", job.id);
    this.sql.exec("DELETE FROM upload_writes WHERE id = ?", job.id);
    const row = this.row(job.id);
    return { admission, record: row === null ? null : toRecord(row, this.ahead(job.owner), this.runnerAtWork(now)) };
  }

  /**
   * A person's jobs, for the job list and the batch report. Neither shows step
   * results, which grow with the document, so SQLite leaves them out: a day of
   * uploads with whole results would not fit in one RPC reply (32 MiB).
   */
  listJobs(owner: string, signIn?: SignIn): JobRecord[] {
    if (signIn !== undefined) this.renewSignIn(owner, signIn);
    const ahead = this.ahead(owner);
    const runnerAtWork = this.runnerAtWork(Date.now());
    return this.sql
      .exec(
        `SELECT id, owner, original_filename, file_size_bytes, status, error, notice, created_at, updated_at,
                job_json, rev, files_json, overrides_json, overrides_version, task_kind, task_state, pending_review_json,
                (SELECT json_group_array(json_set(value, '$.result', NULL) ORDER BY key)
                   FROM json_each(jobs.steps_json)) AS steps_json
           FROM jobs WHERE owner = ? ORDER BY created_at DESC`,
        owner,
      )
      .toArray()
      .map((row) => toRecord(recordRowSchema.parse(row), ahead, runnerAtWork));
  }

  getJob(owner: string, id: string, signIn?: SignIn): JobRecord | null {
    if (signIn !== undefined) this.renewSignIn(owner, signIn);
    const row = this.owned(owner, id);
    return row === null ? null : toRecord(row, this.ahead(owner), this.runnerAtWork(Date.now()));
  }

  /** Pages in a person's PDFs that are waiting or being worked on, and so not yet all in their spending. */
  pagesUnderWay(owner: string): number {
    return this.sql.exec<{ pages: number }>(
      `SELECT COALESCE(SUM(pages_expected), 0) AS pages FROM jobs
         WHERE owner = ? AND task_kind = 'process' AND task_state IN ('queued', 'claimed')`,
      owner,
    ).one().pages;
  }

  /** For each of a person's waiting tasks, how many go before it. */
  private ahead(owner: string): Map<string, number> {
    const places = this.sql.exec<{ id: string; place: number }>(`WITH ${LINE} SELECT id, place FROM line WHERE owner = ?`, Date.now() + LIMITS.claimMinimumMs, owner).toArray();
    return new Map(places.map(({ id, place }) => [id, place - 1]));
  }

  /**
   * Whether any runner is at work: within the time of a lease, one asked for
   * work or renewed a task it holds. A runner with its hands full doesn't ask.
   */
  private runnerAtWork(now: number): boolean {
    return this.sql.exec<{ found: number }>(
      `SELECT EXISTS (SELECT 1 FROM runner_contact WHERE asked_at > ?)
           OR EXISTS (SELECT 1 FROM jobs WHERE task_state = 'claimed' AND lease_expires > ?) AS found`,
      now - LIMITS.leaseMs, now,
    ).one().found === 1;
  }

  /**
   * A waiting task runs on the sign-in it was asked for with, which lasts a
   * day at most. Whenever the person comes back, their waiting tasks take the
   * newer one, so a long line does not outlast it. One that ran out is
   * replaced by any that has not, which puts its PDF back in the line.
   */
  private renewSignIn(owner: string, { gatewayJwt, gatewayExpiresAt }: SignIn): void {
    this.sql.exec(
      `UPDATE jobs SET gateway_jwt = ?, gateway_exp = ?
         WHERE task_state = 'queued' AND owner = ? AND task_kind != 'sync' AND gateway_exp < ?
           AND (gateway_exp < ? OR gateway_exp < ?)`,
      gatewayJwt, gatewayExpiresAt, owner, gatewayExpiresAt, gatewayExpiresAt - SIGN_IN_STEP_MS, Date.now() + LIMITS.claimMinimumMs,
    );
  }

  async deleteJob(owner: string, id: string): Promise<boolean> {
    if (!this.sql.exec("SELECT id FROM jobs WHERE id = ? AND owner = ?", id, owner).toArray().length) return false;
    await this.keepSweeping(Date.now());
    this.requestCleanup(`jobs/${id}/`, Date.now());
    this.sql.exec("DELETE FROM completions WHERE job_id = ?", id);
    this.sql.exec("DELETE FROM jobs WHERE id = ?", id);
    this.sql.exec("DELETE FROM artifact_attempts WHERE job_id = ?", id);
    await this.cleanFiles(Date.now(), `jobs/${id}/`);
    return true;
  }

  /** Record keep, resolve or reopen, and queue a re-render of the views and report. */
  async setOverride(owner: string, id: string, kind: "changes" | "tasks" | "reopened", itemId: number, now: number): Promise<JobRecord | null> {
    const row = this.owned(owner, id);
    if (row === null) return null;
    const overrides = parseStoredOverrides(row.overrides_json);
    const version = row.overrides_version + 1;
    if (kind === "tasks") delete overrides.reopened[String(itemId)];
    if (kind === "reopened") delete overrides.tasks[String(itemId)];
    overrides[kind][String(itemId)] = version;
    this.sql.exec(
      "UPDATE jobs SET overrides_json = ?, overrides_version = ?, updated_at = ? WHERE id = ?",
      JSON.stringify(overrides),
      version,
      now,
      id,
    );
    if (row.task_kind === null && row.has_state === 1) this.queueTask(id, "sync", null, now);
    await this.keepSweeping(now);
    const updated = this.row(id);
    return updated === null ? null : toRecord(updated);
  }

  /** Queue a review action; the job shows as processing until it finishes. */
  async queueReview(owner: string, id: string, action: ReviewAction, gatewayJwt: string, gatewayExpiresAt: number, now: number): Promise<QueueResult> {
    const row = this.owned(owner, id);
    if (row === null) return { ok: false, status: 404, detail: "PDF not found" };
    if ((action.type === "batch_edit" || action.type === "check_repair") && new Date(row.updated_at).toISOString() !== action.updated_at) return { ok: false, status: 409, detail: "This PDF changed while you were working on it. Reload the page to see how it is now." };
    if (!OUTPUT_READY_STATUSES.includes(row.status) || row.task_kind === "process" || row.task_kind === "review" || row.pending_review_json !== null) {
      return {
        ok: false,
        status: 409,
        detail: "This PDF is already being worked on. Try again when that has finished.",
      };
    }
    if (credentialEligibility("review", gatewayJwt, gatewayExpiresAt, now) !== "queue_eligible") return { ok: false, status: 401, detail: MESSAGES.signInTooShort };
    if (row.has_state !== 1) {
      return { ok: false, status: 409, detail: "This PDF can no longer be changed in the app. Upload it again." };
    }

    if (action.type === "check_repair") {
      const prefix = `jobs/${id}/repairs/${action.upload_id}/`;
      const stored = this.sql.exec(`SELECT u.id FROM uploads u JOIN upload_writes w ON u.id = w.id
        WHERE u.id = ? AND u.owner = ? AND u.state = 'stored' AND u.expires > ? AND w.prefix = ?`,
        action.upload_id, owner, now, prefix).toArray();
      if (!stored.length) return { ok: false, status: 409, detail: "Your copy took too long to arrive. Send it again." };
      this.sql.exec("DELETE FROM uploads WHERE id = ?", action.upload_id);
      this.sql.exec("DELETE FROM upload_writes WHERE id = ?", action.upload_id);
    }
    guardJobTransition(row, "processing");
    const steps = parseSteps(row.steps_json);
    const prior = JSON.stringify({ status: row.status, steps });
    const rerun = resetSteps(steps, true);
    this.sql.exec(
      `UPDATE jobs SET status = 'processing', error = NULL, notice = NULL, prior_json = ?, steps_json = ?,
         gateway_jwt = ?, gateway_exp = ?, updated_at = ? WHERE id = ?`,
      prior,
      JSON.stringify(rerun),
      gatewayJwt,
      gatewayExpiresAt,
      now,
      id,
    );
    if (row.task_kind === "sync" && row.task_state === "claimed") {
      // The running re-render finishes first; this review follows it.
      this.sql.exec(
        "UPDATE jobs SET pending_review_json = ? WHERE id = ?",
        JSON.stringify({ action, gateway_jwt: gatewayJwt, gateway_exp: gatewayExpiresAt }),
        id,
      );
    } else {
      this.queueTask(id, "review", action, now);
    }
    await this.keepSweeping(now);
    return { ok: true };
  }

  private queueTask(id: string, kind: string, action: ReviewAction | null, now: number): void {
    const row = this.row(id);
    if (row === null) throw new Error("Cannot queue a missing job");
    guardTaskTransition(row, "queue");
    this.sql.exec(
      `UPDATE jobs SET task_kind = ?, task_state = 'queued', task_action_json = ?, task_queued_at = ?,
         attempt = 0, lease_hash = NULL, lease_expires = NULL, deadline = NULL, next_rev = NULL WHERE id = ?`,
      kind,
      action === null ? null : JSON.stringify(action),
      now,
      id,
    );
  }

  /** The end of a task: clear it, and start whatever was waiting behind it. */
  private endTask(id: string, now: number, dirtySync = true): void {
    const current = this.row(id);
    if (current === null) throw new Error("Cannot end a missing task");
    guardTaskTransition(current, "end");
    const action = current.task_action_json === null ? undefined : reviewActionSchema.safeParse(JSON.parse(current.task_action_json)).data;
    if (action?.type === "check_repair") this.requestCleanup(`jobs/${id}/repairs/${action.upload_id}/`, now);
    const artifact = this.sql.exec("SELECT state FROM artifact_attempts WHERE job_id = ? AND rev = ?", id, current.next_rev).toArray()[0];
    if (artifact?.["state"] === "staging") {
      this.artifactTransition(id, current.next_rev, "abandoned");
      this.requestCleanup(`jobs/${id}/r${current.next_rev}/`, now + 5 * MINUTE);
    }
    this.sql.exec(
      `UPDATE jobs SET task_kind = NULL, task_state = NULL, task_action_json = NULL, task_queued_at = NULL,
         attempt = 0, lease_hash = NULL, lease_expires = NULL, deadline = NULL, next_rev = NULL,
         gateway_jwt = NULL, gateway_exp = NULL,
         prior_json = CASE WHEN pending_review_json IS NULL THEN NULL ELSE prior_json END WHERE id = ?`,
      id,
    );
    const row = this.row(id);
    if (row === null) return;
    if (row.pending_review_json !== null) {
      const pending = pendingReviewSchema.parse(JSON.parse(row.pending_review_json));
      this.sql.exec(
        "UPDATE jobs SET pending_review_json = NULL, gateway_jwt = ?, gateway_exp = ? WHERE id = ?",
        pending.gateway_jwt,
        pending.gateway_exp,
        id,
      );
      this.queueTask(id, "review", pending.action, now);
    } else if (
      dirtySync && row.overrides_version > row.synced_version &&
      row.has_state === 1 &&
      OUTPUT_READY_STATUSES.includes(row.status)
    ) {
      this.queueTask(id, "sync", null, now);
    }
  }

  /**
   * Give a runner the first task in the line that it can take. An upload
   * waits, and lets others by, while as many as may run are running, in all
   * or for its owner. A review action added after the first three goes only to
   * a runner that names it in `reviewActions` (backend/app/runner/client.py).
   */
  async claim(now: number, reviewActions: string[] = []): Promise<ClaimedTask | null> {
    this.sql.exec("UPDATE runner_contact SET asked_at = ? WHERE asked_at <= ?", now, now - MINUTE);
    const lease = randomToken();
    const leaseHash = await sha256Hex(lease);
    for (;;) {
      const row = this.rows(
        `WITH ${LINE} SELECT queued.* FROM line JOIN jobs AS queued ON queued.id = line.id
         WHERE (COALESCE(json_extract(queued.task_action_json, '$.type'), '') NOT IN ('batch_edit', 'check_repair', 'mark_decorative')
             OR json_extract(queued.task_action_json, '$.type') IN (SELECT value FROM json_each(?)))
           AND (? OR NOT EXISTS (SELECT 1 FROM json_each(queued.files_json) WHERE value = 'repair.pdf'))
           AND NOT (queued.task_kind = 'process' AND (
             SELECT COUNT(*) >= ? OR COUNT(CASE WHEN running.owner = queued.owner THEN 1 END) >= ?
             FROM jobs AS running WHERE running.task_state = 'claimed' AND running.task_kind = 'process'))
         ORDER BY line.place LIMIT 1`,
        now + LIMITS.claimMinimumMs, JSON.stringify(reviewActions), Number(reviewActions.includes("check_repair")),
        LIMITS.uploadsAtOnce, LIMITS.uploadsPerPerson,
      )[0];
      if (row === undefined) return null;
      const kind = row.task_kind ?? "process";
      const needsGateway = kind !== "sync";
      const gatewayExp = row.gateway_exp ?? 0;
      if (needsGateway && !["queue_eligible", "claim_eligible"].includes(credentialEligibility(kind, row.gateway_jwt, row.gateway_exp, now))) {
        this.failRow(row, MESSAGES.signInEnding, "sign_in_ending", now);
        continue;
      }
      const deadline = needsGateway
        ? Math.min(now + LIMITS.modelsMaxMs, gatewayExp - LIMITS.gatewayMarginMs) + LIMITS.finishMaxMs
        : now + LIMITS.syncMaxMs;
      const status = kind === "process" ? "processing" : row.status;
      let action: ReviewAction | null;
      let overrides: Overrides;
      // One bad row must not stall the queue: retire it and claim the next.
      try {
        guardTaskTransition(row, "claim");
        guardJobTransition(row, status);
        action = row.task_action_json === null ? null : reviewActionSchema.parse(JSON.parse(row.task_action_json));
        overrides = parseOverrides(row.overrides_json);
      } catch (error) {
        this.failRow(row, MESSAGES.inconsistent, "runner", now);
        console.error(`Retired job ${row.id} at claim: ${String(error)}`);
        continue;
      }
      const highest = z.object({ rev: z.number() }).parse(this.sql.exec(
        "SELECT MAX(rev) AS rev FROM (SELECT rev FROM artifact_attempts WHERE job_id = ? UNION ALL SELECT ? AS rev UNION ALL SELECT ? AS rev)",
        row.id, row.rev, row.next_rev ?? 0,
      ).one()).rev;
      const nextRev = highest + 1;
      this.sql.exec("INSERT INTO artifact_attempts VALUES (?, ?, ?, 'staging')", row.id, nextRev, leaseHash);
      this.sql.exec(
        `UPDATE jobs SET task_state = 'claimed', attempt = attempt + 1, lease_hash = ?, lease_expires = ?,
           deadline = ?, next_rev = ?, status = ?, updated_at = ? WHERE id = ? AND task_state = 'queued'`,
        leaseHash,
        now + LIMITS.leaseMs,
        deadline,
        nextRev,
        status,
        changedAt(row, now),
        row.id,
      );
      await this.keepSweeping(now);
      return {
        job_id: row.id,
        kind,
        lease,
        attempt: row.attempt + 1,
        deadline,
        original_filename: row.original_filename,
        file_size_bytes: row.file_size_bytes,
        action,
        overrides,
        overrides_version: row.overrides_version,
        attempt_id: leaseHash,
        pipeline: "model_led",
          };
    }
  }

  private heldRow(id: string, leaseHash: string, now: number): JobRow | null {
    const row = this.row(id);
    if (row === null || row.task_state !== "claimed" || row.lease_hash !== leaseHash) return null;
    if ((row.lease_expires ?? 0) <= now || (row.deadline ?? 0) <= now) return null;
    return row;
  }

  /** Check a runner's lease for a job, renewing it when asked. */
  async checkLease(id: string, lease: string, now: number, renew: boolean): Promise<Lease | null> {
    const leaseHash = await sha256Hex(lease);
    const row = this.heldRow(id, leaseHash, now);
    if (row === null) return null;
    guardTaskTransition(row, "renew");
    if (renew) this.sql.exec("UPDATE jobs SET lease_expires = ?, updated_at = ? WHERE id = ?", now + LIMITS.leaseMs, changedAt(row, now), id);
    const action = row.task_action_json && reviewActionSchema.parse(JSON.parse(row.task_action_json));
    return {
      repairUpload: action && action.type === "check_repair" ? action.upload_id : null,
      jobId: id,
      kind: row.task_kind ?? "process",
      rev: row.rev,
      nextRev: row.next_rev ?? row.rev + 1,
      hasState: row.has_state === 1,
    };
  }

  /**
   * The person's Gateway leg, for a model call the job's runner makes. There is
   * none once the runner has lost the task or the time for models is over.
   */
  async authorizeRelay(id: string, lease: string, now: number): Promise<{ jwt: string } | { refused: "lease_lost" | "out_of_time" }> {
    const row = this.sql.exec<{ task_kind: string; gateway_jwt: string; gateway_exp: number | null; deadline: number }>(
      `SELECT task_kind, gateway_jwt, gateway_exp, deadline FROM jobs WHERE id = ? AND task_state = 'claimed'
        AND lease_hash = ? AND lease_expires > ? AND deadline > ? AND task_kind != 'sync' AND gateway_jwt IS NOT NULL`,
      id, await sha256Hex(lease), now, now,
    ).toArray()[0];
    if (!row) return { refused: "lease_lost" };
    if (row.deadline - LIMITS.finishMaxMs <= now) return { refused: "out_of_time" };
    const eligibility = credentialEligibility(row.task_kind, row.gateway_jwt, row.gateway_exp, now);
    if (eligibility === "queue_eligible" || eligibility === "claim_eligible" || eligibility === "relay_only") return { jwt: row.gateway_jwt };
    return { refused: "lease_lost" };
  }

  async release(id: string, lease: string, now: number): Promise<boolean> {
    const row = this.heldRow(id, await sha256Hex(lease), now);
    if (row === null) return false;
    // Return the attempt the claim counted before requeueing: a task on its
    // last attempt must still be releasable, not refused by the retry limit.
    const attempt = Math.max(0, row.attempt - 1);
    this.ctx.storage.transactionSync(() => {
      this.sql.exec("UPDATE jobs SET attempt = ? WHERE id = ?", attempt, id);
      this.requeue({ ...row, attempt }, now);
    });
    return true;
  }

  async progress(id: string, lease: string, eventJson: string, now: number): Promise<QueueResult> {
    const leaseHash = await sha256Hex(lease);
    const row = this.heldRow(id, leaseHash, now);
    if (row === null) return { ok: false, status: 409, detail: "This task is no longer held by the runner" };
    guardTaskTransition(row, "renew");
    const event = progressEventSchema.parse(JSON.parse(eventJson));
    let steps: Step[];
    try {
      steps = row.task_kind === "sync" ? parseSteps(row.steps_json) : applyProgress(parseSteps(row.steps_json), event, now);
    } catch (error) {
      return { ok: false, status: 422, detail: String(error) };
    }
    this.sql.exec(
      "UPDATE jobs SET steps_json = ?, lease_expires = ?, updated_at = ? WHERE id = ?",
      JSON.stringify(steps),
      now + LIMITS.leaseMs,
      changedAt(row, now),
      id,
    );
    return { ok: true };
  }

  async complete(id: string, lease: string, resultJson: string, now: number): Promise<QueueResult> {
    const parsed = completeRequestSchema.safeParse(JSON.parse(resultJson));
    if (!parsed.success) return { ok: false, status: 422, detail: "Completion requires a defined terminal job status" };
    const result: CompleteRequest = parsed.data;
    const canonical = JSON.stringify(result);
    const leaseHash = await sha256Hex(lease);
    const receipt = this.sql.exec("SELECT result_json FROM completions WHERE job_id = ? AND lease_hash = ?", id, leaseHash).toArray()[0];
    if (receipt !== undefined) {
      return receipt["result_json"] === canonical
        ? { ok: true }
        : { ok: false, status: 409, detail: "Conflicting completion for this attempt" };
    }
    let row = this.heldRow(id, leaseHash, now);
    if (row === null) return { ok: false, status: 409, detail: "This task is no longer held by the runner" };
    const error = taskTransitionError(row, "review_refused" in result ? "refuse" : "complete");
    if (error !== null) return { ok: false, status: 409, detail: error };
    if ("review_refused" in result) {
      const prior = row.prior_json === null ? null : priorSchema.parse(JSON.parse(row.prior_json));
      if (prior === null || !OUTPUT_READY_STATUSES.includes(prior.status)) {
        return { ok: false, status: 409, detail: "Review refusal requires a prior terminal result" };
      }
      guardJobTransition(row, prior.status);
      this.sql.exec(
        "UPDATE jobs SET status = ?, steps_json = ?, notice = ?, updated_at = ? WHERE id = ?",
        prior?.status ?? row.status,
        JSON.stringify(prior?.steps ?? parseSteps(row.steps_json)),
        result.review_refused,
        now,
        id,
      );
      this.recordCompletion(id, leaseHash, canonical);
      this.endTask(id, now);
      return { ok: true };
    }
    const files = [...new Set([...result.files, ...(result.has_state ? ["state.tar.gz"] : [])])];
    try {
      validateSteps(result.job.steps);
    } catch (error) {
      return { ok: false, status: 422, detail: String(error) };
    }
    if (files.some((name) => !isRunnerFileName(name))) return { ok: false, status: 422, detail: "Invalid artifact manifest" };
    const prefix = `jobs/${id}/r${row.next_rev ?? row.rev + 1}/`;
    const missing = new Set(files.map(name => prefix + name));
    let cursor: string | undefined;
    while (missing.size > 0) {
      const page = await this.env.FILES.list(cursor === undefined ? { prefix } : { prefix, cursor });
      for (const object of page.objects) missing.delete(object.key);
      if (!page.truncated) break;
      cursor = page.cursor;
    }
    if (missing.size > 0) return { ok: false, status: 422, detail: "Artifact manifest is incomplete" };
    // Re-read ownership after R2 I/O. Publication below has no await until the pointer and receipt are committed.
    const current = this.heldRow(id, leaseHash, Math.max(now, Date.now()));
    const racedReceipt = this.sql.exec("SELECT result_json FROM completions WHERE job_id = ? AND lease_hash = ?", id, leaseHash).toArray()[0];
    if (racedReceipt !== undefined) return racedReceipt["result_json"] === canonical ? { ok: true } : { ok: false, status: 409, detail: "Conflicting completion for this attempt" };
    if (current === null) return { ok: false, status: 409, detail: "This task is no longer held by the runner" };
    row = current;
    this.artifactTransition(id, row.next_rev, "sealed");
    // A review queued while this re-render ran keeps the job processing; the
    // fresh result becomes what a refused review returns to.
    const waiting = row.pending_review_json !== null;
    const finished = { status: result.job.status, steps: result.job.steps };
    guardJobTransition(row, waiting ? row.status : result.job.status);
    this.sql.exec(
      `UPDATE jobs SET status = ?, error = ?, job_json = ?, steps_json = ?, prior_json = ?, rev = ?, files_json = ?,
         has_state = ?, synced_version = ?, overrides_json = ?, updated_at = ? WHERE id = ?`,
      waiting ? row.status : result.job.status,
      result.job.error,
      JSON.stringify(viewSummary(result.job)),
      waiting ? row.steps_json : JSON.stringify(result.job.steps),
      waiting ? JSON.stringify(finished) : row.prior_json,
      row.next_rev ?? row.rev + 1,
      JSON.stringify(files),
      result.has_state ? 1 : 0,
      result.overrides_version,
      JSON.stringify(overridesAfter(parseStoredOverrides(row.overrides_json), result.overrides_version)),
      changedAt(row, now),
      id,
    );
    if (OUTPUT_READY_STATUSES.includes(result.job.status) && !result.has_state) {
      this.sql.exec("UPDATE jobs SET notice = ? WHERE id = ?", "Downloads are available. The saved workspace exceeded the review limit, so this output cannot be edited in the app.", id);
    }
    if (result.review_restored) this.sql.exec("UPDATE jobs SET notice = ? WHERE id = ?", MESSAGES.reviewNotApplied, id);
    this.artifactTransition(id, row.next_rev, "published");
    this.recordCompletion(id, leaseHash, canonical);
    this.endTask(id, now);
    // Readers that captured the previous pointer get a grace period.
    if (row.rev > 0) this.requestCleanup(`jobs/${id}/r${row.rev}/`, now + 5 * MINUTE);
    if (row.task_kind !== "sync") {
      try {
        await this.logFinished(row, result, `jobs/${id}/r${row.next_rev ?? row.rev + 1}/`, files, now);
      } catch {
        console.error(JSON.stringify({ event: "outcome_log_failed", job: id }));
      }
    }
    return { ok: true };
  }

  async beginArtifactUpload(id: string, lease: string, now: number): Promise<string | null> {
    const hash = await sha256Hex(lease);
    const row = this.heldRow(id, hash, now);
    if (row === null) return null;
    const attempt = this.sql.exec("SELECT state FROM artifact_attempts WHERE job_id = ? AND rev = ?", id, row.next_rev).toArray()[0];
    if (attempt !== undefined && attempt["state"] !== "staging") return null;
    const write = randomToken();
    this.sql.exec("INSERT INTO upload_writes (id, prefix, expires) VALUES (?, ?, ?)", write, `jobs/${id}/r${row.next_rev}/`, row.deadline);
    return write;
  }

  async endArtifactUpload(write: string, id: string, lease: string, now: number, revision?: number): Promise<void> {
    const hash = await sha256Hex(lease);
    const entry = this.sql.exec("SELECT prefix FROM upload_writes WHERE id = ?", write).toArray()[0];
    this.sql.exec("DELETE FROM upload_writes WHERE id = ?", write);
    const prefix = entry === undefined ? (revision === undefined ? null : `jobs/${id}/r${revision}/`) : z.object({ prefix: z.string() }).parse(entry).prefix;
    if (prefix !== null && this.heldRow(id, hash, now) === null) {
      const receipt = this.sql.exec("SELECT job_id FROM completions WHERE job_id = ? AND lease_hash = ?", id, hash).toArray()[0];
      if (receipt === undefined) {
        this.requestCleanup(prefix, now);
        await this.keepSweeping(now);
      }
    }
  }

  private artifactTransition(id: string, rev: number | null, target: "sealed" | "published" | "abandoned"): void {
    const stored = this.sql.exec("SELECT state FROM artifact_attempts WHERE job_id = ? AND rev = ?", id, rev).toArray()[0];
    // A lease already held at upgrade used the deployed runner's staging layout.
    if (stored === undefined) return;
    const state = z.object({ state: z.string() }).parse(stored).state;
    guardArtifactTransition(state, target);
    this.sql.exec("UPDATE artifact_attempts SET state = ? WHERE job_id = ? AND rev = ?", target, id, rev);
  }

  private requestCleanup(prefix: string, notBefore: number): void {
    const existing = this.sql.exec("SELECT state FROM cleanup WHERE prefix = ?", prefix).toArray()[0];
    if (existing !== undefined) return;
    guardRetentionTransition("retained", "deletion_requested");
    this.sql.exec("INSERT INTO cleanup VALUES (?, 'deletion_requested', ?)", prefix, notBefore);
  }

  async reserveUpload(id: string, now: number, owner?: string, gatewayExpiresAt?: number, repairJob?: string): Promise<Admission> {
    await this.keepSweeping(now);
    if (owner !== undefined) {
      const admission = this.admit(owner, gatewayExpiresAt ?? 0, now);
      if (!admission.ok) return admission;
      const reservations = this.sql.exec("SELECT COUNT(*) AS total, COUNT(CASE WHEN owner = ? THEN 1 END) AS personal FROM uploads WHERE expires > ?", owner, now).one();
      if (Number(reservations["personal"]) + this.activeCount(owner, now) >= LIMITS.activePerPerson) return { ok: false, reason: "per_person" };
      if (Number(reservations["total"]) + this.activeCount(null, now) >= LIMITS.activeGlobal) return { ok: false, reason: "global" };
    }
    this.sql.exec("INSERT INTO uploads (id, expires, state, owner) VALUES (?, ?, 'receiving', ?)", id, now + LIMITS.leaseMs, owner ?? null);
    this.sql.exec("INSERT INTO upload_writes (id, prefix) VALUES (?, ?)", id, repairJob ? `jobs/${repairJob}/repairs/${id}/` : `jobs/${id}/`);
    return { ok: true };
  }

  /**
   * Keep a reservation alive while its upload is still sending bytes. False
   * means the reservation has expired and the upload must stop.
   */
  renewUpload(id: string, now: number): boolean {
    const row = this.sql.exec("SELECT expires FROM uploads WHERE id = ? AND state = 'receiving'", id).toArray()[0];
    if (row === undefined || z.object({ expires: z.number() }).parse(row).expires <= now) return false;
    this.sql.exec("UPDATE uploads SET expires = ? WHERE id = ?", now + LIMITS.leaseMs, id);
    return true;
  }

  markUploadStored(id: string): QueueResult {
    const row = this.sql.exec("SELECT state FROM uploads WHERE id = ?", id).toArray()[0];
    if (row === undefined) return { ok: false, status: 409, detail: "Upload reservation expired" };
    guardUploadTransition(z.object({ state: z.string() }).parse(row).state, "stored");
    this.sql.exec("UPDATE uploads SET state = 'stored' WHERE id = ?", id);
    return { ok: true };
  }

  async abandonUpload(id: string, now: number, repairJob?: string): Promise<void> {
    // An RPC acknowledgement can be lost after createJob committed. The input
    // now belongs to that admitted job, even if the upload request saw an error.
    if (this.sql.exec("SELECT id FROM jobs WHERE id = ?", id).toArray().length) return;
    if (repairJob && this.sql.exec(
      `SELECT id FROM jobs WHERE id = ? AND (json_extract(task_action_json, '$.upload_id') = ?
        OR json_extract(pending_review_json, '$.action.upload_id') = ?)`, repairJob, id, id,
    ).toArray().length) return;
    const row = this.sql.exec("SELECT state FROM uploads WHERE id = ?", id).toArray()[0];
    if (row !== undefined) {
      guardUploadTransition(z.object({ state: z.string() }).parse(row).state, "abandoned");
    }
    const prefix = repairJob ? `jobs/${repairJob}/repairs/${id}/` : this.uploadPrefix(id);
    this.sql.exec("DELETE FROM uploads WHERE id = ?", id);
    this.sql.exec("DELETE FROM upload_writes WHERE id = ?", id);
    this.requestCleanup(prefix, now);
    await this.keepSweeping(now);
    await this.cleanFiles(now, prefix);
  }

  private uploadPrefix(id: string): string {
    const write = this.sql.exec("SELECT prefix FROM upload_writes WHERE id = ?", id).toArray()[0];
    return write ? z.string().parse(write["prefix"]) : `jobs/${id}/`;
  }

  private async cleanFiles(now: number, prefix?: string): Promise<void> {
    const pending = prefix === undefined
      ? this.sql.exec("SELECT prefix, state FROM cleanup WHERE not_before <= ?", now).toArray()
      : this.sql.exec("SELECT prefix, state FROM cleanup WHERE not_before <= ? AND prefix = ?", now, prefix).toArray();
    for (const item of pending) {
      const entry = z.object({ prefix: z.string(), state: z.string() }).parse(item);
      try {
        guardRetentionTransition(entry.state, "deleting");
        this.sql.exec("UPDATE cleanup SET state = 'deleting' WHERE prefix = ?", entry.prefix);
        await this.deleteFiles(entry.prefix);
        const outstanding = this.sql.exec("SELECT id FROM upload_writes WHERE substr(prefix, 1, length(?)) = ? LIMIT 1", entry.prefix, entry.prefix).toArray();
        if (outstanding.length === 0) {
          guardRetentionTransition("deleting", "deleted");
          this.sql.exec("UPDATE cleanup SET state = 'deleted' WHERE prefix = ?", entry.prefix);
          this.sql.exec("DELETE FROM cleanup WHERE prefix = ?", entry.prefix);
        }
      } catch {
        guardRetentionTransition("deleting", "delete_failed");
        this.sql.exec("UPDATE cleanup SET state = 'delete_failed' WHERE prefix = ?", entry.prefix);
      }
    }
  }

  private recordCompletion(id: string, leaseHash: string, result: string): void {
    this.sql.exec("INSERT INTO completions (job_id, lease_hash, result_json) VALUES (?, ?, ?)", id, leaseHash, result);
  }

  /**
   * The job_finished event for a task that returned a result (src/outcome.ts),
   * from the runner's job view and the review tasks and gate checks it
   * uploaded with it. The event is a report: a view that cannot be read
   * leaves its part empty and does not change what the runner is told.
   */
  private async logFinished(
    row: JobRow, result: Extract<CompleteRequest, { job: JobView }>, prefix: string, files: string[], now: number,
  ): Promise<void> {
    const job = result.job;
    // A change that failed left the result before it in place. The event reports the change.
    const steps = result.review_restored ? (result.failed_steps ?? []) : job.steps;
    const failed = job.status === "failed" || result.review_restored === true;
    const read = async (name: string): Promise<string | null> => {
      if (!files.includes(name)) return null;
      try {
        return (await (await this.env.FILES.get(`${prefix}${name}`))?.text()) ?? null;
      } catch {
        return null;
      }
    };
    const [tasks, report] = failed ? [null, null] : await Promise.all([read("views/review-tasks.json"), read("views/report.json")]);
    const event = jobFinished(
      {
        jobId: row.id,
        kind: row.task_kind ?? "process",
        attempt: row.attempt,
        since: taskStart(row),
        status: failed ? "failed" : job.status,
        failure: failed ? "pipeline" : null,
        detail: result.failure ?? null,
        classification: job.classification,
        pages: job.page_count,
        validationCompliant: failed ? null : job.validation_compliant,
        steps,
        stepsBefore: steps,
        reviewTasks: tasks === null ? [] : parseReviewTasks(tasks),
        checks: report === null ? [] : parseReportChecks(report),
      },
      now,
    );
    logOutcome(row, () => event);
  }

  async fail(id: string, lease: string, error: string, now: number, detail: FailureDetail | null = null): Promise<boolean> {
    const leaseHash = await sha256Hex(lease);
    const row = this.heldRow(id, leaseHash, now);
    if (row === null) return false;
    if (row.task_kind === "sync") this.retrySync(row, now);
    else this.failRow(row, error, "runner", now, detail);
    return true;
  }

  /**
   * The published result a review task started from, when the job can return
   * to it. A review publishes nothing until it completes, so the files and
   * saved state of that result are still current when the review fails.
   */
  private priorResult(row: JobRow): { status: string; steps: Step[] } | null {
    if (row.task_kind !== "review" || row.status !== "processing" || row.prior_json === null) return null;
    const prior = priorSchema.safeParse(JSON.parse(row.prior_json));
    return prior.success && OUTPUT_READY_STATUSES.includes(prior.data.status) ? prior.data : null;
  }

  private failRow(row: JobRow, error: string, reason: FailureReason, now: number, detail: FailureDetail | null = null): void {
    guardTaskTransition(row, "end");
    const prior = this.priorResult(row);
    const before = stepsToEnd(row.steps_json);
    // The event below reports the task that failed, whichever result the job keeps.
    const steps = failSteps(before, error, now);
    if (prior === null) {
      guardJobTransition(row, "failed");
      this.sql.exec(
        "UPDATE jobs SET status = 'failed', error = ?, steps_json = ?, updated_at = ? WHERE id = ?",
        error,
        JSON.stringify(steps),
        now,
        row.id,
      );
    } else {
      // A change that could not be applied must not take away the result the
      // person already has: return to it, as a refused review does.
      guardJobTransition(row, prior.status);
      this.sql.exec(
        "UPDATE jobs SET status = ?, error = NULL, steps_json = ?, notice = ?, updated_at = ? WHERE id = ?",
        prior.status,
        JSON.stringify(prior.steps),
        reason === "sign_in_ending" ? MESSAGES.reviewSignInEnding : MESSAGES.reviewNotApplied,
        now,
        row.id,
      );
    }
    this.sql.exec("UPDATE jobs SET pending_review_json = NULL WHERE id = ?", row.id);
    this.endTask(row.id, now);
    // The error is the person's message and may name their document; the
    // event keeps only the reason and what the runner said led to it.
    logOutcome(row, () => {
      const record = toRecord(row);
      return jobFinished(
        {
          jobId: row.id,
          kind: row.task_kind ?? "process",
          attempt: row.attempt,
          since: taskStart(row),
          status: "failed",
          failure: reason,
          detail,
          classification: record.classification,
          pages: record.pageCount,
          validationCompliant: null,
          steps,
          stepsBefore: before,
          reviewTasks: [],
          checks: [],
        },
        now,
      );
    });
  }

  /** Requeue or fail tasks whose runner went quiet, end overdue ones, and delete old jobs. */
  override async alarm(): Promise<void> {
    const now = Date.now();
    try {
      await this.sweep(now);
    } finally {
      // Re-arm even when the sweep throws: lease recovery and retention
      // deletion must not stop because the platform gave up retrying.
      const remaining = z.object({ n: z.number() }).parse(this.sql.exec("SELECT (SELECT COUNT(*) FROM jobs) + (SELECT COUNT(*) FROM cleanup) + (SELECT COUNT(*) FROM uploads) + (SELECT COUNT(*) FROM notices) AS n").one()).n;
      if (remaining > 0) await this.ctx.storage.setAlarm(now + LIMITS.sweepMs);
    }
    await this.sendNotices(now);
  }

  /**
   * Writes an email for everyone who asked for one and has something to hear
   * about: one for the whole batch, when their last PDF ends. It goes sooner when a PDF is on hold
   * until they return, or when a finished one has used half its time here.
   */
  private writeNotices(now: number): void {
    const signInEnds = now + LIMITS.claimMinimumMs;
    const rows = z.array(z.object({
      owner: z.string(), ready: z.number(), review: z.number(), failed: z.number(), working: z.number(), paused: z.number(),
      told: z.number(), uploading: z.number(), first_failed: z.number().nullable(), first_ended: z.number().nullable(), first_paused: z.number().nullable(),
    })).parse(this.sql.exec(
      `WITH asked AS (
         SELECT owner, status, mail, created_at, updated_at,
           (task_state = 'queued' AND task_kind = 'process' AND gateway_exp < ?) IS TRUE AS on_hold
         FROM jobs WHERE mail IS NOT NULL)
       SELECT owner,
         COUNT(*) FILTER (WHERE status = 'complete') AS ready,
         COUNT(*) FILTER (WHERE status = 'manual_remediation') AS review,
         COUNT(*) FILTER (WHERE status = 'failed') AS failed,
         COUNT(*) FILTER (WHERE status IN ('queued', 'processing') AND NOT on_hold) AS working,
         COUNT(*) FILTER (WHERE on_hold) AS paused,
         COUNT(*) FILTER (WHERE on_hold AND mail = 'paused') AS told,
         (SELECT COUNT(*) FROM uploads WHERE uploads.owner = asked.owner AND expires > ?) AS uploading,
         MIN(updated_at) FILTER (WHERE status = 'failed') AS first_failed,
         MIN(updated_at) FILTER (WHERE status IN ('complete', 'manual_remediation')) AS first_ended,
         MIN(created_at) FILTER (WHERE on_hold) AS first_paused
       FROM asked GROUP BY owner`, signInEnds, now,
    ).toArray());
    for (const row of rows) {
      const { owner, ready, review, failed, working, paused } = row;
      const oldest = Math.min(row.first_ended ?? Infinity, row.first_failed ?? Infinity);
      const batchEnded = ready + review + failed > 0 && working + row.uploading === 0;
      if (!batchEnded && paused === row.told && now - oldest < LIMITS.retentionMs / 2) continue;
      const downloadBy = row.first_ended === null ? null : row.first_ended + LIMITS.retentionMs;
      const returnBy = row.first_paused === null ? null : row.first_paused + LIMITS.waitMaxMs;
      const notice: PdfNotice = {
        subject: owner, requestId: crypto.randomUUID(), ready, review, failed, working, paused,
        downloadBy: downloadBy === null ? null : new Date(downloadBy).toISOString(),
        returnBy: returnBy === null ? null : new Date(returnBy).toISOString(),
      };
      this.ctx.storage.transactionSync(() => {
        this.sql.exec("INSERT INTO notices (id, notice_json, next_at, expires) VALUES (?, ?, ?, ?)",
          notice.requestId, JSON.stringify(notice), now, Math.min(downloadBy ?? Infinity, returnBy ?? Infinity, now + LIMITS.retentionMs));
        this.sql.exec("UPDATE jobs SET mail = NULL WHERE owner = ? AND mail IS NOT NULL AND status IN ('complete', 'manual_remediation', 'failed')", owner);
        this.sql.exec("UPDATE jobs SET mail = 'paused' WHERE owner = ? AND mail = 'wanted' AND task_state = 'queued' AND task_kind = 'process' AND gateway_exp < ?", owner, signInEnds);
      });
    }
  }

  /** Hands written emails to Admission, and keeps those it could not take yet. */
  async sendNotices(now: number): Promise<void> {
    this.writeNotices(now);
    this.sql.exec("DELETE FROM notices WHERE expires <= ?", now);
    const service = this.env.PDF_NOTICES;
    if (service === undefined) return;
    const due = this.sql.exec<{ id: string; notice_json: string }>(
      "SELECT id, notice_json FROM notices WHERE next_at <= ? ORDER BY next_at LIMIT ?", now, LIMITS.noticesPerSweep,
    ).toArray();
    await Promise.all(due.map(async ({ id, notice_json }) => {
      const result = await sendNotice(service, pdfNoticeSchema.parse(JSON.parse(notice_json)));
      if (result.done) this.sql.exec("DELETE FROM notices WHERE id = ?", id);
      else this.sql.exec("UPDATE notices SET next_at = ? WHERE id = ?", now + Math.max(result.retryAfterMs, LIMITS.sweepMs), id);
      console.log(JSON.stringify({ event: "pdf_notice", notice: id, outcome: result.outcome, final: result.done }));
    }));
  }

  async sweep(now: number): Promise<void> {
    this.sql.exec("DELETE FROM upload_writes WHERE expires <= ?", now);
    for (const row of this.rows("SELECT * FROM jobs WHERE task_state = 'queued' AND task_kind != 'sync' AND (gateway_exp IS NULL OR gateway_exp < ?)", now + LIMITS.claimMinimumMs)) {
      this.sweepJob(row, now, () => {
        // A waiting PDF is kept for its owner's return, for as long as its file is.
        // A change to a finished one is not: the result goes back to how it was.
        if (row.task_kind !== "process") this.failRow(row, MESSAGES.signInEnding, "sign_in_ending", now);
        else if (row.gateway_exp === null || row.created_at + LIMITS.waitMaxMs <= now) this.failRow(row, MESSAGES.waitedTooLong, "sign_in_ending", now);
      });
    }
    for (const row of this.rows("SELECT * FROM jobs WHERE task_state = 'claimed' AND (deadline IS NULL OR deadline <= ? OR lease_expires IS NULL OR lease_expires <= ?)", now, now)) {
      this.sweepJob(row, now, () => {
        if ((row.deadline ?? 0) <= now) {
          if (row.task_kind === "sync") this.stopSync(row, now);
          else this.failRow(row, MESSAGES.deadline, "deadline", now);
        } else if ((row.lease_expires ?? 0) <= now) {
          if (row.task_kind === "sync") this.retrySync(row, now);
          else if (row.attempt < LIMITS.attempts) {
            this.requeue(row, now);
          } else this.failRow(row, MESSAGES.interrupted, "interrupted", now);
        }
      });
    }
    for (const upload of this.sql.exec("SELECT id FROM uploads WHERE expires <= ?", now).toArray()) {
      const id = z.object({ id: z.string() }).parse(upload).id;
      this.sweepRow(id, () => {
        const state = this.sql.exec("SELECT state FROM uploads WHERE id = ?", id).toArray()[0];
        guardUploadTransition(z.object({ state: z.string() }).parse(state).state, "abandoned");
        this.requestCleanup(this.uploadPrefix(id), now);
        this.sql.exec("DELETE FROM uploads WHERE id = ?", id);
        // An upload renews its reservation while bytes arrive, so an expired
        // one has no live writer. Its write marker would otherwise hold this
        // cleanup, and the alarm that retries it, open for good.
        this.sql.exec("DELETE FROM upload_writes WHERE id = ?", id);
      });
    }
    // A waiting PDF has no result yet to have kept long enough: its turn comes, or the sweep above ends it.
    for (const row of this.sql.exec<{ id: string }>(
      "SELECT id FROM jobs WHERE updated_at <= ? AND NOT (COALESCE(task_state, '') = 'queued' AND task_kind != 'sync')", now - LIMITS.retentionMs,
    ).toArray()) {
      this.sweepRow(row.id, () => {
        this.requestCleanup(`jobs/${row.id}/`, now);
        this.sql.exec("DELETE FROM completions WHERE job_id = ?", row.id);
        this.sql.exec("DELETE FROM jobs WHERE id = ?", row.id);
        this.sql.exec("DELETE FROM artifact_attempts WHERE job_id = ?", row.id);
      });
    }
    const waiting = this.sql.exec<{ n: number }>("SELECT COUNT(*) AS n FROM jobs WHERE task_state = 'queued'").one().n;
    if (waiting > 0 && !this.runnerAtWork(now)) console.error(JSON.stringify({ event: "no_runner", waiting }));
    await this.cleanFiles(now);
  }

  /** One row's part of the sweep, all or nothing. A row that can't be handled must not stop the sweep for everyone. */
  private sweepRow(id: string, work: () => void): boolean {
    try {
      this.ctx.storage.transactionSync(work);
      return true;
    } catch (error) {
      console.error(`Sweep could not handle ${id}: ${String(error)}`);
      return false;
    }
  }

  /** As `sweepRow`, for a job: one that can't be handled is retired, as at claim. */
  private sweepJob(row: JobRow, now: number, work: () => void): void {
    if (!this.sweepRow(row.id, work)) this.sweepRow(row.id, () => this.failRow(row, MESSAGES.inconsistent, "runner", now));
  }

  /** Back to the line, in the place it had: an interruption costs nobody their turn. */
  private requeue(row: JobRow, now: number): void {
    guardTaskTransition(row, "retry");
    this.artifactTransition(row.id, row.next_rev, "abandoned");
    if (row.next_rev !== null) this.requestCleanup(`jobs/${row.id}/r${row.next_rev}/`, now + 5 * MINUTE);
    const status = row.task_kind === "process" ? "queued" : row.status;
    guardJobTransition(row, status);
    this.sql.exec(
      `UPDATE jobs SET task_state = 'queued', lease_hash = NULL, lease_expires = NULL,
         deadline = NULL, next_rev = NULL, status = ?, steps_json = ? WHERE id = ?`,
      status, JSON.stringify(row.task_kind === "sync" ? parseSteps(row.steps_json) : resetSteps(parseSteps(row.steps_json), row.task_kind === "review")), row.id,
    );
  }

  private retrySync(row: JobRow, now: number): void {
    if (row.pending_review_json !== null || row.attempt >= LIMITS.attempts) this.stopSync(row, now);
    else this.requeue(row, now);
  }

  private stopSync(row: JobRow, now: number): void {
    this.sql.exec("UPDATE jobs SET notice = ? WHERE id = ?", "Report refresh was interrupted. Your review choices are saved.", row.id);
    // Keep the published result and unsynced overlays, but do not restart the exhausted task.
    this.endTask(row.id, now, false);
  }

  private async deleteFiles(prefix: string): Promise<void> {
    let cursor: string | undefined;
    do {
      const listing = await this.env.FILES.list(cursor === undefined ? { prefix } : { prefix, cursor });
      if (listing.objects.length > 0) await this.env.FILES.delete(listing.objects.map((object) => object.key));
      cursor = listing.truncated ? listing.cursor : undefined;
    } while (cursor !== undefined);
  }
}

/** The fields of the runner's JobResponse that the Worker does not own. */
type ViewSummary = Pick<JobView, "classification" | "ocr_language" | "page_count" | "validation_compliant">;

/** Reporting cannot turn a committed outcome into a failed operation. */
function logOutcome(row: JobRow, event: () => ReturnType<typeof jobFinished>): void {
  try {
    console.log(JSON.stringify({ ...event(), attempt_id: row.lease_hash, result_id: row.lease_hash === null ? null : `${row.id}/${row.lease_hash}/result` }));
  } catch {
    return;
  }
}

/** When the person asked for the task: the upload for a process task, the request for a review. */
function taskStart(row: JobRow): number {
  return row.task_kind === "process" ? row.created_at : (row.task_queued_at ?? row.created_at);
}

function viewSummary(job: JobView): ViewSummary {
  return {
    classification: job.classification,
    ocr_language: job.ocr_language,
    page_count: job.page_count,
    validation_compliant: job.validation_compliant,
  };
}
