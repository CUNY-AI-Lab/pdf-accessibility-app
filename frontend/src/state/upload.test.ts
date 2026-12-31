import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";
import { emptyUpload, MAX_ACTIVE_UPLOADS, MAX_UPLOAD_BYTES, MAX_UPLOAD_PAGES, unsentUploads, runUploadBatch, uploadKey, uploadTransition, type UploadEvent, type UploadState } from "./upload";
import { ConnectionError } from "./connection";
import type { Job } from "../types";

const file = (name: string) => new File([name], name, { lastModified: 1 });
function sized(name: string, size: number) {
  const input = file(name);
  Object.defineProperty(input, "size", { value: size });
  return input;
}
const accepted = { id: "accepted" } as Job;
function machine(files = [file("one.pdf"), file("two.pdf")]) {
  let state = uploadTransition(emptyUpload, { type: "add", files });
  return { read: () => state, send: (event: UploadEvent) => (state = uploadTransition(state, event)) };
}

/** Each unsent file by name, with how it stands. */
const standing = (state: UploadState) => Object.fromEntries(state.items.map((item) => [item.file.name, item.outcome.status]));

describe("per-file uploads", () => {
  it("retries a partial batch without sending an accepted file again", async () => {
    const m = machine();
    const create = vi.fn().mockResolvedValueOnce({ jobs: [accepted] }).mockRejectedValueOnce(new Error("encrypted")).mockResolvedValue({ jobs: [{ id: "two" }] });
    const first = await runUploadBatch(m.read, m.send, create, "first");
    expect(standing(first)).toEqual({ "two.pdf": "failed" });
    expect(first.sent).toEqual([accepted]);
    const second = await runUploadBatch(m.read, m.send, create, "second");
    expect(second.items).toEqual([]);
    expect(second.sent.map(({ id }) => id)).toEqual(["accepted", "two"]);
    expect(create.mock.calls.map(([input]) => input.name)).toEqual(["one.pdf", "two.pdf", "two.pdf"]);
  });
  it.each([
    ["a sign-in that has ended", Object.assign(new Error("signed out"), { status: 401 }), null],
    ["a lost connection", new ConnectionError(), new ConnectionError().message],
    ["a full line", Object.assign(new Error("50 already waiting"), { status: 429 }), "50 already waiting"],
  ])("stops at %s, which every file would meet, and leaves the rest ready to send", async (_name, error, reason) => {
    const m = machine([file("one.pdf"), file("two.pdf"), file("three.pdf")]);
    const create = vi.fn().mockResolvedValueOnce({ jobs: [accepted] }).mockRejectedValueOnce(error).mockResolvedValue({ jobs: [accepted] });
    const stopped = await runUploadBatch(m.read, m.send, create, "first");
    expect(standing(stopped)).toEqual({ "two.pdf": "selected", "three.pdf": "selected" });
    expect(stopped.stopped).toBe(reason);
    const done = await runUploadBatch(m.read, m.send, create, "second");
    expect(done).toMatchObject({ items: [], stopped: null });
    expect(create.mock.calls.map(([input]) => input.name)).toEqual(["one.pdf", "two.pdf", "two.pdf", "three.pdf"]);
  });
  it("sends nothing more once the person has left", async () => {
    const m = machine([file("one.pdf"), file("two.pdf"), file("three.pdf")]);
    let left = false;
    const create = vi.fn(async () => { left = true; return { jobs: [accepted] }; });
    const result = await runUploadBatch(m.read, m.send, create, "first", () => left);
    expect(create).toHaveBeenCalledTimes(1);
    expect(standing(result)).toEqual({ "two.pdf": "selected", "three.pdf": "selected" });
  });
  it("rejects double submit and removal while upload is pending", async () => {
    const m = machine();
    let finish!: (value: { jobs: Job[] }) => void;
    const create = vi.fn().mockImplementationOnce(() => new Promise<{ jobs: Job[] }>((resolve) => { finish = resolve; })).mockResolvedValue({ jobs: [accepted] });
    const batch = runUploadBatch(m.read, m.send, create, "first");
    expect(() => m.send({ type: "start", requestId: "second" })).toThrow("Illegal upload");
    await expect(runUploadBatch(m.read, m.send, create, "second")).rejects.toThrow("pending");
    expect(() => m.send({ type: "remove", id: m.read().items[0].id })).toThrow("Illegal upload");
    expect(() => m.send({ type: "add", files: [file("extra.pdf")] })).toThrow();
    finish({ jobs: [accepted] });
    await batch;
    expect(create).toHaveBeenCalledTimes(2);
  });
  it("guards each per-file write and ignores obsolete callbacks", () => {
    const m = machine([file("one.pdf")]);
    const id = m.read().items[0].id;
    m.send({ type: "start", requestId: "a" });
    expect(() => m.send({ type: "accepted", id, requestId: "a", jobs: [] })).toThrow();
    expect(() => m.send({ type: "failed", id, requestId: "a", error: "bad" })).toThrow();
    m.send({ type: "begin", id, requestId: "a" });
    expect(() => m.send({ type: "begin", id, requestId: "a" })).toThrow();
    expect(() => m.send({ type: "finish", requestId: "a" })).toThrow();
    const current = m.read();
    expect(m.send({ type: "failed", id, requestId: "old", error: "stale" })).toBe(current);
    m.send({ type: "accepted", id, requestId: "a", jobs: [accepted] });
    expect(() => m.send({ type: "begin", id, requestId: "a" })).toThrow();
    m.send({ type: "finish", requestId: "a" });
    expect(() => m.send({ type: "start", requestId: "b" })).toThrow();
  });
  it("takes a file once however often it is chosen, and removes a failed one with its error", async () => {
    const input = file("one.pdf");
    const m = machine([input, input]);
    m.send({ type: "add", files: [input] });
    expect(m.read().items).toHaveLength(1);
    await runUploadBatch(m.read, m.send, async () => { throw new Error("bad"); }, "a");
    expect(unsentUploads(m.read())).toHaveLength(1);
    m.send({ type: "remove", id: uploadKey(input) });
    expect(m.read()).toEqual(emptyUpload);
    expect(() => m.send({ type: "remove", id: "missing" })).toThrow();
    expect(() => uploadTransition(emptyUpload, { type: "start", requestId: "a" })).toThrow();
  });
  it("puts a file that was saved again in place of the one that failed", async () => {
    const m = machine();
    await runUploadBatch(m.read, m.send, async () => { throw new Error("changed"); }, "a");
    const again = new File(["longer than before"], "one.pdf", { lastModified: 2 });
    m.send({ type: "add", files: [again] });
    expect(standing(m.read())).toEqual({ "one.pdf": "selected", "two.pdf": "failed" });
    expect(m.read().items[0].file).toBe(again);
  });
  it("refuses a file over the Worker limit, and one that is not a PDF, and never sends them", async () => {
    const m = machine([sized("big.pdf", MAX_UPLOAD_BYTES + 1), sized("edge.PDF", MAX_UPLOAD_BYTES), file("syllabus.docx"), new File(["%PDF"], "no-extension", { type: "application/pdf" })]);
    expect(standing(m.read())).toEqual({ "big.pdf": "refused", "edge.PDF": "selected", "syllabus.docx": "refused", "no-extension": "selected" });
    const create = vi.fn().mockRejectedValueOnce(new Error("encrypted")).mockResolvedValue({ jobs: [accepted] });
    await runUploadBatch(m.read, m.send, create, "first");
    await runUploadBatch(m.read, m.send, create, "second");
    expect(create.mock.calls.map(([input]) => input.name)).toEqual(["edge.PDF", "no-extension", "edge.PDF"]);
    expect(unsentUploads(m.read())).toEqual([]);
    m.send({ type: "remove", id: m.read().items[0].id });
    expect(standing(m.read())).toEqual({ "syllabus.docx": "refused" });
  });
  it("states the limits that the Worker and the runner keep", () => {
    const limit = (path: string, setting: RegExp) => {
      const expression = readFileSync(new URL(`../../../${path}`, import.meta.url), "utf8").match(setting)![1];
      return expression.split("*").map((term) => Number(term.trim().replaceAll("_", ""))).reduce((product, term) => product * term, 1);
    };
    expect(MAX_UPLOAD_BYTES).toBe(limit("worker/src/user-api.ts", /export const MAX_UPLOAD_BYTES = ([^;]+);/));
    expect(MAX_ACTIVE_UPLOADS).toBe(limit("worker/src/board.ts", /activePerPerson: ([\d_]+)/));
    expect(MAX_UPLOAD_PAGES).toBe(limit("backend/app/config.py", /max_upload_pages: int = ([\d_]+)/));
  });
});
