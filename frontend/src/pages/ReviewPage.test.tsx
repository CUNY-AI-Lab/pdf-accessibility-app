// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { AppliedChange, Job, ReviewTask, ValidationReport } from "../types";
import type { ReviewContext } from "../state/jobView";
import ReviewPage from "./ReviewPage";

const api = vi.hoisted(() => ({ job: {} as Job, context: {} as ReviewContext<{ tasks: ReviewTask[]; changes: AppliedChange[]; figures: AppliedChange[]; validation: ValidationReport }>, decide: vi.fn(), several: vi.fn(), mark: vi.fn(), check: vi.fn() }));
vi.mock("../api/jobs", () => ({
  useJob: () => ({ data: api.job, isLoading: false, error: null }),
  useReviewContext: () => api.context,
  useDecide: () => ({ mutateAsync: api.decide }),
  useDescribeSeveral: () => ({ mutateAsync: api.several }),
  useMarkReviewTask: () => ({ mutateAsync: api.mark }),
  useCheckRepair: () => ({ mutateAsync: api.check }),
}));
let host: HTMLDivElement, root: Root;
const change = (id: number): AppliedChange => ({ id, change_type: "figure_semantics", title: `Figure ${id}`, detail: "", importance: "low", review_status: "pending_review", reviewable: true, metadata: {}, before: {}, after: { generated_text: `description ${id}` } });
const ready = (): typeof api.context => ({ status: "ready", revision: "r1", data: { tasks: [{ id: 10, task_type: "content_fidelity", title: "Check", detail: "", severity: "high", blocking: true, status: "pending_review", source: "fidelity", metadata: {} }], changes: [change(1), change(2)], figures: [], validation: { compliant: true, violations: [], summary: {} } } });
const queryClient = new QueryClient();
function render() { act(() => root.render(<QueryClientProvider client={queryClient}><MemoryRouter><ReviewPage /></MemoryRouter></QueryClientProvider>)); }
function buttons(name: string) { return [...host.querySelectorAll("button")].filter((node) => node.textContent?.trim() === name); }
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  api.job = { id: "job", filename: "a.pdf", original_filename: "a.pdf", status: "complete", validation_compliant: true, updated_at: "1", steps: [] };
  api.context = ready();
  for (const fn of [api.decide, api.several, api.mark, api.check]) fn.mockReset();
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); });

it("serializes same-kind and resolve/edit operations at the job boundary, including two clicks before render", async () => {
  let finish!: (value: { job_status: string }) => void;
  const pending = new Promise<{ job_status: string }>((resolve) => { finish = resolve; });
  api.decide.mockReturnValueOnce(pending);
  render();
  const keep = buttons("Keep");
  act(() => { keep[0].click(); keep[1].click(); });
  expect(api.decide).toHaveBeenCalledTimes(1);
  expect(buttons("Edit").every((button) => button.disabled)).toBe(true);
  expect(buttons("Mark as resolved")[0].disabled).toBe(true);
  await act(async () => { finish({ job_status: "complete" }); await pending; });
  expect(buttons("Edit").every((button) => !button.disabled)).toBe(true);
});
it("holds a job-wide draft lock and preserves the draft across context loading and a changed record", () => {
  render();
  act(() => buttons("Edit")[0].click());
  expect(buttons("Keep").every((button) => button.disabled)).toBe(true);
  expect(buttons("Mark as resolved")[0].disabled).toBe(true);
  expect(buttons("Edit")[0].disabled).toBe(true);
  api.context = { status: "loading", revision: "r2" };
  api.job = { ...api.job, updated_at: "2" };
  render();
  api.context = ready();
  render();
  expect(host.querySelector("textarea")!.value).toBe("description 1");
  expect(buttons("Save")[0].disabled).toBe(true);
  expect(api.decide).not.toHaveBeenCalled();
  act(() => buttons("Cancel draft")[0].click());
  expect(buttons("Keep").every((button) => !button.disabled)).toBe(true);
});
it("shows a failed resolve as an error and releases its busy state for retry", async () => {
  api.mark.mockRejectedValue(new Error("resolve refused"));
  render();
  await act(async () => { buttons("Mark as resolved")[0].click(); await Promise.resolve(); });
  expect(host.querySelector("[role=alert]")?.textContent).toContain("resolve refused");
  expect(buttons("Mark as resolved")[0].disabled).toBe(false);
});
it("shows a figure task that holds the output beside the image cards", () => {
  api.job = { ...api.job, status: "manual_remediation" };
  const context = ready();
  if (context.status !== "ready") throw new Error("context is not ready");
  context.data.tasks = [{ id: 11, task_type: "alt_text", title: "Description missing from the PDF", detail: "", severity: "high", blocking: true, status: "pending_review", source: "fidelity", metadata: {} }];
  api.context = context;
  render();
  expect(buttons("Keep")).toHaveLength(2);
  expect(host.textContent).toContain("Description missing from the PDF");
  expect(buttons("Mark as resolved")).toHaveLength(1);
});
it("lets every issue that holds the output be settled, whatever kind it is", async () => {
  const context = ready();
  if (context.status !== "ready") throw new Error("context is not ready");
  context.data.tasks = ["annotation_description", "a_kind_added_later"].map((task_type, index) => ({ id: 20 + index, task_type, title: task_type, detail: "", severity: "high", blocking: true, status: index === 0 ? "pending_review" : "resolved", source: "validation", metadata: {} }));
  api.context = context;
  api.mark.mockResolvedValue({ job_status: "complete" });
  render();
  await act(async () => { buttons("Mark as resolved")[0].click(); });
  await act(async () => { buttons("Reopen")[0].click(); });
  expect(api.mark.mock.calls.map(([call]) => call)).toEqual([{ taskId: 20, verb: "resolve" }, { taskId: 21, verb: "reopen" }]);
});

/** Types into a field the way React hears it. */
function type(field: HTMLTextAreaElement, text: string) {
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, text);
    field.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
it("asks before an action that ends the review takes other typed text with it", async () => {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
  api.decide.mockResolvedValue({ job_status: "queued" });
  render();
  const [first, second] = host.querySelectorAll<HTMLTextAreaElement>("details textarea");
  type(first, "name the building");

  await act(async () => { buttons("Mark as decorative")[1].click(); });
  expect(host.querySelector("dialog")!.open).toBe(true);
  expect(api.decide).not.toHaveBeenCalled();
  await act(async () => { buttons("Stay")[0].click(); });
  expect(api.decide).not.toHaveBeenCalled();
  expect(first.value).toBe("name the building");

  // Sending the only text there is loses nothing, so it is not asked about.
  await act(async () => { buttons("Ask again")[0].click(); });
  expect(api.decide.mock.calls).toEqual([[{ changeId: 1, decision: "revise", body: { feedback: "name the building" } }]]);
  expect(second.value).toBe("");
});
it("shows each draft of a batch on its image and sends them together", async () => {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
  api.several.mockResolvedValue({ job_status: "complete" });
  render();
  act(() => host.querySelector<HTMLButtonElement>("#batch-start")!.click());
  act(() => buttons("Edit")[1].click());
  type(host.querySelector("textarea")!, "A better description");
  await act(async () => { buttons("Save draft")[0].click(); });
  expect(host.textContent).toContain("A better description");
  expect(host.textContent).not.toContain("description 2");

  // Giving up the drafts is asked about.
  await act(async () => { buttons("Cancel")[0].click(); });
  await act(async () => { buttons("Keep them")[0].click(); });
  expect(host.textContent).toContain("A better description");
  await act(async () => { buttons("Save all descriptions")[0].click(); });
  expect(api.several.mock.calls).toEqual([[{ updated: "1", edits: { 2: "A better description" } }]]);
});
