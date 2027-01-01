import { canonicalTestSubject } from "@cuny-ai-lab/cail-identity/testing";
import { evictDurableObject, runInDurableObject, SELF } from "cloudflare:test";
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { JobBoard, LIMITS, MESSAGES } from "../src/board";
import { jobBoard } from "../src/env";
import { authenticate } from "../src/identity";
import { type PdfNotice, pdfNoticeSchema, sendNotice } from "../src/notices";
import {
  alice,
  api,
  bob,
  CHANGES,
  claim,
  createdJobId,
  finishedJob,
  finishProcess,
  job,
  jobSchema,
  ORIGIN,
  PDF,
  putFile,
  runner,
  sign,
  signedIn,
  TASKS,
  testKey,
  upload,
} from "./helpers";

const relayedSchema = z.object({
  seen: z.object({
    url: z.string(),
    credential: z.string(),
    authorization: z.string().nullable(),
    conversation: z.string().nullable(),
  }),
});

/** Set when a runner last asked for work. */
async function lastAsked(when: number): Promise<void> {
  await runInDurableObject(jobBoard(env), (_board, state) => {
    state.storage.sql.exec("UPDATE runner_contact SET asked_at = ?", when);
  });
}

beforeEach(async () => {
  await runInDurableObject(jobBoard(env), (_board, state) => {
    for (const table of ["jobs", "completions", "artifact_attempts", "cleanup", "uploads", "upload_writes", "notices"]) {
      state.storage.sql.exec(`DELETE FROM ${table}`);
    }
  });
  await lastAsked(Date.now());
  const stored = await env.FILES.list();
  if (stored.objects.length > 0) await env.FILES.delete(stored.objects.map((object) => object.key));
});

describe("sign-in", () => {
  it("refuses the API without Doorway's identity legs", async () => {
    const response = await api("/jobs", { as: new Headers() });
    expect(response.status).toBe(401);
  });

  it("refuses an app leg without the Gateway leg", async () => {
    const headers = await signedIn();
    headers.delete("x-cail-gateway-identity-jwt");
    expect((await api("/jobs", { as: headers })).status).toBe(401);
  });

  it("refuses a Gateway leg that belongs to someone else", async () => {
    const mine = await signedIn(alice);
    const theirs = await signedIn(bob);
    mine.set("x-cail-gateway-identity-jwt", theirs.get("x-cail-gateway-identity-jwt") ?? "");
    expect((await api("/jobs", { as: mine })).status).toBe(401);
  });

  it.each(["ML-DSA-87", "RS256"] as const)(
    "accepts %s legs from a key set holding both an ML-DSA and an RSA key",
    async (alg) => {
      expect((await api("/jobs", { as: await signedIn(alice, 24 * 3600, { alg }) })).status).toBe(200);
    },
  );

  it("refuses RS256 legs that name the ML-DSA key's kid, though their RSA key is trusted", async () => {
    // Signed by the trusted RSA key, so only the kid's algorithm refuses them.
    const headers = await signedIn(alice, 24 * 3600, { alg: "RS256", kid: testKey("ML-DSA-87").kid });
    expect((await api("/jobs", { as: headers })).status).toBe(401);
  });

  it("refuses writes from another origin", async () => {
    const response = await api("/jobs?filename=a.pdf", {
      method: "POST",
      headers: { origin: "https://evil.example", "content-length": String(PDF.length) },
      body: PDF,
    });
    expect(response.status).toBe(403);
  });

  it("refuses runner calls without the runner credential", async () => {
    const response = await runner("/claim", {
      method: "POST",
      headers: { "x-pdf-runner-token": "wrong" },
      body: JSON.stringify({ runner: "x" }),
    });
    expect(response.status).toBe(401);
  });
});

describe("identity key sets", () => {
  // authenticate() with the Worker's own env and a replaced key set, which
  // the fixed test bindings cannot vary.
  const keysOf = (kty: string) =>
    JSON.stringify({
      keys: z.object({ keys: z.array(z.object({ kty: z.string() }).loose()) })
        .parse(JSON.parse(env.CAIL_IDENTITY_JWKS))
        .keys.filter((key) => key.kty === kty),
    });

  async function signedInRequest(): Promise<Request> {
    return new Request(`${ORIGIN}/pdf-accessibility/api/jobs`, {
      headers: {
        "x-cail-identity-jwt": await sign("cail:pdf-accessibility", alice, 300),
        "x-cail-gateway-identity-jwt": await sign("cail:gateway", alice, 3600),
      },
    });
  }

  it("accepts ML-DSA legs whose key is only in CAIL_IDENTITY_JWKS_NEXT", async () => {
    const result = await authenticate(await signedInRequest(), {
      ...env,
      CAIL_IDENTITY_JWKS: keysOf("RSA"),
      CAIL_IDENTITY_JWKS_NEXT: keysOf("AKP"),
    });
    expect(result.ok && result.person.subject).toBe(alice);
  });

  it("answers 503 when CAIL_IDENTITY_JWKS_NEXT is set but empty", async () => {
    const result = await authenticate(await signedInRequest(), { ...env, CAIL_IDENTITY_JWKS_NEXT: "" });
    expect(result.ok ? 200 : result.response.status).toBe(503);
  });
});

describe("uploads", () => {
  it("accepts a PDF and queues it", async () => {
    const id = await createdJobId(await upload());
    const created = await job(id);
    expect(created.status).toBe("queued");
    expect(created.original_filename).toBe("syllabus.pdf");
    expect(created.steps.every((step) => step.status === "pending")).toBe(true);
    const stored = await env.FILES.get(`jobs/${id}/input.pdf`);
    expect(new Uint8Array(await (stored ?? new Response("")).arrayBuffer())).toEqual(PDF);
  });

  it("refuses bytes that are not a PDF and stores nothing", async () => {
    const response = await upload(undefined, "fake.pdf", new TextEncoder().encode("hello world"));
    expect(response.status).toBe(400);
    expect((await env.FILES.list({ prefix: "jobs/" })).objects).toHaveLength(0);
  });

  it("takes a whole batch from one person, up to a limit that is theirs alone", async () => {
    const person = await signedIn();
    for (let i = 0; i < LIMITS.activePerPerson; i += 1) expect((await upload(person)).status).toBe(201);
    expect((await upload(person)).status).toBe(429);
    expect((await upload(await signedIn(bob))).status).toBe(201);
  });

  it("refuses work when the Gateway leg is about to expire", async () => {
    const ending = async (seconds: number) => z.object({ sign_in_ending: z.boolean() }).parse(await (await api("/jobs", { as: await signedIn(alice, seconds) })).json()).sign_in_ending;
    expect(await ending(30 * 60)).toBe(true);
    expect(await ending(2 * 3600)).toBe(false);
    const response = await upload(await signedIn(alice, 30 * 60));
    expect(response.status).toBe(401);
  });

  it("keeps each person's jobs to themselves", async () => {
    const id = await createdJobId(await upload());
    const asBob = await signedIn(bob);
    expect((await api(`/jobs/${id}`, { as: asBob })).status).toBe(404);
    expect((await api(`/jobs/${id}`, { method: "DELETE", as: asBob, headers: { origin: ORIGIN } })).status).toBe(404);
    const listed = await (await api("/jobs", { as: asBob })).json();
    expect(listed).toMatchObject({ jobs: [], total: 0 });
  });
});

describe("the budget", () => {
  const read = async (as?: Headers) => (await api("/budget", as === undefined ? {} : { as })).json();

  it("shows what is left, and the pages still to be spent on", async () => {
    await createdJobId(await upload(undefined, "a.pdf", PDF, "&pages=12"));
    await createdJobId(await upload(undefined, "b.pdf", PDF, "&pages=30"));
    await createdJobId(await upload(undefined, "uncounted.pdf", PDF, "&pages=lots"));
    await createdJobId(await upload(await signedIn(bob), "c.pdf", PDF, "&pages=7"));
    expect(await read()).toEqual({ limit_usd: 5, remaining_usd: 3.75, pages_under_way: 42 });
    const task = await claim();
    await runner(`/tasks/${task?.job_id}/fail`, { method: "POST", lease: task?.lease ?? "", body: JSON.stringify({ error: "stopped" }) });
    expect(await read()).toMatchObject({ pages_under_way: 30 });
  });

  it("answers without a figure when the Gateway has none", async () => {
    expect(await read(await signedIn(bob))).toEqual({ limit_usd: null, remaining_usd: null, pages_under_way: 0 });
  });
});

describe("a runner image from before the old pipeline was removed", () => {
  it("is told to work as today's does", async () => {
    await createdJobId(await upload());
    const answer = await runner("/claim", { method: "POST", body: JSON.stringify({ runner: "put-back" }) });
    // What such an image reads from a claim; without it, it runs its old pipeline.
    const { task } = z.object({ task: z.object({ pipeline: z.string().default("standard") }) }).parse(await answer.json());
    expect(task.pipeline).toBe("model_led");
  });
});

describe("the job list", () => {
  it("lists a day of jobs whose step results together pass the RPC limit", async () => {
    const id = await createdJobId(await upload());
    // About 1 MB of results per job: audits grow with the document.
    const steps = ["classify", "structure", "tagging"].map((step_name) => ({
      step_name, status: "complete", started_at: null, completed_at: null, error: null,
      result: { audit: "x".repeat(350_000) },
    }));
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET status = 'complete', steps_json = ?, task_kind = NULL, task_state = NULL WHERE id = ?",
        JSON.stringify(steps), id);
      for (let copy = 1; copy < 40; copy++) {
        state.storage.sql.exec(
          `INSERT INTO jobs (id, owner, original_filename, file_size_bytes, status, created_at, updated_at, steps_json)
           SELECT ?, owner, original_filename, file_size_bytes, status, created_at - ?, updated_at, steps_json FROM jobs WHERE id = ?`,
          crypto.randomUUID(), copy, id);
      }
    });
    const listed = z.object({ jobs: z.array(jobSchema), total: z.number() }).parse(await (await api("/jobs")).json());
    expect(listed.total).toBe(40);
    for (const listedJob of listed.jobs) {
      expect(listedJob.steps.map((step) => [step.step_name, step.result])).toEqual(
        [["classify", null], ["structure", null], ["tagging", null]]);
    }
    // One job's detail still carries its results.
    expect((await job(id)).steps[1]?.result).toEqual(steps[1]?.result);
  });
});

describe("the runner", () => {
  it("takes turns between people, in the order of the places it shows them", async () => {
    const alice1 = await createdJobId(await upload());
    const alice2 = await createdJobId(await upload());
    const alice3 = await createdJobId(await upload());
    const bob1 = await createdJobId(await upload(await signedIn(bob)));
    await runInDurableObject(jobBoard(env), (_board, state) => {
      for (const [order, id] of [alice1, alice2, alice3, bob1].entries()) {
        state.storage.sql.exec("UPDATE jobs SET task_queued_at = ? WHERE id = ?", 1_000 + order, id);
      }
    });
    const asBob = await signedIn(bob);
    const places = async () => [(await job(alice1)).ahead, (await job(bob1, asBob)).ahead, (await job(alice2)).ahead, (await job(alice3)).ahead];
    // Bob asked last, but his first file goes before Alice's second.
    expect(await places()).toEqual([0, 1, 2, 3]);
    expect((await claim())?.job_id).toBe(alice1);
    expect(await places()).toEqual([null, 0, 1, 2]);
    expect((await claim())?.job_id).toBe(bob1);
    expect((await claim())?.job_id).toBe(alice2);
    expect((await claim())?.job_id).toBe(alice3);
    expect(await places()).toEqual([null, null, null, null]);
    const listed = z.object({ jobs: z.array(jobSchema) }).parse(await (await api("/jobs")).json());
    expect(listed.jobs.map(({ ahead }) => ahead)).toEqual([null, null, null]);
  });

  it("gives an interrupted job its place back", async () => {
    const first = await createdJobId(await upload());
    const second = await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), (_board, state) => {
      for (const [order, id] of [first, second].entries()) state.storage.sql.exec("UPDATE jobs SET task_queued_at = ? WHERE id = ?", 1_000 + order, id);
    });
    const task = await claim();
    expect(task?.job_id).toBe(first);
    expect((await runner(`/tasks/${first}/release`, { method: "POST", lease: task?.lease ?? "" })).status).toBe(204);
    expect([(await job(first)).ahead, (await job(second)).ahead]).toEqual([0, 1]);
    expect((await claim())?.job_id).toBe(first);
  });

  it("works on one person's uploads a few at a time, and leaves places for other people", async () => {
    const mine: string[] = [];
    for (let i = 0; i <= LIMITS.uploadsPerPerson; i += 1) mine.push(await createdJobId(await upload(undefined, `${i}.pdf`)));
    const taken = [];
    for (let i = 0; i < LIMITS.uploadsPerPerson; i += 1) taken.push((await claim())?.job_id);
    expect(mine).toEqual(expect.arrayContaining(taken));
    expect(await claim()).toBeNull();
    const theirs = await createdJobId(await upload(await signedIn(bob), "theirs.pdf"));
    expect((await claim())?.job_id).toBe(theirs);
  });

  it("takes a job, relays its model calls as the person, and returns the result", async () => {
    const person = await signedIn();
    const id = await createdJobId(await upload(person));
    const task = await claim();
    expect(task?.job_id).toBe(id);
    if (task === null) return;
    expect(task.kind).toBe("process");
    expect(await claim()).toBeNull();
    expect((await job(id)).status).toBe("processing");

    const input = await runner(`/tasks/${id}/input`, { lease: task.lease });
    expect(new Uint8Array(await input.arrayBuffer())).toEqual(PDF);

    const progress = await runner(`/tasks/${id}/progress`, {
      method: "POST",
      lease: task.lease,
      body: JSON.stringify({ step: "classify", status: "running" }),
    });
    expect(progress.status).toBe(200);
    expect((await job(id)).steps.find((step) => step.step_name === "classify")?.status).toBe("running");

    const relayed = await runner(`/tasks/${id}/v1/chat/completions`, {
      method: "POST",
      lease: task.lease,
      body: JSON.stringify({ model: "qwen3-vl", messages: [] }),
    });
    expect(relayed.status).toBe(200);
    const { seen } = relayedSchema.parse(await relayed.json());
    expect(seen.url).toBe(`${ORIGIN}/v1/chat/completions`);
    expect(seen.authorization).toBeNull();
    expect(seen.credential).toBe(person.get("x-cail-gateway-identity-jwt"));
    expect(seen.conversation).toBeNull();

    const inConversation = await runner(`/tasks/${id}/v1/chat/completions`, {
      method: "POST",
      lease: task.lease,
      headers: { "x-pdf-conversation": "page-3" },
      body: JSON.stringify({ model: "qwen3-vl", messages: [] }),
    });
    expect(relayedSchema.parse(await inConversation.json()).seen.conversation).toBe("page-3");

    expect((await finishProcess(task)).status).toBe(204);
    const finished = await job(id);
    expect(finished.status).toBe("manual_remediation");
    expect(finished.page_count).toBe(4);

    const download = await api(`/jobs/${id}/download`);
    expect(download.status).toBe(200);
    expect(download.headers.get("content-disposition")).toContain("accessible_syllabus.pdf");
    expect(new TextDecoder().decode(await download.arrayBuffer())).toBe("%PDF-1.7 tagged");
    expect((await api(`/jobs/${id}/pages/2/preview`)).status).toBe(200);
    expect((await api(`/jobs/${id}/pages/3/preview`)).status).toBe(404);
    expect((await api(`/jobs/${id}/figures/0/image`)).status).toBe(200);
    const batch = await api("/jobs/download/batch-report.html");
    expect(await batch.text()).toContain('<div class="job-section">syllabus</div>');
  });

  it("passes the Gateway's refusal through unchanged", async () => {
    await upload();
    const task = await claim();
    if (task === null) throw new Error("no task");
    const refused = await runner(`/tasks/${task.job_id}/v1/chat/completions`, {
      method: "POST",
      lease: task.lease,
      body: JSON.stringify({ model: "budget-spent", messages: [] }),
    });
    expect(refused.status).toBe(429);
    expect(refused.headers.get("x-should-retry")).toBe("false");
    // The limit was not this person's: they have money left.
    expect(refused.headers.get("x-pdf-budget-left-usd")).toBe("3.75");
  });

  it("passes on a refusal for money when nobody can say what is left", async () => {
    await createdJobId(await upload(await signedIn(bob)));
    const task = await claim();
    const refused = await runner(`/tasks/${task?.job_id}/v1/chat/completions`, {
      method: "POST",
      lease: task?.lease ?? "",
      body: JSON.stringify({ model: "budget-spent", messages: [] }),
    });
    expect(refused.status).toBe(429);
    expect(refused.headers.has("x-pdf-budget-left-usd")).toBe(false);
  });

  it("stops model calls when their time is over, and still takes the finished file", async () => {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    const modelsEnd = (ms: number) => runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET deadline = ? WHERE id = ?", Date.now() + ms + LIMITS.finishMaxMs, id);
    });
    const ask = () => runner(`/tasks/${id}/v1/chat/completions`, {
      method: "POST",
      lease: task.lease,
      body: JSON.stringify({ model: "qwen3-vl", messages: [] }),
    });
    await modelsEnd(60_000);
    expect((await ask()).status).toBe(200);

    await modelsEnd(0);
    const refused = await ask();
    expect(refused.status).toBe(429);
    expect(refused.headers.get("x-should-retry")).toBe("false");
    expect(await refused.json()).toMatchObject({ error: { code: "job_time_limit" } });

    await jobBoard(env).sweep(Date.now());
    expect((await finishProcess(task)).status).toBe(204);
    expect((await job(id)).status).toBe("manual_remediation");
    expect((await api(`/jobs/${id}/download`)).status).toBe(200);
  });

  it("refuses a wrong lease, and refuses everything once the job is deleted", async () => {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    const wrong = await runner(`/tasks/${id}/v1/chat/completions`, {
      method: "POST",
      lease: "not-the-lease",
      body: JSON.stringify({ model: "m", messages: [] }),
    });
    expect(wrong.status).toBe(409);

    expect((await api(`/jobs/${id}`, { method: "DELETE", headers: { origin: ORIGIN } })).status).toBe(204);
    const after = await runner(`/tasks/${id}/progress`, { method: "POST", lease: task.lease, body: "{}" });
    expect(after.status).toBe(409);
    expect((await env.FILES.list({ prefix: `jobs/${id}/` })).objects).toHaveLength(0);
  });

  it("does not accept files outside the revision's names", async () => {
    await upload();
    const task = await claim();
    if (task === null) throw new Error("no task");
    const response = await runner(`/tasks/${task.job_id}/files/views/anything.json`, {
      method: "PUT",
      lease: task.lease,
      body: "x",
    });
    expect(response.status).toBe(400);
    expect((await env.FILES.list({ prefix: `jobs/${task.job_id}/r1/` })).objects).toHaveLength(0);
  });

  it("asks for the length of a file it would store", async () => {
    await upload();
    const task = await claim();
    if (task === null) throw new Error("no task");
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("{}"));
        controller.close();
      },
    });
    const response = await runner(`/tasks/${task.job_id}/files/views/report.json`, {
      method: "PUT",
      lease: task.lease,
      body: stream,
    });
    expect(response.status).toBe(411);
  });

  it("passes over a PDF whose owner's sign-in ran out, and gives it its place back when they return", async () => {
    const first = await createdJobId(await upload());
    const second = await createdJobId(await upload(await signedIn(bob)));
    const third = await createdJobId(await upload(await signedIn(bob)));
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET gateway_exp = ? WHERE id = ?", Date.now() + 5 * 60_000, first);
    });
    expect((await job(second, await signedIn(bob))).ahead).toBe(0);
    expect((await claim())?.job_id).toBe(second);
    // Half an hour is too little to replace a sign-in that still works, but this one does not.
    expect(await job(first, await signedIn(alice, 30 * 60))).toMatchObject({ status: "queued", ahead: 0 });
    expect((await claim())?.job_id).toBe(first);
    expect((await claim())?.job_id).toBe(third);
  });
});

describe("accessible HTML downloads", () => {
  const documentHtml = "<!doctype html><html lang=\"en\"><body><h1>Reviewed document</h1></body></html>";

  it.each(["complete", "manual_remediation"])("serves the owner's HTML with attachment and content-security headers for %s", async (status) => {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    expect((await finishProcess(task, status, documentHtml)).status).toBe(204);
    expect((await job(id)).has_html).toBe(true);
    // Headers must be enforced by the serving route, even if stored metadata
    // came from a runner that sent a different content type.
    await env.FILES.put(`jobs/${id}/r1/document.html`, documentHtml, {
      httpMetadata: { contentType: "application/octet-stream" },
    });
    const response = await api(`/jobs/${id}/download/document.html`);
    expect(response.status).toBe(200);
    expect(response.headers.get("content-type")).toBe("text/html; charset=utf-8");
    expect(response.headers.get("content-disposition")).toContain('attachment; filename="accessible_syllabus.html"');
    expect(response.headers.get("content-security-policy")).toBe("default-src 'none'; img-src data:; style-src 'unsafe-inline'");
    expect(response.headers.get("x-content-type-options")).toBe("nosniff");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(await response.text()).toBe(documentHtml);
    const asBob = await signedIn(bob);
    expect((await api(`/jobs/${id}/download/document.html`, { as: asBob })).status).toBe(404);
    expect((await api(`/jobs/${id}/download`, { as: asBob })).status).toBe(404);
  });

  it("accepts older runner completions without HTML and hides unlisted files", async () => {
    const id = await createdJobId(await upload());
    expect((await job(id)).has_html).toBe(false);
    const task = await claim();
    if (task === null) throw new Error("no task");
    expect((await putFile(task, "document.html", documentHtml, "text/html")).status).toBe(204);
    // The optional file is deliberately absent from the completed manifest.
    expect((await finishProcess(task, "complete")).status).toBe(204);
    expect((await job(id)).has_html).toBe(false);
    expect((await api(`/jobs/${id}/download/document.html`)).status).toBe(404);
    expect((await api(`/jobs/${id}/download`)).status).toBe(200);
  });

  it("returns 404 when a listed HTML object is missing", async () => {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    expect((await finishProcess(task, "complete", documentHtml)).status).toBe(204);
    await env.FILES.delete(`jobs/${id}/r1/document.html`);
    expect((await api(`/jobs/${id}/download/document.html`)).status).toBe(404);
    expect((await api(`/jobs/${id}/download`)).status).toBe(200);
  });

  it("drops the prior HTML when a reviewed revision has only a PDF", async () => {
    const id = await createdJobId(await upload());
    const first = await claim();
    if (first === null) throw new Error("no task");
    expect((await finishProcess(first, "manual_remediation", documentHtml)).status).toBe(204);
    expect((await job(id)).has_html).toBe(true);
    const edit = await api(`/jobs/${id}/applied-changes/1/edit`, {
      method: "POST",
      headers: { origin: ORIGIN, "content-type": "application/json" },
      body: JSON.stringify({ text: "Reviewed image description" }),
    });
    expect(edit.status).toBe(200);
    expect((await job(id)).has_html).toBe(false);
    expect((await api(`/jobs/${id}/download/document.html`)).status).toBe(404);
    const review = await claim();
    if (review === null) throw new Error("no review task");
    expect((await finishProcess(review)).status).toBe(204);
    expect((await job(id)).has_html).toBe(false);
    expect((await api(`/jobs/${id}/download/document.html`)).status).toBe(404);
    expect((await api(`/jobs/${id}/download`)).status).toBe(200);
    expect(await env.FILES.get(`jobs/${id}/r1/document.html`)).not.toBeNull();
    await jobBoard(env).sweep(Date.now() + 5 * 60_000 + 1);
    expect(await env.FILES.get(`jobs/${id}/r1/document.html`)).toBeNull();
  });
});

describe("leases and retention", () => {
  it("releases a task on its last attempt instead of failing it", async () => {
    const id = await createdJobId(await upload());
    await claim();
    await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1000);
    const second = await claim();
    if (second === null) throw new Error("no retry");
    expect(second.attempt).toBe(2);
    expect((await runner(`/tasks/${id}/release`, { method: "POST", lease: second.lease })).status).toBe(204);
    expect((await job(id)).status).toBe("queued");
    expect((await claim())?.attempt).toBe(2);
  });

  it.each([
    ["a kind of task it doesn't know", "task_kind = 'unknown'"],
    ["steps it can't read", "steps_json = '{}'"],
  ])("retires a job with %s, and still sweeps everyone else's", async (_damage, change) => {
    const broken = await createdJobId(await upload());
    const healthy = await createdJobId(await upload());
    const expired = await createdJobId(await upload());
    for (let taken = 0; taken < 2; taken += 1) expect(await claim()).not.toBeNull();
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec(`UPDATE jobs SET ${change} WHERE id = ?`, broken);
      state.storage.sql.exec("UPDATE jobs SET status = 'complete', task_kind = NULL, task_state = NULL, updated_at = 0 WHERE id = ?", expired);
    });
    await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1000);
    expect((await job(healthy)).status).toBe("queued");
    expect((await api(`/jobs/${expired}`)).status).toBe(404);
    expect(await job(broken)).toMatchObject({ status: "failed", error: MESSAGES.inconsistent });
    expect((await claim())?.job_id).toBe(healthy);
  });

  it("schedules the next sweep even when a sweep fails", async () => {
    await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), async (board, state) => {
      await state.storage.deleteAlarm();
      const failing = vi.spyOn(board, "sweep").mockRejectedValue(new Error("sweep failed"));
      try {
        await expect(board.alarm()).rejects.toThrow("sweep failed");
      } finally {
        failing.mockRestore();
      }
      expect(await state.storage.getAlarm()).not.toBeNull();
    });
  });

  it("keeps files waiting while no runner is at work, and says so until one is", async () => {
    const id = await createdJobId(await upload());
    expect((await job(id)).stalled).toBe(false);
    await lastAsked(Date.now() - LIMITS.leaseMs);
    // What it knows about runners outlives the object, which is put to sleep when idle.
    await evictDurableObject(jobBoard(env));
    expect(await job(id)).toMatchObject({ status: "queued", stalled: true });
    const listed = z.object({ jobs: z.array(jobSchema) }).parse(await (await api("/jobs")).json());
    expect(listed.jobs.map(({ stalled }) => stalled)).toEqual([true]);
    await jobBoard(env).sweep(Date.now() + 12 * 3600_000);
    expect((await claim())?.job_id).toBe(id);
    const next = await createdJobId(await upload());
    expect((await job(id)).stalled).toBe(false);
    expect((await job(next)).stalled).toBe(false);
  });

  it("counts a runner that is too busy to ask for work as at work", async () => {
    await upload();
    const waiting = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    await lastAsked(Date.now() - 2 * 3600_000);
    expect((await runner(`/tasks/${task.job_id}/progress`, { method: "POST", lease: task.lease, body: "{}" })).status).toBe(200);
    expect((await job(waiting)).stalled).toBe(false);
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET lease_expires = ? WHERE id = ?", Date.now() - 1, task.job_id);
    });
    expect((await job(waiting)).stalled).toBe(true);
  });

  it("retries a job whose runner went quiet once, then fails it", async () => {
    const id = await createdJobId(await upload());
    const board = jobBoard(env);
    const first = await claim();
    expect(first?.attempt).toBe(1);
    await board.sweep(Date.now() + LIMITS.leaseMs + 1000);
    expect((await job(id)).status).toBe("queued");

    const second = await claim();
    expect(second?.attempt).toBe(2);
    if (second === null) return;
    const stale = await runner(`/tasks/${id}/progress`, { method: "POST", lease: first?.lease ?? "", body: "{}" });
    expect(stale.status).toBe(409);
    await board.sweep(Date.now() + LIMITS.leaseMs + 1000);
    const failed = await job(id);
    expect(failed.status).toBe("failed");
    expect(failed.error).toBe(MESSAGES.interrupted);
  });

  it("deletes a job and its files after the retention period", async () => {
    const id = await createdJobId(await upload());
    const task = await claim();
    await runner(`/tasks/${id}/fail`, { method: "POST", lease: task?.lease ?? "", body: JSON.stringify({ error: "stopped" }) });
    await jobBoard(env).sweep(Date.now() + 47 * 60 * 60_000);
    expect((await api(`/jobs/${id}`)).status).toBe(200);
    await jobBoard(env).sweep(Date.now() + LIMITS.retentionMs + 1000);
    expect((await api(`/jobs/${id}`)).status).toBe(404);
    expect((await env.FILES.list({ prefix: `jobs/${id}/` })).objects).toHaveLength(0);
  });

  it("keeps a waiting PDF past the end of its sign-in, until its file would be deleted", async () => {
    const uploaded = Date.now();
    const shortly = await signedIn(alice, 2 * 3600);
    const id = await createdJobId(await upload(shortly));
    await job(id, await signedIn(alice, 24 * 3600));
    // An older sign-in does not take the newer one's place.
    await job(id, shortly);
    const board = jobBoard(env);
    expect(await runInDurableObject(board, (_board, state) =>
      state.storage.sql.exec<{ gateway_exp: number }>("SELECT gateway_exp FROM jobs WHERE id = ?", id).one().gateway_exp,
    )).toBeGreaterThan(uploaded + 23 * 3600_000);
    await board.sweep(uploaded + LIMITS.waitMaxMs - 60_000);
    expect(await job(id, shortly)).toMatchObject({ status: "queued", error: null });
    expect((await env.FILES.list({ prefix: `jobs/${id}/` })).objects).toHaveLength(1);
    await board.sweep(Date.now() + LIMITS.waitMaxMs);
    expect(await job(id)).toMatchObject({ status: "failed", error: MESSAGES.waitedTooLong });
  });

  it("does not count PDFs out of the line against everyone else's room", async () => {
    const id = await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), (board, state) => {
      const row = state.storage.sql.exec("SELECT * FROM jobs WHERE id = ?", id).one();
      const names = Object.keys(row);
      const copy = `INSERT INTO jobs (${names.join(", ")}) SELECT ${names.map((name) => (name === "id" ? "?" : name === "owner" ? "?" : name)).join(", ")} FROM jobs WHERE id = ?`;
      for (let n = 1; n < LIMITS.activeGlobal; n += 1) state.storage.sql.exec(copy, `copy-${n}`, `owner-${n}`, id);
      const later = Date.now() + 24 * 3600_000;
      expect(board.admit(bob, later, Date.now())).toEqual({ ok: false, reason: "global" });
      state.storage.sql.exec("UPDATE jobs SET gateway_exp = ? WHERE id = 'copy-1'", Date.now());
      expect(board.admit(bob, later, Date.now())).toEqual({ ok: true });
    });
  });
});

describe("the email when PDFs are done", () => {
  /** What Admission was asked to send, oldest call first. */
  async function asked(): Promise<PdfNotice[]> {
    const { objects } = await env.FILES.list({ prefix: "notices/" });
    objects.sort((a, b) => a.uploaded.getTime() - b.uploaded.getTime());
    return Promise.all(objects.map(async ({ key }) => pdfNoticeSchema.parse(await (await env.FILES.get(key))?.json())));
  }
  const uploadAsking = async (as?: Headers) => createdJobId(await upload(as, "syllabus.pdf", PDF, "&email=1"));
  async function end(status: string): Promise<void> {
    const task = await claim();
    if (task === null) throw new Error("no task");
    if (status === "failed") await runner(`/tasks/${task.job_id}/fail`, { method: "POST", lease: task.lease, body: JSON.stringify({ error: "stopped" }) });
    else await finishProcess(task, status);
  }

  it("is offered, and sent once for the whole batch when the last PDF ends", async () => {
    expect(await (await api("/options")).json()).toEqual({ email_when_done: true });
    for (let n = 0; n < 3; n += 1) await uploadAsking();
    await createdJobId(await upload());
    const board = jobBoard(env);
    const started = Date.now();
    await end("complete");
    await end("manual_remediation");
    await board.sendNotices(Date.now());
    expect(await asked()).toEqual([]);
    await end("failed");
    // The fourth PDF asked for no email, so it does not hold this one up.
    await board.sendNotices(Date.now());
    await board.sendNotices(Date.now());
    const [notice, ...more] = await asked();
    expect(more).toEqual([]);
    expect(notice).toMatchObject({ subject: alice, ready: 1, review: 1, failed: 1, working: 0, paused: 0, returnBy: null });
    const kept = Date.parse(notice?.downloadBy ?? "") - LIMITS.retentionMs;
    expect(kept).toBeGreaterThanOrEqual(started);
    expect(kept).toBeLessThanOrEqual(Date.now());
  });

  it("goes to nobody who did not ask for it", async () => {
    await createdJobId(await upload());
    await createdJobId(await upload(await signedIn(bob, 2 * 3600)));
    await end("complete");
    const later = Date.now() + 3 * 3600_000;
    await jobBoard(env).sweep(later);
    await jobBoard(env).sendNotices(later);
    expect(await asked()).toEqual([]);
  });

  it("goes only to the person whose PDFs ended", async () => {
    await uploadAsking();
    await uploadAsking(await signedIn(bob));
    await end("complete");
    await jobBoard(env).sendNotices(Date.now());
    expect((await asked()).map(({ subject }) => subject)).toEqual([alice]);
  });

  it("does not wait for a long batch once a finished PDF has used half its time", async () => {
    const lasting = await signedIn(alice, LIMITS.retentionMs / 1000);
    await uploadAsking(lasting);
    await uploadAsking(lasting);
    await end("complete");
    const board = jobBoard(env);
    await board.sendNotices(Date.now() + LIMITS.retentionMs / 2 - 60_000);
    expect(await asked()).toEqual([]);
    await board.sendNotices(Date.now() + LIMITS.retentionMs / 2);
    expect(await asked()).toMatchObject([{ ready: 1, working: 1 }]);
    await end("complete");
    await board.sendNotices(Date.now());
    expect(await asked()).toMatchObject([{ ready: 1, working: 1 }, { ready: 1, working: 0 }]);
  });

  it("says once that PDFs are on hold when their sign-in ends", async () => {
    const uploaded = Date.now();
    await uploadAsking(await signedIn(alice, 2 * 3600));
    const board = jobBoard(env);
    const later = uploaded + 3 * 3600_000;
    await board.sweep(later);
    await board.sendNotices(later);
    await board.sendNotices(later + 60_000);
    const notices = await asked();
    expect(notices).toMatchObject([{ ready: 0, failed: 0, working: 0, paused: 1, downloadBy: null }]);
    expect(Date.parse(notices[0]?.returnBy ?? "")).toBeGreaterThanOrEqual(uploaded + LIMITS.waitMaxMs);
  });

  it("is tried again with the same request until Admission takes it", async () => {
    await uploadAsking();
    await end("complete");
    await env.FILES.put("refuse-notices", "");
    const board = jobBoard(env);
    const now = Date.now();
    await board.sendNotices(now);
    await env.FILES.delete("refuse-notices");
    await board.sendNotices(now + 59 * 60_000);
    expect(await asked()).toHaveLength(1);
    await board.sendNotices(now + 3600_000);
    await board.sendNotices(now + 2 * 3600_000);
    const [first, second, ...more] = await asked();
    expect(second).toEqual(first);
    expect(more).toEqual([]);
  });

  it("does not wait for an answer that never comes", async () => {
    const wait = vi.spyOn(scheduler, "wait").mockResolvedValue(undefined);
    const notice = { subject: alice, requestId: crypto.randomUUID(), ready: 1, review: 0, failed: 0, working: 0, paused: 0, downloadBy: new Date().toISOString(), returnBy: null };
    expect(await sendNotice({ sendPdfNotice: () => new Promise(() => undefined) }, notice)).toMatchObject({ done: false });
    wait.mockRestore();
  });

  it("is given up when the PDFs it is about are gone", async () => {
    await uploadAsking();
    await end("complete");
    await env.FILES.put("refuse-notices", "");
    const board = jobBoard(env);
    await board.sendNotices(Date.now());
    await env.FILES.delete("refuse-notices");
    await board.sendNotices(Date.now() + LIMITS.retentionMs);
    expect(await asked()).toHaveLength(1);
  });

  it("is sent by the alarm, which stays set while one waits", async () => {
    const id = await uploadAsking();
    await end("complete");
    await env.FILES.put("refuse-notices", "");
    await runInDurableObject(jobBoard(env), async (board, state) => {
      await board.alarm();
      state.storage.sql.exec("DELETE FROM jobs WHERE id = ?", id);
      await state.storage.deleteAlarm();
      await board.alarm();
      expect(await state.storage.getAlarm()).not.toBeNull();
    });
    expect(await asked()).toHaveLength(1);
  });
});

describe("review", () => {
  async function reviewable(): Promise<string> {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    await finishProcess(task);
    return id;
  }

  it("keeps a change at once and re-renders the views with it", async () => {
    const id = await reviewable();
    const kept = await api(`/jobs/${id}/applied-changes/1/keep`, { method: "POST", headers: { origin: ORIGIN } });
    expect(kept.status).toBe(200);
    expect(await (await api(`/jobs/${id}/applied-changes`)).json()).toEqual([]);
    const again = await api(`/jobs/${id}/applied-changes/1/keep`, { method: "POST", headers: { origin: ORIGIN } });
    expect(again.status).toBe(409);

    const sync = await claim();
    expect(sync?.kind).toBe("sync");
    expect(sync?.overrides.changes).toEqual({ "1": "kept" });
    expect((await job(id)).status).toBe("manual_remediation");
  });

  it("lets the runner's later view replace a status it has already applied", async () => {
    const id = await reviewable();
    await api(`/jobs/${id}/applied-changes/1/keep`, { method: "POST", headers: { origin: ORIGIN } });
    const sync = await claim();
    if (sync === null) throw new Error("no sync task");
    expect(sync.overrides_version).toBe(1);
    // The runner applied the keep, then (say) an edit marked the change undone.
    const undone = [{ ...CHANGES[0], review_status: "undone" }];
    await putFile(sync, "views/figure-changes.json", JSON.stringify(undone), "application/json");
    const done = await runner(`/tasks/${id}/complete`, {
      method: "POST",
      lease: sync.lease,
      body: JSON.stringify({
        job: finishedJob("manual_remediation"),
        figures: [],
        previews: [],
        files: ["views/figure-changes.json"],
        has_state: false,
        overrides_version: sync.overrides_version,
      }),
    });
    expect(done.status).toBe(204);
    const figures = z.array(z.object({ review_status: z.string() })).parse(await (await api(`/jobs/${id}/figure-changes`)).json());
    expect(figures[0]?.review_status).toBe("undone");
  });

  const mark = (id: string, task: number, verb: "resolve" | "reopen") =>
    api(`/jobs/${id}/review-tasks/${task}/${verb}`, { method: "POST", headers: { origin: ORIGIN } });
  async function taskStatuses(id: string): Promise<string[]> {
    return z.array(z.object({ status: z.string() })).parse(await (await api(`/jobs/${id}/review-tasks`)).json()).map((task) => task.status);
  }

  it("resolves a task once, and reopens it", async () => {
    const id = await reviewable();
    expect((await mark(id, 7, "reopen")).status).toBe(409);
    expect((await mark(id, 7, "resolve")).status).toBe(200);
    expect((await mark(id, 7, "resolve")).status).toBe(409);
    expect(await taskStatuses(id)).toEqual(["resolved"]);
    expect((await mark(id, 7, "reopen")).status).toBe(200);
    expect(await taskStatuses(id)).toEqual(["pending_review"]);
    // The runner is told which of the two came last.
    expect((await claim())?.overrides.tasks).toEqual({ "7": "pending_review" });
    expect((await mark(id, 7, "resolve")).status).toBe(200);
    expect(await taskStatuses(id)).toEqual(["resolved"]);
  });

  it("says when every issue holding a PDF has been marked as resolved", async () => {
    const issues = [7, 8].map((task) => ({ ...TASKS[0]!, id: task, blocking: true }));
    const finish = async (tasks: typeof TASKS): Promise<string> => {
      const id = await createdJobId(await upload());
      const task = await claim();
      if (task === null) throw new Error("no task");
      await finishProcess(task, "manual_remediation", undefined, tasks);
      return id;
    };
    const id = await finish([...issues, { ...TASKS[0]!, id: 9 }]);
    await mark(id, 7, "resolve");
    expect(await job(id)).toMatchObject({ status: "manual_remediation", issues_resolved: false });
    await mark(id, 8, "resolve");
    // The PDF is as it was, so its status stays; it no longer asks for work.
    expect(await job(id)).toMatchObject({ status: "manual_remediation", issues_resolved: true });
    await mark(id, 8, "reopen");
    expect((await job(id)).issues_resolved).toBe(false);

    // Settling the optional checks says nothing about a PDF whose hold has no issue to mark.
    const unexplained = await finish(TASKS);
    await mark(unexplained, 7, "resolve");
    expect((await job(unexplained)).issues_resolved).toBe(false);
  });

  it("takes drafts begun before a re-render of the report finished", async () => {
    const id = await reviewable();
    await api(`/jobs/${id}/applied-changes/1/keep`, { method: "POST", headers: { origin: ORIGIN } });
    const { updated_at } = await job(id);
    const board = jobBoard(env);
    const now = Date.now();
    const sync = await board.claim(now + 1000);
    if (sync === null) throw new Error("no sync task");
    expect(sync.kind).toBe("sync");
    await board.progress(id, sync.lease, "{}", now + 2000);
    await board.checkLease(id, sync.lease, now + 3000, true);
    const result = { job: finishedJob("manual_remediation"), figures: [], previews: [], files: ["views/figure-changes.json"], has_state: true, overrides_version: sync.overrides_version };
    await putFile({ ...sync, action: null }, "state.tar.gz", "state-bytes", "application/gzip");
    await putFile({ ...sync, action: null }, "views/figure-changes.json", JSON.stringify([{ ...CHANGES[0], review_status: "kept" }]), "application/json");
    expect(await board.complete(id, sync.lease, JSON.stringify(result), now + 4000)).toEqual({ ok: true });
    expect((await job(id)).updated_at).toBe(updated_at);
    const applied = await api(`/jobs/${id}/figure-edits`, {
      method: "POST",
      headers: { origin: ORIGIN },
      body: JSON.stringify({ type: "batch_edit", updated_at, edits: [{ change_id: 1, text: "Revised description" }] }),
    });
    expect(applied.status).toBe(200);
  });

  it("starts a change while as many uploads as may run are running, and no more uploads", async () => {
    const id = await reviewable();
    const uploads: string[] = [];
    // Two people take turns, and neither has more than one person may.
    for (let i = 0; i <= LIMITS.uploadsAtOnce; i += 1) uploads.push(await createdJobId(await upload(await signedIn(i % 2 === 0 ? alice : bob), `${i}.pdf`)));
    await runInDurableObject(jobBoard(env), (_board, state) => {
      for (const [order, upload] of uploads.entries()) state.storage.sql.exec("UPDATE jobs SET task_queued_at = ? WHERE id = ?", 1_000 + order, upload);
    });
    const running = [];
    for (let i = 0; i < LIMITS.uploadsAtOnce; i += 1) running.push(await claim());
    expect(running.map((task) => task?.job_id)).toEqual(uploads.slice(0, -1));
    expect(await claim()).toBeNull();
    await api(`/jobs/${id}/applied-changes/1/edit`, { method: "POST", headers: { origin: ORIGIN }, body: JSON.stringify({ text: "Enrollment by year" }) });
    expect(await claim()).toMatchObject({ job_id: id, kind: "review" });
    expect(await claim()).toBeNull();
    await runner(`/tasks/${uploads[0]}/fail`, { method: "POST", lease: running[0]?.lease ?? "", body: JSON.stringify({ error: "stopped" }) });
    expect((await claim())?.job_id).toBe(uploads.at(-1));
  });

  it("queues an edit as a re-run and returns to the result when the runner refuses it", async () => {
    const id = await reviewable();
    const edited = await api(`/jobs/${id}/applied-changes/1/edit`, {
      method: "POST",
      headers: { origin: ORIGIN, "content-type": "application/json" },
      body: JSON.stringify({ text: "Enrollment by year" }),
    });
    expect(edited.status).toBe(200);
    expect((await job(id)).status).toBe("processing");
    expect((await api(`/jobs/${id}/applied-changes`)).status).toBe(409);

    const task = await claim();
    expect(task?.kind).toBe("review");
    expect(task?.action).toEqual({ type: "edit", change_id: 1, text: "Enrollment by year" });
    if (task === null) return;
    const refused = await runner(`/tasks/${id}/complete`, {
      method: "POST",
      lease: task.lease,
      body: JSON.stringify({ review_refused: "No longer pending.", overrides_version: 0 }),
    });
    expect(refused.status).toBe(204);
    const after = await job(id);
    expect(after.status).toBe("manual_remediation");
    expect(after.notice).toBe("No longer pending.");
    expect(after.steps.find((step) => step.step_name === "tagging")?.status).toBe("complete");
  });

  it("keeps a decorative image back from a runner that does not know the action", async () => {
    const id = await reviewable();
    // Settled ones too, as a description can be rewritten after it was kept.
    await api(`/jobs/${id}/applied-changes/1/keep`, { method: "POST", headers: { origin: ORIGIN } });
    const marked = await api(`/jobs/${id}/applied-changes/1/mark-decorative`, { method: "POST", headers: { origin: ORIGIN } });
    expect(marked.status).toBe(200);
    const claimWith = async (review_actions: string[]) =>
      runner("/claim", { method: "POST", body: JSON.stringify({ runner: "runner", review_actions }) });
    expect((await claimWith(["batch_edit", "check_repair"])).status).toBe(204);
    const claimed = await claimWith(["batch_edit", "check_repair", "mark_decorative"]);
    expect(await claimed.json()).toMatchObject({ task: { kind: "review", action: { type: "mark_decorative", change_id: 1 } } });
  });

  /** A finished job with an edit queued against it, plus the download path. */
  async function editQueued(): Promise<string> {
    const id = await reviewable();
    const edited = await api(`/jobs/${id}/applied-changes/1/edit`, {
      method: "POST",
      headers: { origin: ORIGIN, "content-type": "application/json" },
      body: JSON.stringify({ text: "Enrollment by year" }),
    });
    expect(edited.status).toBe(200);
    return id;
  }

  async function expectResultKept(id: string, notice: string): Promise<void> {
    const after = await job(id);
    expect(after.status).toBe("manual_remediation");
    expect(after.error).toBeNull();
    expect(after.notice).toBe(notice);
    expect(after.steps.every((step) => step.status === "complete")).toBe(true);
    expect((await api(`/jobs/${id}/download`)).status).toBe(200);
  }

  it("keeps the finished result when the runner reports that a review failed", async () => {
    const id = await editQueued();
    const task = await claim();
    if (task === null) throw new Error("no review");
    const failed = await runner(`/tasks/${id}/fail`, { method: "POST", lease: task.lease, body: JSON.stringify({ error: "internal error" }) });
    expect(failed.status).toBe(204);
    await expectResultKept(id, MESSAGES.reviewNotApplied);
  });

  it("keeps the finished result when a review's runner goes quiet twice", async () => {
    const id = await editQueued();
    let now = Date.now();
    for (let attempt = 0; attempt < LIMITS.attempts; attempt += 1) {
      expect(await jobBoard(env).claim(now)).not.toBeNull();
      now += LIMITS.leaseMs + 1;
      await jobBoard(env).sweep(now);
    }
    await expectResultKept(id, MESSAGES.reviewNotApplied);
  });

  it("keeps the finished result and the line moving when a queued review can't be read", async () => {
    const id = await editQueued();
    const next = await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec(`UPDATE jobs SET task_action_json = '{"type":"retired"}' WHERE id = ?`, id);
    });
    expect((await claim())?.job_id).toBe(next);
    await expectResultKept(id, MESSAGES.reviewNotApplied);
  });

  it("keeps the finished result when sign-in runs out before a review is claimed", async () => {
    const id = await editQueued();
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET gateway_exp = ? WHERE id = ?", Date.now() + 60_000, id);
    });
    expect(await claim()).toBeNull();
    await expectResultKept(id, MESSAGES.reviewSignInEnding);
  });

  it("runs an undo after a re-render that was already under way", async () => {
    const id = await reviewable();
    await api(`/jobs/${id}/review-tasks/7/resolve`, { method: "POST", headers: { origin: ORIGIN } });
    const sync = await claim();
    if (sync === null) throw new Error("no sync task");
    const undo = await api(`/jobs/${id}/applied-changes/1/undo`, { method: "POST", headers: { origin: ORIGIN } });
    expect(undo.status).toBe(200);
    expect(await claim()).toBeNull();

    expect((await finishProcess(sync)).status).toBe(204);
    expect((await job(id)).status).toBe("processing");
    const review = await claim();
    expect(review?.kind).toBe("review");
    expect(review?.action?.type).toBe("undo");
  });

  it("refuses a change it could not apply when the job has no saved state", async () => {
    const id = await reviewable();
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET has_state = 0 WHERE id = ?", id);
    });
    const undo = await api(`/jobs/${id}/applied-changes/1/undo`, { method: "POST", headers: { origin: ORIGIN } });
    expect(undo.status).toBe(409);
    await api(`/jobs/${id}/applied-changes/1/keep`, { method: "POST", headers: { origin: ORIGIN } });
    expect(await claim()).toBeNull();
    expect((await job(id)).status).toBe("manual_remediation");
  });

  it("refuses review before a result exists", async () => {
    const id = await createdJobId(await upload());
    const response = await api(`/jobs/${id}/applied-changes/1/undo`, { method: "POST", headers: { origin: ORIGIN } });
    expect(response.status).toBe(409);
  });
});

describe("the app", () => {
  it("serves the React app under the mount path for any page route", async () => {
    const page = await SELF.fetch(`${ORIGIN}/pdf-accessibility/jobs/${canonicalTestSubject("any")}`);
    expect(page.status).toBe(200);
    expect(await page.text()).toContain("<div id=\"root\">");
  });
});

describe("guarded task transitions", () => {
  function completion(status = "manual_remediation", version = 0) {
    return JSON.stringify({ job: finishedJob(status), figures: [], previews: [], files: [], has_state: true, overrides_version: version });
  }

  async function start() {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no process task");
    await putFile(task, "state.tar.gz", "saved", "application/gzip");
    return { id, task };
  }

  async function startSync() {
    const { id, task } = await start();
    expect((await finishProcess(task)).status).toBe(204);
    await jobBoard(env).setOverride(alice, id, "changes", 1, Date.now());
    const sync = await claim();
    if (sync === null) throw new Error("no sync task");
    expect(sync.kind).toBe("sync");
    await putFile(sync, "state.tar.gz", "saved", "application/gzip");
    return { id, task: sync };
  }

  it.each(["queued", "processing", "invented"])("rejects completion status %s without clearing the task", async (status) => {
    const { id, task } = await start();
    const response = await runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body: completion(status) });
    expect(response.status).toBe(422);
    expect(await response.text()).toContain("terminal job status");
    expect((await job(id)).status).toBe("processing");
    expect(await jobBoard(env).checkLease(id, task.lease, Date.now(), false)).not.toBeNull();
  });

  it.each(["complete", "manual_remediation", "failed"])("accepts terminal status %s and replays it idempotently", async (status) => {
    const { id, task } = await start();
    const finish = (body = completion(status)) => runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body });
    expect((await finish()).status).toBe(204);
    const before = await jobBoard(env).getJob(alice, id);
    expect(before?.status).toBe(status);
    expect(before?.rev).toBe(1);
    expect((await finish()).status).toBe(204);
    expect(await jobBoard(env).getJob(alice, id)).toEqual(before);
    const conflicting = await finish(completion(status === "complete" ? "failed" : "complete"));
    expect(conflicting.status).toBe(409);
    expect(await conflicting.text()).toContain("Conflicting completion");
  });

  it("rejects completion, failure and renewal from a stale attempt", async () => {
    const { id, task } = await start();
    await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1);
    const current = await claim();
    if (current === null) throw new Error("no retry");
    const requests: [string, string][] = [["complete", completion()], ["fail", '{"error":"late"}'], ["progress", "{}"]];
    for (const [action, body] of requests) {
      expect((await runner(`/tasks/${id}/${action}`, { method: "POST", lease: task.lease, body })).status).toBe(409);
    }
    expect((await job(id)).status).toBe("processing");
    expect(await jobBoard(env).checkLease(id, current.lease, Date.now(), false)).not.toBeNull();
  });

  it("retires an inconsistent queued row at claim and keeps the queue moving", async () => {
    const bad = await createdJobId(await upload());
    const good = await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET status = 'failed', task_queued_at = 0 WHERE id = ?", bad);
    });
    const task = await claim();
    expect(task?.job_id).toBe(good);
    const retired = await job(bad);
    expect(retired.status).toBe("failed");
    expect(retired.error).toBe(MESSAGES.inconsistent);
    expect(await claim()).toBeNull();
  });

  it("serializes competing claims and duplicate completions", async () => {
    await upload();
    const claims = await Promise.all([claim(), claim(), claim()]);
    const tasks = claims.filter((task) => task !== null);
    expect(tasks).toHaveLength(1);
    const task = tasks[0];
    if (task === undefined) throw new Error("no task");
    await putFile(task, "state.tar.gz", "saved", "application/gzip");
    const finishes = await Promise.all([1, 2].map(() => runner(`/tasks/${task.job_id}/complete`, { method: "POST", lease: task.lease, body: completion() })));
    expect(finishes.map((response) => response.status)).toEqual([204, 204]);
    expect((await jobBoard(env).getJob(alice, task.job_id))?.rev).toBe(1);
  });

  it("replays an old receipt without completing a newer claimed task", async () => {
    const { id, task } = await start();
    expect((await runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body: completion() })).status).toBe(204);
    await jobBoard(env).setOverride(alice, id, "changes", 1, Date.now());
    const sync = await claim();
    if (sync === null) throw new Error("no sync");
    expect((await runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body: completion() })).status).toBe(204);
    expect(await jobBoard(env).checkLease(id, sync.lease, Date.now(), false)).not.toBeNull();
    expect((await jobBoard(env).getJob(alice, id))?.rev).toBe(1);
  });

  it.each(["process", "sync"])("rejects review refusal for %s", async (kind) => {
    const { id, task } = kind === "sync" ? await startSync() : await start();
    const response = await runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body: JSON.stringify({ review_refused: "refused", overrides_version: 0 }) });
    expect(response.status).toBe(409);
    expect(await response.text()).toContain("Only a review task");
    expect(await jobBoard(env).checkLease(id, task.lease, Date.now(), false)).not.toBeNull();
  });

  it("renews the current lease and rejects it exactly at expiry", async () => {
    // Read the clock before the claim: the lease runs from the claim, so a
    // renewal 10 ms before `now + leaseMs` is always inside it.
    const now = Date.now();
    const { id, task } = await start();
    const board = jobBoard(env);
    expect(await board.progress(id, task.lease, "{}", now + LIMITS.leaseMs - 10)).toEqual({ ok: true });
    expect(await board.checkLease(id, task.lease, now + LIMITS.leaseMs + 10, false)).not.toBeNull();
    expect(await board.checkLease(id, task.lease, now + 2 * LIMITS.leaseMs - 10, false)).toBeNull();
  });

  it.each(["failure", "lease expiry"])("bounds sync retries after %s", async (cause) => {
    const { id, task } = await startSync();
    let current = task;
    for (let attempt = 1; attempt <= LIMITS.attempts; attempt++) {
      expect(current.attempt).toBe(attempt);
      if (cause === "failure") {
        expect((await runner(`/tasks/${id}/fail`, { method: "POST", lease: current.lease, body: '{"error":"refresh failed"}' })).status).toBe(204);
      } else await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1);
      const next = await claim();
      if (attempt < LIMITS.attempts) {
        if (next === null) throw new Error("missing retry");
        current = next;
      } else expect(next).toBeNull();
    }
    const result = await jobBoard(env).getJob(alice, id);
    expect(result?.status).toBe("manual_remediation");
    expect(result?.busy).toBe(false);
    expect(result?.overrides.changes).toEqual({ "1": "kept" });
    expect(result?.notice).toContain("Report refresh was interrupted");
    await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1);
    expect(await claim()).toBeNull();
  });

  it.each(["failure", "deadline"])("hands an interrupted sync to its deferred review after %s", async (cause) => {
    const { id, task } = await startSync();
    expect(await jobBoard(env).queueReview(alice, id, { type: "undo", change_id: 1 }, "gateway", Date.now() + 24 * 3600_000, Date.now())).toEqual({ ok: true });
    if (cause === "failure") await jobBoard(env).fail(id, task.lease, "failed", Date.now());
    else await jobBoard(env).sweep(task.deadline);
    const review = await claim();
    expect(review?.kind).toBe("review");
    expect(review?.attempt).toBe(1);
    expect((await job(id)).status).toBe("processing");
  });

  it("accepts a review refusal once and restores its terminal result", async () => {
    const { id, task } = await startSync();
    await jobBoard(env).queueReview(alice, id, { type: "undo", change_id: 1 }, "gateway", Date.now() + 24 * 3600_000, Date.now());
    expect((await runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body: completion("complete", task.overrides_version) })).status).toBe(204);
    const review = await claim();
    if (review === null) throw new Error("missing review");
    const refuse = () => runner(`/tasks/${id}/complete`, { method: "POST", lease: review.lease, body: JSON.stringify({ review_refused: "no longer pending", overrides_version: review.overrides_version }) });
    expect((await refuse()).status).toBe(204);
    expect((await job(id)).status).toBe("complete");
    expect((await refuse()).status).toBe(204);
    expect(await claim()).toBeNull();
  });
});

describe("attempt artifacts and durable deletion", () => {
  async function start() {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    return { id, task };
  }

  it("allocates a fresh revision on retry and isolates a late old upload", async () => {
    const { id, task } = await start();
    const board = jobBoard(env);
    const write = await board.beginArtifactUpload(id, task.lease, Date.now());
    if (write === null) throw new Error("no write");
    await putFile(task, "output.pdf", "old", "application/pdf");
    await board.sweep(Date.now() + LIMITS.leaseMs + 1);
    const retry = await claim();
    if (retry === null) throw new Error("no retry");
    const held = await board.checkLease(id, retry.lease, Date.now(), false);
    expect(held?.nextRev).toBe(2);
    expect((await finishProcess(retry)).status).toBe(204);
    // Simulate the old PUT finishing after the retry has published.
    await env.FILES.put(`jobs/${id}/r1/output.pdf`, "late old bytes");
    await board.endArtifactUpload(write, id, task.lease, Date.now());
    expect(await (await api(`/jobs/${id}/download`)).text()).toContain("%PDF-");
    await board.sweep(Date.now() + LIMITS.leaseMs + 5 * 60_000 + 1);
    expect(await env.FILES.get(`jobs/${id}/r1/output.pdf`)).toBeNull();
    expect(await env.FILES.get(`jobs/${id}/r2/output.pdf`)).not.toBeNull();
  });

  it("returns one revision of review data and queues its batch once", async () => {
    const { id, task } = await start();
    await finishProcess(task);
    const snapshot = await (await api(`/jobs/${id}/review-context`)).json<{ revision: string; data: { changes: { id: number }[] } }>();
    const updated = new Date((await jobBoard(env).getJob(alice, id))!.updatedAt).toISOString();
    expect(snapshot.revision).toBe(`${id}:${updated}:manual_remediation`);
    expect(snapshot.data.changes.map(change => change.id)).toEqual([1]);
    const submit = (updated_at: string) => api(`/jobs/${id}/figure-edits`, { method: "POST",
      body: JSON.stringify({ type: "batch_edit", updated_at, edits: [{ change_id: 1, text: "Revised description" }] }) });
    expect((await submit(new Date(0).toISOString())).status).toBe(409);
    expect((await submit(updated)).status).toBe(200);
    expect((await submit(updated)).status).toBe(409);
    expect(await claim()).toBeNull(); // A previous runner cannot apply this action.
    expect((await jobBoard(env).claim(Date.now(), ["batch_edit"]))?.action?.type).toBe("batch_edit");
  });

  it("stages a repaired copy only for its signed-in owner, revision and review lease", async () => {
    const { id, task } = await start();
    expect((await finishProcess(task)).status).toBe(204);
    const board = jobBoard(env);
    const updated = new Date((await board.getJob(alice, id))!.updatedAt).toISOString();
    const body = "%PDF-1.7 locally repaired copy";
    const submit = async (version: string, subject: string) => api(
      `/jobs/${id}/check-repair?filename=repair.pdf&updated_at=${encodeURIComponent(version)}`, {
        method: "POST", as: await signedIn(subject), body,
        headers: { "content-type": "application/pdf", "content-length": String(body.length), origin: ORIGIN },
      });
    expect((await submit(updated, bob)).status).toBe(404);
    expect((await submit(new Date(0).toISOString(), alice)).status).toBe(409);
    expect((await env.FILES.list({ prefix: `jobs/${id}/repairs/` })).objects).toHaveLength(0);
    expect((await submit(updated, alice)).status).toBe(200);
    expect(await claim()).toBeNull();
    const claimed = await runner("/claim", { method: "POST", body: JSON.stringify({ runner: "new-runner", review_actions: ["check_repair"] }) });
    const { task: review } = await claimed.json<{ task: { lease: string; action: { type: string; upload_id: string } } }>();
    if (!review || review.action?.type !== "check_repair") throw new Error("missing repair lease");
    await board.abandonUpload(review.action.upload_id, Date.now(), id);
    expect((await runner(`/tasks/${id}/repair`, { lease: task.lease })).status).toBe(409);
    expect(await (await runner(`/tasks/${id}/repair`, { lease: review.lease })).text()).toBe(body);
    expect(await (await runner(`/tasks/${id}/input`, { lease: review.lease })).arrayBuffer()).toEqual(PDF.buffer);
  });

  it("streams the signed-in person's completed PDF and HTML in a course pack", async () => {
    const { task } = await start();
    await finishProcess(task, "complete", "<main>Reading</main>");
    const url = "/jobs/download/course-pack.zip";
    const response = await api(url);
    expect(response.headers.get("content-type")).toBe("application/zip");
    const bytes = new Uint8Array(await response.arrayBuffer());
    expect(bytes.slice(0, 4)).toEqual(Uint8Array.of(80, 75, 3, 4));
    const contents = new TextDecoder().decode(bytes);
    expect(contents).toContain("1-syllabus.pdf");
    expect(contents).toContain("1-syllabus.html");
    expect(contents).toContain("<main>Reading</main>");
  });

  it("makes repeated PUTs immutable before and after publication", async () => {
    const { id, task } = await start();
    expect((await putFile(task, "output.pdf", "first", "application/pdf")).status).toBe(204);
    expect((await putFile(task, "output.pdf", "replacement", "application/pdf")).status).toBe(204);
    expect(await (await env.FILES.get(`jobs/${id}/r1/output.pdf`))?.text()).toBe("first");
    expect((await finishProcess(task)).status).toBe(204);
    expect((await putFile(task, "output.pdf", "after", "application/pdf")).status).toBe(409);
    expect(await (await api(`/jobs/${id}/download`)).text()).toBe("first");
  });

  it("rejects an incomplete manifest without publishing any revision", async () => {
    const { id, task } = await start();
    const body = JSON.stringify({ job: finishedJob("complete"), figures: [], previews: [], files: ["output.pdf"], has_state: true, overrides_version: 0 });
    const finish = () => runner(`/tasks/${id}/complete`, { method: "POST", lease: task.lease, body });
    expect((await finish()).status).toBe(422);
    await putFile(task, "output.pdf", "pdf", "application/pdf");
    expect((await finish()).status).toBe(422);
    expect((await jobBoard(env).getJob(alice, id))?.rev).toBe(0);
    await putFile(task, "state.tar.gz", "state", "application/gzip");
    expect((await finish()).status).toBe(204);
  });

  it("keeps a deletion locator while a pre-deletion PUT is in flight", async () => {
    const { id, task } = await start();
    const board = jobBoard(env);
    const write = await board.beginArtifactUpload(id, task.lease, Date.now());
    if (write === null) throw new Error("no write");
    expect(await board.deleteJob(alice, id)).toBe(true);
    await runInDurableObject(board, (_board, state) => {
      expect(state.storage.sql.exec("SELECT prefix FROM cleanup").toArray()).toHaveLength(1);
    });
    await env.FILES.put(`jobs/${id}/r1/output.pdf`, "late");
    await board.endArtifactUpload(write, id, task.lease, Date.now());
    await board.sweep(Date.now());
    expect((await env.FILES.list({ prefix: `jobs/${id}/` })).objects).toHaveLength(0);
    await runInDurableObject(board, (_board, state) => {
      expect(state.storage.sql.exec("SELECT prefix FROM cleanup").toArray()).toHaveLength(0);
    });
  });

  it("finishes cleanup when a runner PUT never returns", async () => {
    const { id, task } = await start();
    const board = jobBoard(env);
    expect(await board.beginArtifactUpload(id, task.lease, Date.now())).toBeTruthy();
    await board.deleteJob(alice, id);
    await board.sweep(Date.now() + LIMITS.modelsMaxMs + LIMITS.finishMaxMs + 1);
    await runInDurableObject(board, (_board, state) => {
      expect(state.storage.sql.exec("SELECT id FROM upload_writes").toArray()).toHaveLength(0);
      expect(state.storage.sql.exec("SELECT prefix FROM cleanup").toArray()).toHaveLength(0);
    });
  });

  it("a voluntary release keeps the attempt and replaces the lease", async () => {
    const { id, task } = await start();
    expect((await runner(`/tasks/${id}/release`, { method: "POST", lease: task.lease })).status).toBe(204);
    const next = await claim();
    expect(next?.job_id).toBe(id);
    expect(next?.lease).not.toBe(task.lease);
    expect(next?.attempt).toBe(task.attempt);
  });

  it.each([["failed", 1], ["unknown", 2]])("resumes a persisted deletion whose state is %s", async (state, sweeps) => {
    const { id } = await start();
    // A persisted failed cleanup is the crash/retry boundary; no mock of R2 is needed.
    await runInDurableObject(jobBoard(env), (_board, { storage }) => {
      storage.sql.exec("INSERT INTO cleanup VALUES (?, ?, 0)", `jobs/${id}/`, state === "failed" ? "delete_failed" : state);
      storage.sql.exec("DELETE FROM jobs WHERE id = ?", id);
    });
    for (let sweep = 0; sweep < sweeps; sweep += 1) await jobBoard(env).sweep(Date.now());
    expect((await env.FILES.list({ prefix: `jobs/${id}/` })).objects).toHaveLength(0);
  });

  it("reconciles a reservation whose request died after PUT", async () => {
    const board = jobBoard(env);
    await board.reserveUpload("interrupted-upload", Date.now());
    await env.FILES.put("jobs/interrupted-upload/input.pdf", PDF);
    await board.sweep(Date.now() + LIMITS.leaseMs);
    expect(await env.FILES.get("jobs/interrupted-upload/input.pdf")).toBeNull();
    expect((await board.markUploadStored("interrupted-upload")).ok).toBe(false);
    await board.abandonUpload("interrupted-upload", Date.now());
  });

  it("clears an abandoned upload completely, so nothing is left to retry", async () => {
    const board = jobBoard(env);
    await board.reserveUpload("closed-tab", Date.now());
    await env.FILES.put("jobs/closed-tab/input.pdf", PDF);
    await board.sweep(Date.now() + LIMITS.leaseMs);
    const left = await runInDurableObject(board, (_board, state) =>
      ["uploads", "upload_writes", "cleanup"].map((table) => state.storage.sql.exec(`SELECT COUNT(*) AS n FROM ${table}`).one()["n"]),
    );
    expect(left).toEqual([0, 0, 0]);
    expect(await env.FILES.get("jobs/closed-tab/input.pdf")).toBeNull();
  });

  it("keeps a reservation that is still receiving bytes past one reservation period", async () => {
    const board = jobBoard(env);
    const now = Date.now();
    await board.reserveUpload("slow-link", now);
    expect(await board.renewUpload("slow-link", now + LIMITS.leaseMs - 1)).toBe(true);
    await board.sweep(now + LIMITS.leaseMs + 1);
    expect((await board.markUploadStored("slow-link")).ok).toBe(true);
    const created = await board.createJob({ id: "slow-link", owner: alice, originalFilename: "x.pdf", fileSizeBytes: 1, emailWhenDone: false, gatewayJwt: "token", gatewayExpiresAt: now + 24 * 3600_000, now: now + LIMITS.leaseMs + 2 });
    expect(created.admission.ok).toBe(true);
  });

  it("does not renew a reservation that has already expired", async () => {
    const board = jobBoard(env);
    const now = Date.now();
    await board.reserveUpload("stalled", now);
    expect(await board.renewUpload("stalled", now + LIMITS.leaseMs)).toBe(false);
    await board.abandonUpload("stalled", now + LIMITS.leaseMs);
  });

  it("rechecks credential lifetime after upload and never admits an expired reservation", async () => {
    const board = jobBoard(env);
    const now = Date.now();
    await board.reserveUpload("slow", now);
    await board.markUploadStored("slow");
    const data = { id: "slow", owner: alice, originalFilename: "x.pdf", fileSizeBytes: 1, emailWhenDone: false, gatewayJwt: "token", gatewayExpiresAt: now + LIMITS.queueMinimumMs, now: now + 1 };
    expect((await board.createJob(data)).admission.ok).toBe(false);
    expect((await board.createJob({ ...data, gatewayExpiresAt: now + 24 * 3600_000, now: now + LIMITS.leaseMs })).admission.ok).toBe(false);
  });

  it("rejects illegal step progress with a clear response and resets review retry steps", async () => {
    const { id, task } = await start();
    const progress = (step: string, status: string, lease = task.lease) => runner(`/tasks/${id}/progress`, { method: "POST", lease, body: JSON.stringify({ step, status }) });
    expect((await progress("classify", "complete")).status).toBe(200);
    const illegal = await progress("classify", "running");
    expect(illegal.status).toBe(422);
    expect(await illegal.text()).toContain("Illegal step transition");
    expect((await finishProcess(task)).status).toBe(204);
    await jobBoard(env).queueReview(alice, id, { type: "undo", change_id: 1 }, "gateway", Date.now() + 24 * 3600_000, Date.now());
    const review = await claim();
    if (review === null) throw new Error("no review");
    expect((await progress("tagging", "complete", review.lease)).status).toBe(200);
    await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1);
    const retry = await claim();
    if (retry === null) throw new Error("no retry");
    expect((await job(id)).steps.find((step) => step.step_name === "tagging")?.status).toBe("pending");
    expect((await progress("tagging", "running", retry.lease)).status).toBe(200);
  });
});


describe("stored contract compatibility", () => {
  it("keeps legacy rows readable and retires unknown writable status and task kinds", async () => {
    const id = await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET status = 'legacy-status', task_kind = 'sync' WHERE id = ?", id);
    });
    expect((await jobBoard(env).getJob(alice, id))?.status).toBe("legacy-status");
    expect(await claim()).toBeNull();
    expect((await job(id)).status).toBe("failed");
    const second = await createdJobId(await upload());
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("UPDATE jobs SET task_kind = 'legacy-kind' WHERE id = ?", second);
    });
    expect(await claim()).toBeNull();
    expect((await job(second)).status).toBe("failed");
  });

  it("preserves an upgraded lease and allocates beyond abandoned legacy revisions", async () => {
    const id = await createdJobId(await upload());
    const task = await claim();
    if (task === null) throw new Error("no task");
    const baseline = Date.now();
    await runInDurableObject(jobBoard(env), (_board, state) => {
      state.storage.sql.exec("DROP TABLE artifact_attempts");
      new JobBoard(state, env);
    });
    expect((await jobBoard(env).checkLease(id, task.lease, Date.now(), false))?.nextRev).toBe(1);
    await jobBoard(env).sweep(Date.now() + LIMITS.leaseMs + 1);
    const retry = await claim();
    if (retry === null) throw new Error("no retry");
    expect((await jobBoard(env).checkLease(id, retry.lease, Date.now(), false))?.nextRev).toBeGreaterThan(baseline);
    expect((await finishProcess(retry)).status).toBe(204);
    expect((await job(id)).status).toBe("manual_remediation");
  });
});


it("joins a failed initial transfer before deleting its reservation and files", async () => {
  const response = await api("/jobs?filename=partial.pdf", {
    method: "POST", body: PDF,
    headers: { "content-type": "application/pdf", "content-length": String(PDF.length + 1), origin: ORIGIN },
  });
  expect(response.status).toBe(400);
  expect((await env.FILES.list({ prefix: "jobs/" })).objects).toHaveLength(0);
  await runInDurableObject(jobBoard(env), (_board, state) => {
    expect(state.storage.sql.exec("SELECT id FROM jobs").toArray()).toHaveLength(0);
    expect(state.storage.sql.exec("SELECT id FROM uploads").toArray()).toHaveLength(0);
    expect(state.storage.sql.exec("SELECT id FROM upload_writes").toArray()).toHaveLength(0);
  });
});


it("keeps completion receipts and failure acknowledgements when outcome logging throws", async () => {
  const id = await createdJobId(await upload());
  const task = await claim();
  if (task === null) throw new Error("no task");
  const completed = JSON.stringify({ job: finishedJob("failed"), figures: [], previews: [], files: [], has_state: false, overrides_version: 0 });
  await runInDurableObject(jobBoard(env), async (board) => {
    const log = console.log;
    console.log = () => { throw new Error("synthetic log failure"); };
    try {
      expect(await board.complete(id, task.lease, completed, Date.now())).toEqual({ ok: true });
      expect(await board.complete(id, task.lease, completed, Date.now())).toEqual({ ok: true });
    } finally { console.log = log; }
  });
  const second = await createdJobId(await upload());
  const failed = await claim();
  if (failed === null) throw new Error("no task");
  await runInDurableObject(jobBoard(env), async (board) => {
    const log = console.log;
    console.log = () => { throw new Error("synthetic log failure"); };
    try { expect(await board.fail(second, failed.lease, "failure", Date.now())).toBe(true); }
    finally { console.log = log; }
  });
  expect((await job(id)).status).toBe("failed");
  expect((await job(second)).status).toBe("failed");
});


it("preserves an admitted input when the creation acknowledgement is uncertain", async () => {
  const id = await createdJobId(await upload());
  await jobBoard(env).abandonUpload(id, Date.now());
  expect(await env.FILES.get(`jobs/${id}/input.pdf`)).not.toBeNull();
  const task = await claim();
  if (task === null) throw new Error("no task");
  const input = await runner(`/tasks/${id}/input`, { lease: task.lease });
  expect(input.status).toBe(200);
  expect(new Uint8Array(await input.arrayBuffer())).toEqual(PDF);
});
