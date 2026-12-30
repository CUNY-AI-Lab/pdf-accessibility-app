/**
 * The API the React app calls, at v1's paths and with v1's responses and
 * error details. Uploads stream to R2 one file per request.
 */
import { makeZip } from "client-zip";
import { z } from "zod";
import { type JobRecord, LIMITS, type SignIn } from "./board";
import { batchReport } from "./batch-report";
import {
  type AppliedChange,
  batchPartsSchema,
  batchEditSchema,
  type BatchParts,
  DOCUMENT_HTML_FILE,
  editRequestSchema,
  jsonValue,
  OUTPUT_READY_STATUSES,
  pipelineSchema,
  type ReviewAction,
  reviseRequestSchema,
} from "./contract";
import { credentialEligibility } from "./credential";
import { type Env, jobBoard } from "./env";
import { attachment, detail, json, noContent, safeFilename } from "./http";
import type { Person } from "./identity";
import { appliedChanges, figureChanges, fileKey, jobResponse, readView, reviewTasks } from "./views";

export const MAX_UPLOAD_BYTES = 100 * 1024 * 1024;
/** How often an upload in progress renews its reservation; well inside the reservation period. */
const UPLOAD_RENEW_MS = 30_000;

const QUOTA_READ_MS = 5_000;
/** What this app uses of the Gateway's GET /v1/quota, in millionths of a dollar. */
const quotaSchema = z.object({
  unit: z.literal("microdollar"),
  limit: z.number().nonnegative(),
  estimated_remaining: z.number().nonnegative(),
});

const DETAILS = {
  notFound: "Job not found",
  inspection: "Current output is not available for inspection",
  surface:
    "In-app review is only available after the app reaches a complete or manual-remediation output.",
  stale: "This figure decision is no longer pending review. Refresh to see the latest job state.",
  perPerson:
    `You already have ${LIMITS.activePerPerson} PDFs waiting or being worked on. Upload more as those finish.`,
  global: "The line is full right now. Try again after some PDFs finish.",
  signInEnding: "Your sign-in ends too soon for this PDF to finish. Sign out, sign in again, then upload it.",
  uploadExpired: "The upload did not finish in time. Try again.",
  newVersionOff: "The new version is turned off right now. Upload the PDF without it.",
};

const ACTION_REPLIES = {
  undo: { status: "undone", message: "Undid the applied figure decision and restarted accessibility processing." },
  revise: { status: "reopened", message: "Retried the figure decision and restarted accessibility processing." },
  edit: { status: "edited", message: "Saved the edited figure description and restarted accessibility processing." },
};

function outputReady(job: JobRecord): boolean {
  return OUTPUT_READY_STATUSES.includes(job.status);
}

export async function handleApi(request: Request, env: Env, path: string, person: Person): Promise<Response> {
  const parts = path.split("/").filter((part) => part !== "");
  const method = request.method;
  if (path === "/budget" && method === "GET") return budget(env, person);
  if (parts[0] !== "jobs") return detail(404, "Not Found");
  const now = Date.now();

  if (parts.length === 1) {
    if (method === "POST") return upload(request, env, person, now);
    if (method === "GET") return listJobs(request, env, person);
    return detail(405, "Method Not Allowed");
  }
  if (parts.length === 3 && parts[1] === "download" && parts[2] === "batch-report.html" && method === "GET") {
    return downloadBatchReport(env, person, now);
  }

  if (path === "/jobs/download/course-pack.zip" && method === "GET") {
    const jobs = (await jobBoard(env).listJobs(person.subject)).filter(job => job.status === "complete" && job.files.includes("output.pdf"));
    if (!jobs.length) return detail(404, "No completed PDFs available");
    async function* entries() {
      for (const [index, job] of jobs.entries()) {
        const filename = safeFilename(job.originalFilename).replace(/[^\p{L}\p{N}._ -]/gu, "_");
        const stem = filename.replace(/\.pdf$/i, "");
        for (const [file, extension] of [["output.pdf", "pdf"], [DOCUMENT_HTML_FILE, "html"]] as const) {
          if (!job.files.includes(file)) continue;
          const object = await env.FILES.get(fileKey(job, file));
          if (object === null) throw new Error("Course pack output expired");
          yield { name: `${index + 1}-${stem}.${extension}`, input: object.body, size: object.size, lastModified: new Date(job.updatedAt) };
        }
      }
    }
    return new Response(makeZip(entries()), { headers: {
      "content-type": "application/zip", "content-disposition": attachment("course-pack.zip"), "cache-control": "private, no-store",
    } });
  }

  const jobId = parts[1] ?? "";
  const board = jobBoard(env);
  const job = await board.getJob(person.subject, jobId, signIn(person));
  if (job === null) return detail(404, DETAILS.notFound);
  const rest = parts.slice(2);

  if (rest.length === 0) {
    if (method === "GET") return json(await jobResponse(env, job, true));
    if (method === "DELETE") {
      await board.deleteJob(person.subject, jobId);
      return noContent();
    }
    return detail(405, "Method Not Allowed");
  }
  const route = rest.join("/");
  if (method === "GET") {
    if (route === "download/repair.pdf" || route === "download/repair-check.json") {
      const name = route.slice("download/".length);
      if (!outputReady(job) || !job.files.includes(name)) return detail(404, "No repair check available");
      return file(env, job, name, attachment(name));
    }
    if (route === "review-context") {
      if (!outputReady(job)) return detail(409, DETAILS.surface);
      const [tasks, changes, figures, validation, repair] = await Promise.all([
        reviewTasks(env, job), appliedChanges(env, job), figureChanges(env, job),
        readView(env, job, "views/report.json", jsonValue),
        readView(env, job, "repair-check.json", jsonValue),
      ]);
      if (validation === null) return detail(409, "Validation report unavailable");
      return json({
        revision: `${job.id}:${new Date(job.updatedAt).toISOString()}:${job.status}`,
        data: { tasks, figures, validation, repair, changes: changes.filter(item => item.reviewable && item.review_status === "pending_review") },
      });
    }
    if (route === "review-tasks") {
      if (!outputReady(job)) return detail(404, DETAILS.inspection);
      return json(await reviewTasks(env, job));
    }
    if (route === "applied-changes") {
      if (!outputReady(job)) return detail(409, DETAILS.surface);
      const changes = await appliedChanges(env, job);
      return json(changes.filter((change) => change.review_status === "pending_review" && change.reviewable));
    }
    if (route === "figure-changes") {
      if (!outputReady(job)) return detail(409, DETAILS.surface);
      return json(await figureChanges(env, job));
    }
    if (route === "download") {
      if (!outputReady(job) || !job.files.includes("output.pdf")) return detail(404, "Accessible PDF not yet available");
      return file(env, job, "output.pdf", attachment(`accessible_${safeFilename(job.originalFilename)}`));
    }
    if (route === "preview/document.html" || route === "download/document.html") {
      if (!outputReady(job) || !job.files.includes(DOCUMENT_HTML_FILE)) {
        return detail(404, "Accessible HTML not yet available");
      }
      if (route === "preview/document.html") return file(env, job, DOCUMENT_HTML_FILE, null);
      const stem = safeFilename(job.originalFilename).replace(/\.pdf$/i, "");
      return file(env, job, DOCUMENT_HTML_FILE, attachment(`accessible_${stem}.html`));
    }
    if (route === "download/report") {
      if (!outputReady(job) || !job.files.includes("views/report.json")) {
        return detail(404, "Validation report not yet available");
      }
      return file(env, job, "views/report.json", null);
    }
    if (route === "download/report.html") {
      if (!outputReady(job) || !job.files.includes("report.html")) {
        return detail(404, "Validation report not yet available");
      }
      const stem = safeFilename(job.originalFilename).replace(/\.[^.]*$/, "");
      return file(env, job, "report.html", attachment(`report_${stem}.html`));
    }
    if (rest[0] === "pages" && rest[2] === "preview" && rest.length === 3) {
      const page = Number(rest[1]);
      if (!Number.isInteger(page) || page < 1) return detail(400, "Page number must be 1 or greater");
      if (!outputReady(job)) return detail(404, DETAILS.inspection);
      if (job.pageCount !== null && page > job.pageCount) return detail(404, "Page number exceeds document length");
      if (!job.files.includes(`previews/${page}`)) return detail(404, "Preview not available for this page");
      return file(env, job, `previews/${page}`, null);
    }
    if (rest[0] === "figures" && rest[2] === "image" && rest.length === 3) {
      const name = `figures/${Number(rest[1])}`;
      if (!job.files.includes(name)) return detail(404, "Figure not found");
      return file(env, job, name, null);
    }
    if (route === "progress") return detail(404, "Progress is reported on the job itself");
    return detail(404, "Not Found");
  }

  if (method === "POST" && route === "check-repair") {
    if (!outputReady(job) || job.busy || !job.files.includes("state.tar.gz")) return detail(409, DETAILS.surface);
    return upload(request, env, person, now, job);
  }
  if (method === "POST" && route === "figure-edits") {
    if (!outputReady(job)) return detail(409, DETAILS.surface);
    const parsed = batchEditSchema.safeParse(await request.json().catch(() => null));
    if (!parsed.success) return detail(422, "Invalid figure edits");
    const changes = new Set((await figureChanges(env, job)).filter(change => change.review_status === "kept" || change.review_status === "pending_review").map(change => change.id));
    if (!parsed.data.edits.every(edit => changes.delete(edit.change_id))) return detail(409, DETAILS.stale);
    const result = await jobBoard(env).queueReview(person.subject, job.id, parsed.data, person.gatewayJwt, person.gatewayExpiresAt, now);
    return result.ok ? json({ job_status: "processing" }) : detail(result.status, result.detail);
  }
  if (method === "POST" && rest[0] === "applied-changes" && rest.length === 3) {
    return changeAction(request, env, person, job, Number(rest[1]), rest[2] ?? "", now);
  }
  if (method === "POST" && rest[0] === "review-tasks" && (rest[2] === "resolve" || rest[2] === "reopen") && rest.length === 3) {
    return markTask(env, person, job, Number(rest[1]), rest[2], now);
  }
  return detail(405, "Method Not Allowed");
}

async function file(env: Env, job: JobRecord, name: string, disposition: string | null): Promise<Response> {
  const object = await env.FILES.get(fileKey(job, name));
  if (object === null) return detail(404, "File not found");
  const headers = new Headers({ "cache-control": "private, no-store" });
  object.writeHttpMetadata(headers);
  headers.set("x-content-type-options", "nosniff");
  if (name === DOCUMENT_HTML_FILE || name === "report.html") {
    headers.set("content-type", "text/html; charset=utf-8");
    headers.set("content-security-policy", "default-src 'none'; img-src data:; style-src 'unsafe-inline'");
  } else if (name.startsWith("figures/") || name.startsWith("previews/")) {
    headers.set("content-security-policy", "sandbox; default-src 'none'");
  }
  if (disposition !== null) headers.set("content-disposition", disposition);
  return new Response(object.body, { headers });
}

/** What a visit brings for the person's waiting PDFs. */
function signIn({ gatewayJwt, gatewayExpiresAt }: Person): SignIn {
  return { gatewayJwt, gatewayExpiresAt };
}

async function listJobs(request: Request, env: Env, person: Person): Promise<Response> {
  const status = new URL(request.url).searchParams.get("status");
  const records = (await jobBoard(env).listJobs(person.subject, signIn(person))).filter((job) => status === null || job.status === status);
  const listed = await Promise.all(records.map((job) => jobResponse(env, job, false)));
  // Asking for what needs fixes leaves out what a person has already been through.
  const jobs = status === "manual_remediation" ? listed.filter((job) => job["issues_resolved"] !== true) : listed;
  const signInEnding = credentialEligibility("process", person.gatewayJwt, person.gatewayExpiresAt, Date.now()) !== "queue_eligible";
  return json({ jobs, total: jobs.length, sign_in_ending: signInEnding });
}

/**
 * What is left of the person's model budget, and the pages their PDFs still
 * have to spend it on. For showing only: the Gateway decides what may run. Its
 * figure can lag, and when there is none the page says nothing about money.
 */
async function budget(env: Env, person: Person): Promise<Response> {
  const read = async () => {
    const response = await env.GATEWAY.fetch(
      new Request(`${env.CAIL_API_BASE}/v1/quota`, {
        headers: { "x-cail-identity-jwt": person.gatewayJwt },
        signal: AbortSignal.timeout(QUOTA_READ_MS),
      }),
    );
    return response.ok ? quotaSchema.parse(await response.json()) : null;
  };
  const [quota, pages] = await Promise.all([read().catch(() => null), jobBoard(env).pagesUnderWay(person.subject)]);
  return json({
    limit_usd: quota === null ? null : quota.limit / 1e6,
    remaining_usd: quota === null ? null : quota.estimated_remaining / 1e6,
    pages_under_way: pages,
  });
}

async function downloadBatchReport(env: Env, person: Person, now: number): Promise<Response> {
  const jobs = (await jobBoard(env).listJobs(person.subject)).filter(outputReady);
  const parts: BatchParts[] = [];
  for (const job of jobs) {
    const part = await readView(env, job, "views/batch-parts.json", batchPartsSchema);
    if (part !== null) parts.push(part);
  }
  const html = batchReport(parts, new Date(now));
  if (html === null) return detail(404, "No completed jobs to report on");
  return new Response(html, {
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "private, no-store",
      "content-disposition": 'attachment; filename="batch_accessibility_report.html"',
    },
  });
}

/** Read the first bytes of a stream while passing all of it on. */
async function readHead(reader: ReadableStreamDefaultReader<Uint8Array>, size: number): Promise<Uint8Array> {
  const chunks: Uint8Array[] = [];
  let length = 0;
  while (length < size) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    length += value.length;
  }
  const head = new Uint8Array(length);
  let offset = 0;
  for (const chunk of chunks) {
    head.set(chunk, offset);
    offset += chunk.length;
  }
  return head;
}

async function upload(request: Request, env: Env, person: Person, now: number, repairJob?: JobRecord): Promise<Response> {
  const filename = safeFilename(new URL(request.url).searchParams.get("filename") ?? "");
  if (!filename.toLowerCase().endsWith(".pdf")) return detail(400, `File '${filename}' is not a PDF`);
  const declared = request.headers.get("content-length");
  if (declared === null) return detail(411, "Content-Length required");
  const length = Number(declared);
  if (!Number.isInteger(length) || length <= 0 || request.body === null) return detail(400, "File is empty");
  if (length > MAX_UPLOAD_BYTES) return detail(413, "File too large");
  // Turning the model-led version off sends every upload that doesn't name it the other way.
  const usual = env.MODEL_LED_JOBS === "on" ? "model_led" : "standard";
  const pipeline = pipelineSchema.safeParse(new URL(request.url).searchParams.get("pipeline") ?? usual);
  if (!pipeline.success) return detail(422, "Unknown pipeline");
  if (pipeline.data === "model_led" && env.MODEL_LED_JOBS !== "on") return detail(409, DETAILS.newVersionOff);

  // A wrong or missing count only makes the budget warning less exact.
  const pages = z.coerce.number().int().min(1).max(100_000).safeParse(new URL(request.url).searchParams.get("pages"));

  const board = jobBoard(env);
  const admitted = await board.admit(person.subject, person.gatewayExpiresAt, now);
  if (!admitted.ok) return refused(admitted.reason);

  const reader = request.body.getReader();
  const head = await readHead(reader, 5);
  if (head.length === 0) return detail(400, "File is empty");
  if (new TextDecoder().decode(head.subarray(0, 5)) !== "%PDF-") return detail(400, "File is not a valid PDF");

  const id = crypto.randomUUID();
  const key = repairJob ? `jobs/${repairJob.id}/repairs/${id}/input.pdf` : `jobs/${id}/input.pdf`;
  const reserved = await board.reserveUpload(id, Date.now(), person.subject, person.gatewayExpiresAt, repairJob?.id);
  if (!reserved.ok) return refused(reserved.reason);
  const stream = new FixedLengthStream(length);
  const writer = stream.writable.getWriter();
  const pump = (async () => {
    try {
      await writer.write(head);
      let renewed = Date.now();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        await writer.write(value);
        // A large PDF on a slow connection outlasts one reservation period.
        if (Date.now() - renewed >= UPLOAD_RENEW_MS) {
          renewed = Date.now();
          if (!(await board.renewUpload(id, renewed))) throw new Error("upload reservation expired");
        }
      }
      await writer.close();
    } catch (error) {
      await Promise.allSettled([writer.abort(error)]);
      throw error;
    }
  })();
  const store = env.FILES.put(key, stream.readable, { httpMetadata: { contentType: "application/pdf" } }).catch(async (error) => {
    await Promise.allSettled([reader.cancel(error), writer.abort(error)]);
    throw error;
  });
  // Do not release the durable in-flight locator until both sides have stopped.
  const transfers = await Promise.allSettled([store, pump]);
  if (transfers.some((result) => result.status === "rejected")) {
    await board.abandonUpload(id, Date.now(), repairJob?.id);
    return detail(400, "The upload did not finish. Try again.");
  }

  try {
    // Storing the last bytes can take a while; admission needs a live reservation.
    await board.renewUpload(id, Date.now());
    const stored = await board.markUploadStored(id);
    if (!stored.ok) {
      await board.abandonUpload(id, Date.now(), repairJob?.id);
      return detail(stored.status, stored.detail);
    }
    if (repairJob) {
      const updated_at = new URL(request.url).searchParams.get("updated_at") ?? "";
      const action = { type: "check_repair", upload_id: id, updated_at } as const;
      const queued = await board.queueReview(person.subject, repairJob.id, action, person.gatewayJwt, person.gatewayExpiresAt, Date.now());
      if (queued.ok) return json({ job_status: "processing" });
      await board.abandonUpload(id, Date.now(), repairJob?.id);
      return detail(queued.status, queued.detail);
    }
    const created = await board.createJob({
      id,
      owner: person.subject,
      originalFilename: filename,
      fileSizeBytes: length,
      pipeline: pipeline.data,
      pages: pages.success ? pages.data : null,
      gatewayJwt: person.gatewayJwt,
      gatewayExpiresAt: person.gatewayExpiresAt,
      now: Date.now(),
    });
    if (!created.admission.ok || created.record === null) {
      await board.abandonUpload(id, Date.now());
      return refused(created.admission.ok ? "global" : created.admission.reason);
    }
    return json({ jobs: [await jobResponse(env, created.record, true)] }, 201);
  } catch {
    await board.abandonUpload(id, Date.now(), repairJob?.id);
    return detail(503, "The upload could not be saved. Try again.");
  }
}

function refused(reason: "per_person" | "global" | "sign_in_ending" | "upload_expired"): Response {
  if (reason === "per_person") return detail(429, DETAILS.perPerson);
  if (reason === "global") return detail(503, DETAILS.global);
  if (reason === "upload_expired") return detail(400, DETAILS.uploadExpired);
  return detail(401, DETAILS.signInEnding);
}

function findChange(changes: AppliedChange[], id: number): AppliedChange | null {
  return changes.find((change) => change.id === id) ?? null;
}

async function changeAction(
  request: Request,
  env: Env,
  person: Person,
  job: JobRecord,
  changeId: number,
  verb: string,
  now: number,
): Promise<Response> {
  if (!["keep", "undo", "revise", "edit"].includes(verb)) return detail(404, "Not Found");
  if (!outputReady(job)) return detail(409, DETAILS.surface);
  const change =
    findChange(await appliedChanges(env, job), changeId) ?? findChange(await figureChanges(env, job), changeId);
  if (change === null) return detail(404, "Applied change not found");
  const board = jobBoard(env);

  if (verb === "edit") {
    if (change.review_status !== "pending_review" && change.review_status !== "kept") return detail(409, DETAILS.stale);
  } else if (change.review_status !== "pending_review") {
    return detail(409, DETAILS.stale);
  }

  if (verb === "keep") {
    const updated = await board.setOverride(person.subject, job.id, "changes", changeId, now);
    return json({ status: "kept", message: "Kept this figure decision.", job_status: updated?.status ?? job.status });
  }

  let action: ReviewAction = { type: "undo", change_id: changeId };
  if (verb === "revise" || verb === "edit") {
    if (change.change_type !== "figure_semantics") {
      return detail(400, `This change type cannot be ${verb === "edit" ? "edited" : "revised"} in the app.`);
    }
  }
  if (verb === "revise") {
    const body = reviseRequestSchema.safeParse(await request.json().catch(() => null));
    if (!body.success) return detail(422, "Invalid request body");
    const feedback = body.data?.feedback?.trim();
    action = feedback ? { type: "revise", change_id: changeId, feedback } : { type: "revise", change_id: changeId };
  }
  if (verb === "edit") {
    const body = editRequestSchema.safeParse(await request.json().catch(() => null));
    if (!body.success) return detail(422, "Invalid request body");
    const text = body.data.text.trim();
    if (text === "") return detail(400, "Alt text cannot be empty.");
    action = { type: "edit", change_id: changeId, text };
  }

  const queued = await board.queueReview(person.subject, job.id, action, person.gatewayJwt, person.gatewayExpiresAt, now);
  if (!queued.ok) return detail(queued.status, queued.detail);
  const reply = ACTION_REPLIES[action.type];
  return json({ ...reply, job_status: "processing" });
}

/** Mark an issue as resolved, or put it back. */
async function markTask(env: Env, person: Person, job: JobRecord, taskId: number, verb: "resolve" | "reopen", now: number): Promise<Response> {
  if (!outputReady(job)) return detail(409, DETAILS.surface);
  const task = (await reviewTasks(env, job)).find((candidate) => candidate.id === taskId);
  if (task === undefined) return detail(404, "Review task not found");
  const resolving = verb === "resolve";
  if ((task.status === "resolved") === resolving) return detail(409, resolving ? "This issue is already resolved." : "This issue is already open.");
  const updated = await jobBoard(env).setOverride(person.subject, job.id, resolving ? "tasks" : "reopened", taskId, now);
  return json({
    status: resolving ? "resolved" : "pending_review",
    message: resolving ? "Marked this issue as resolved." : "Reopened this issue.",
    job_status: updated?.status ?? job.status,
  });
}
