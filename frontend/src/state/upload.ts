import type { Job } from "../types";
import { isPassing } from "./connection";

/** What the drop zone says it takes: MAX_UPLOAD_BYTES in worker/src/user-api.ts, activePerPerson in worker/src/board.ts and max_upload_pages in backend/app/config.py. */
export const MAX_UPLOAD_BYTES = 100 * 1024 * 1024;
export const MAX_UPLOAD_LABEL = `${MAX_UPLOAD_BYTES / (1024 * 1024)} MB`;
export const MAX_ACTIVE_UPLOADS = 50;
export const MAX_UPLOAD_PAGES = 300;

export type UploadOutcome =
  | { status: "selected" }
  | { status: "refused"; error: string }
  | { status: "uploading"; requestId: string }
  | { status: "failed"; error: string };
export type UploadItem = { id: string; file: File; outcome: UploadOutcome };
export type UploadState = {
  /** Files not sent yet. One that has been sent leaves the list for `sent`. */
  items: UploadItem[];
  sent: Job[];
  batch: { requestId: string; total: number } | null;
  /** Why the last batch ended before every file was tried, when the page has to say so. */
  stopped: string | null;
};
export const emptyUpload: UploadState = { items: [], sent: [], batch: null, stopped: null };
export type UploadEvent =
  | { type: "add"; files: File[] }
  | { type: "remove"; id: string }
  | { type: "start"; requestId: string }
  | { type: "begin"; id: string; requestId: string }
  | { type: "accepted"; id: string; requestId: string; jobs: Job[] }
  | { type: "failed"; id: string; requestId: string; error: string }
  | { type: "stopped"; id: string; requestId: string; reason: string | null }
  | { type: "finish"; requestId: string };

export function uploadKey(file: File): string {
  return `${file.name}:${file.size}:${file.lastModified}`;
}
export function unsentUploads(state: UploadState): UploadItem[] {
  return state.items.filter(({ outcome }) => outcome.status === "selected" || outcome.status === "failed");
}
/** Refused here, a file that can't be taken is never sent. */
function firstOutcome(file: File): UploadOutcome {
  if (file.type !== "application/pdf" && !file.name.toLowerCase().endsWith(".pdf")) {
    return { status: "refused", error: "Not a PDF. In Word or another program, use Save As and choose PDF." };
  }
  if (file.size > MAX_UPLOAD_BYTES) return { status: "refused", error: `Over the ${MAX_UPLOAD_LABEL} limit.` };
  return { status: "selected" };
}
export function uploadTransition(state: UploadState, event: UploadEvent): UploadState {
  const illegal = () => new Error(`Illegal upload transition: ${event.type}`);
  if (event.type === "add") {
    if (state.batch !== null) throw illegal();
    const items = [...state.items];
    for (const file of event.files) {
      const item: UploadItem = { id: uploadKey(file), file, outcome: firstOutcome(file) };
      if (items.some(({ id, outcome }) => id === item.id && outcome.status !== "failed")) continue;
      // A failed file chosen again, perhaps after a change to it, takes the place of the one that failed.
      const failed = items.findIndex(({ outcome, file: { name } }) => outcome.status === "failed" && name === file.name);
      if (failed === -1) items.push(item);
      else items[failed] = item;
    }
    return { ...state, items };
  }
  if (event.type === "remove") {
    if (state.batch !== null || !state.items.some((item) => item.id === event.id)) throw illegal();
    return { ...state, items: state.items.filter((item) => item.id !== event.id) };
  }
  if (event.type === "start") {
    const unsent = unsentUploads(state);
    if (state.batch !== null || unsent.length === 0) throw illegal();
    return {
      ...state,
      items: state.items.map((item) => item.outcome.status === "failed" ? { ...item, outcome: { status: "selected" } } : item),
      batch: { requestId: event.requestId, total: unsent.length },
      stopped: null,
    };
  }
  // Obsolete callbacks cannot change a later batch.
  if (event.requestId !== state.batch?.requestId) return state;
  if (event.type === "finish") {
    if (state.items.some((item) => item.outcome.status === "uploading")) throw illegal();
    return { ...state, batch: null };
  }
  const item = state.items.find((item) => item.id === event.id);
  if (item?.outcome.status !== (event.type === "begin" ? "selected" : "uploading")) throw illegal();
  const become = (outcome: UploadOutcome) => state.items.map((entry) => entry.id === event.id ? { ...entry, outcome } : entry);
  switch (event.type) {
    case "begin": return { ...state, items: become({ status: "uploading", requestId: event.requestId }) };
    case "accepted": return { ...state, items: state.items.filter((entry) => entry.id !== event.id), sent: [...state.sent, ...event.jobs] };
    case "failed": return { ...state, items: become({ status: "failed", error: event.error }) };
    case "stopped": return { ...state, items: become({ status: "selected" }), stopped: event.reason };
  }
}

/** Sends the files one after another, until they are all tried, `left` says the person has gone, or the rest would only be turned away too. */
export async function runUploadBatch(
  read: () => UploadState,
  send: (event: UploadEvent) => UploadState,
  create: (file: File) => Promise<{ jobs: Job[] }>,
  requestId: string,
  left: () => boolean = () => false,
): Promise<UploadState> {
  if (read().batch !== null) throw new Error("An upload batch is already pending");
  const pending = unsentUploads(read());
  send({ type: "start", requestId });
  for (const item of pending) {
    if (left()) break;
    send({ type: "begin", id: item.id, requestId });
    try {
      const result = await create(item.file);
      send({ type: "accepted", id: item.id, requestId, jobs: result.jobs });
    } catch (error) {
      const signedOut = error instanceof Error && "status" in error && error.status === 401;
      const message = error instanceof Error ? error.message : "This file could not be sent.";
      if (!signedOut && !isPassing(error)) {
        send({ type: "failed", id: item.id, requestId, error: message });
        continue;
      }
      // Nothing is wrong with this file, and the rest would be turned away the same way. The notice at the top tells about a sign-in.
      send({ type: "stopped", id: item.id, requestId, reason: signedOut ? null : message });
      break;
    }
  }
  return send({ type: "finish", requestId });
}
