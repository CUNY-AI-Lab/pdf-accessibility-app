/**
 * The runner's API at /pdf-accessibility/runner, reached through Doorway's
 * public route. Every call carries the host credential (x-pdf-runner-token);
 * calls about a task carry its lease (x-pdf-job-token), which is also the
 * credential for that job's model relay. Lease problems answer 409 and an
 * unknown job 404, which the runner treats as a lost task.
 */
import { z } from "zod";
import {
  claimRequestSchema,
  completeRequestSchema,
  failRequestSchema,
  isRunnerFileName,
  progressEventSchema,
} from "./contract";
import { type Env, jobBoard } from "./env";
import { detail, json, noContent, sameSecret } from "./http";
import { readBudget } from "./quota";

export const RUNNER_TOKEN_HEADER = "x-pdf-runner-token";
export const JOB_TOKEN_HEADER = "x-pdf-job-token";
export const CONVERSATION_HEADER = "x-pdf-conversation";
/** On a refusal for money: what the person had left, for the runner to tell them which limit it was. */
export const BUDGET_LEFT_HEADER = "x-pdf-budget-left-usd";
const MAX_RUNNER_FILE_BYTES = 500 * 1024 * 1024;
const RELAYED_HEADERS = ["content-type", "retry-after", "x-should-retry"];

function leaseLost(): Response {
  const response = detail(409, "This task is no longer held by the runner");
  response.headers.set("x-pdf-runner-error", "lease_lost");
  return response;
}

/** No more model calls for this PDF. The task is still the runner's, to finish with what it has. */
function outOfTime(): Response {
  return Response.json(
    { error: { code: "job_time_limit", message: "The time for model calls about this PDF is over." } },
    { status: 429, headers: { "x-should-retry": "false" } },
  );
}

export async function handleRunner(request: Request, env: Env, path: string): Promise<Response> {
  if (!(await sameSecret(request.headers.get(RUNNER_TOKEN_HEADER) ?? "", env.RUNNER_TOKEN))) {
    const response = detail(401, "Runner credential required");
    response.headers.set("x-pdf-runner-error", "runner_auth");
    return response;
  }
  const now = Date.now();
  const board = jobBoard(env);
  const parts = path.split("/").filter((part) => part !== "");

  if (parts.length === 1 && parts[0] === "claim" && request.method === "POST") {
    const body = claimRequestSchema.safeParse(await request.json().catch(() => null));
    if (!body.success) return detail(422, "Invalid claim");
    const task = await board.claim(now, body.data.review_actions ?? []);
    if (task === null) return noContent();
    console.log(JSON.stringify({ event: "task_claimed", job: task.job_id, kind: task.kind, attempt: task.attempt, attempt_id: task.attempt_id, runner: body.data.runner }));
    return new Response(JSON.stringify({ task }), {
      headers: { "content-type": "application/json", "cache-control": "no-store" },
    });
  }

  if (parts[0] !== "tasks" || parts.length < 3) return detail(404, "Not Found");
  const jobId = parts[1] ?? "";
  const lease = request.headers.get(JOB_TOKEN_HEADER) ?? "";
  if (lease === "") return leaseLost();
  const action = parts.slice(2).join("/");

  if (action === "v1/chat/completions" && request.method === "POST") {
    const allowed = await board.authorizeRelay(jobId, lease, now);
    if ("refused" in allowed) return allowed.refused === "lease_lost" ? leaseLost() : outOfTime();
    // The Gateway's own limit. A conversation about a page holds many pictures of it.
    const limit = 16 * 1024 * 1024;
    const reader = request.body?.getReader();
    if (!reader) return detail(400, "Missing model request");
    const decoder = new TextDecoder();
    let body = "";
    let received = 0;
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      received += chunk.value.byteLength;
      if (received > limit) {
        await reader.cancel();
        return detail(413, "Model request too large");
      }
      body += decoder.decode(chunk.value, { stream: true });
    }
    body += decoder.decode();
    let parsed: unknown;
    try { parsed = JSON.parse(body); } catch { return detail(400, "Invalid model request"); }
    const payload = z.object({ model: z.string() }).safeParse(parsed);
    if (!payload.success || !(env.PDF_RELAY_MODELS ?? "inkling-2-small").split(",").includes(payload.data.model)) return detail(403, "Model unavailable for PDF processing");
    const asked = new Headers({ "content-type": "application/json", "x-cail-identity-jwt": allowed.jwt });
    // Requests that name the same conversation reach the same copy of the model,
    // which charges less for what it has already read.
    const conversation = request.headers.get(CONVERSATION_HEADER);
    if (conversation !== null) asked.set("x-cail-session-id", conversation);
    const upstream = await env.GATEWAY.fetch(
      new Request(`${env.CAIL_API_BASE}/v1/chat/completions`, {
        method: "POST",
        headers: asked,
        body,
      }),
    );
    const headers = new Headers({ "cache-control": "no-store" });
    for (const name of RELAYED_HEADERS) {
      const value = upstream.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    if (upstream.status === 429 && upstream.headers.get("x-should-retry") === "false") {
      // The Gateway has one answer for the person's own limit and the Lab's.
      const left = await readBudget(env, allowed.jwt);
      if (left !== null) headers.set(BUDGET_LEFT_HEADER, String(left.remainingUsd));
    }
    return new Response(upstream.body, { status: upstream.status, headers });
  }

  if (action === "release" && request.method === "POST") return await board.release(jobId, lease, now) ? noContent() : leaseLost();

  if (action === "progress" && request.method === "POST") {
    const event = progressEventSchema.safeParse(await request.json().catch(() => null));
    if (!event.success) return detail(422, "Invalid progress event");
    const progress = await board.progress(jobId, lease, JSON.stringify(event.data), now);
    return progress.ok ? json({ ok: true }) : detail(progress.status, progress.detail);
  }

  if (action === "complete" && request.method === "POST") {
    const result = completeRequestSchema.safeParse(await request.json().catch(() => null));
    if (!result.success) return detail(422, "Completion requires a defined terminal job status or review_refused");
    const completed = await board.complete(jobId, lease, JSON.stringify(result.data), now);
    return completed.ok ? noContent() : detail(completed.status, completed.detail);
  }

  if (action === "fail" && request.method === "POST") {
    const failure = failRequestSchema.safeParse(await request.json().catch(() => null));
    if (!failure.success) return detail(422, "Invalid failure");
    return (await board.fail(jobId, lease, failure.data.error, now, failure.data.failure ?? null)) ? noContent() : leaseLost();
  }

  const held = await board.checkLease(jobId, lease, now, true);
  if (held === null) return leaseLost();

  if (action === "repair" && request.method === "GET" && held.repairUpload) {
    const object = await env.FILES.get(`jobs/${jobId}/repairs/${held.repairUpload}/input.pdf`);
    return object ? new Response(object.body) : detail(404, "Repair upload missing");
  }
  if ((action === "input" || action === "state") && request.method === "GET") {
    const key = action === "input" ? `jobs/${jobId}/input.pdf` : `jobs/${jobId}/r${held.rev}/state.tar.gz`;
    if (action === "state" && !held.hasState) return detail(404, "This job has no saved state");
    const object = await env.FILES.get(key);
    if (object === null) return detail(404, "File not found");
    return new Response(object.body, { headers: { "content-type": "application/octet-stream" } });
  }

  if (parts[2] === "files" && request.method === "PUT") {
    const name = parts.slice(3).join("/");
    if (!isRunnerFileName(name)) return detail(400, "Unexpected file name");
    // R2 needs the length up front; Doorway passes it on only when the
    // runner sent it.
    const declared = request.headers.get("content-length");
    if (declared === null || request.body === null) return detail(411, "Content-Length required");
    const length = Number(declared);
    if (!Number.isInteger(length) || length < 1 || length > MAX_RUNNER_FILE_BYTES) {
      return detail(413, "File empty or too large");
    }
    const write = await board.beginArtifactUpload(jobId, lease, Date.now());
    if (write === null) return leaseLost();
    try {
      // First successful PUT wins. Retrying a partly successful publication
      // cannot replace a file that completion has already verified.
      await env.FILES.put(`jobs/${jobId}/r${held.nextRev}/${name}`, request.body, {
        onlyIf: { etagDoesNotMatch: "*" },
        httpMetadata: { contentType: request.headers.get("content-type") ?? "application/octet-stream" },
      });
    } finally {
      await board.endArtifactUpload(write, jobId, lease, Date.now(), held.nextRev);
    }
    return noContent();
  }
  return detail(404, "Not Found");
}
