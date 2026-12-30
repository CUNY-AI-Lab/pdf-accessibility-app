// The app's pages with a made-up API, so each state can be opened directly.
import { expect, test as base, type Page } from "@playwright/test";
import type { AppliedChange, Job, ReviewTask, ValidationReport } from "../src/types";

const TIME = "2026-01-05T12:00:00Z";
const STEPS = ["classify", "ocr", "structure", "alt_text", "tagging", "validation", "fidelity"];

const RESULTS: Record<string, Record<string, unknown> | undefined> = {
  classify: { removed_protection: ["signature", "restrictions"] },
  alt_text: { llm_usage: { cost_usd: 1.416 } },
};

const NUMBERS = [
  { page: 12, was: "", now: "3.18", before: "as Example", after: "shows", times: 1 },
  { page: 3, was: "450", now: "540", before: "The fee is", after: "dollars, not refundable.", times: 1 },
  { page: 3, was: "vp)", now: "75", before: "", after: "", row: 4, column: 2, times: 1 },
  { page: 3, was: "l0", now: "10", before: "", after: "", times: 2 },
  { page: 3, was: "1".repeat(60), now: "", before: "", after: "", times: 1 },
];

/** The first `done` steps are complete and the next one is running. */
export function steps(done: number) {
  return STEPS.map((step_name, index) => ({
    step_name,
    status: index < done ? "complete" : index === done ? "running" : "pending",
  }));
}
/** One long unbroken name, as many uploads have. */
const LONG_NAME = "Introduction_to_Biology_Fall_2026_syllabus_final_version.pdf";

function job(id: string, status: string, rest: Partial<Job> = {}): Job {
  return {
    id, status, filename: `${id}.pdf`, original_filename: `${id}.pdf`, classification: "digital",
    page_count: 12, file_size_bytes: 2_400_000, created_at: TIME, updated_at: TIME,
    has_review_state: true, steps: steps(STEPS.length), ...rest,
  };
}
function figure(id: number, review_status: string): AppliedChange {
  return {
    id, change_type: "figure_semantics", title: `Figure ${id} on page ${id}`, detail: "The app wrote this description.",
    importance: "medium", review_status, reviewable: review_status === "pending_review",
    metadata: { figure_index: id, summary: "A chart with four bars." }, before: {}, after: { generated_text: `Chart ${id}.` },
  };
}
function task(id: number, task_type: string, blocking: boolean, metadata: Record<string, unknown>): ReviewTask {
  return {
    id, task_type, title: `Check the ${task_type.replaceAll("_", " ")}`, detail: "Compare the page with the output.", severity: "medium", blocking,
    status: "pending_review", source: "fidelity", metadata: { pages_to_check: [4], ...metadata },
  };
}
function validation(compliant: boolean): ValidationReport {
  return {
    compliant, standard: "PDF/UA-1", validator: "veraPDF", generated_at: TIME, summary: {},
    violations: compliant ? [] : [{ rule_id: "7.1-3", description: "Content is not tagged", severity: "error", count: 14, category: "structure", location: "Page 4", remediation_status: "needs_remediation", fix_hint: "Tag the remaining content." }],
    changes: [{ rule_id: "7.18.5-1", description: "Links must be tagged", severity: "error", baseline_count: 9, post_count: 0, remediation_status: "auto_remediated", category: "annotations" }],
    remediation: { auto_remediated_errors: 6, baseline_error_rules: 7, post_error_rules: compliant ? 0 : 1, ...(compliant ? { model_led_harness: { review: "passed", changed_numbers: NUMBERS } } : {}) },
    fidelity: { passed: compliant, summary: { blocking_tasks: compliant ? 0 : 1, advisory_tasks: 1 }, checks: ["pass", "fail", "warning", "skip"].map((status) => ({ check: `${status}_check`, status, message: "Checked.", metrics: { rate: 0.9 } })) },
    tagging: { headings_tagged: 14, tables_tagged: 2, figures_tagged: 3, title_set: true },
  };
}

const PIXEL = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkaPhfDwADIgGB0LkR2wAAAABJRU5ErkJggg==", "base64");

export class App {
  jobs = new Map<string, Job>([
    job("finished", "complete", { original_filename: LONG_NAME, validation_compliant: true, has_html: true, steps: steps(STEPS.length).map((step) => ({ ...step, result: RESULTS[step.step_name] })) }),
    job("held", "manual_remediation", { validation_compliant: false, has_html: true, classification: "scanned" }),
    job("running", "processing", { steps: steps(3) }),
    job("failed", "failed", { error: "The document could not be read.", steps: [...steps(2).slice(0, 2), { step_name: "structure", status: "failed", error: "The document could not be read." }] }),
    job("queued", "queued", { steps: [], ahead: 11 }),
    job("judged", "manual_remediation", { validation_compliant: true, issues_resolved: false }),
  ].map((item) => [item.id, item]));
  figures = [figure(1, "pending_review"), figure(2, "pending_review"), figure(3, "kept")];
  budget = { limit_usd: 5, remaining_usd: 3.75, pages_under_way: 0 };
  /** Answers every write with this error while set. */
  refuse: string | null = null;
  /** "down" drops every request; "signed_out" answers as Doorway does without a sign-in; "sign_in_ending" as the Worker does in its last hour. */
  trouble: "down" | "signed_out" | "sign_in_ending" | null = null;
  /** Files taken so far. */
  uploads: string[] = [];
  /** Runs once the next upload is taken. */
  afterUpload: (() => void) | null = null;
  private readonly resolved = new Set<number>();

  private readonly page: Page;
  constructor(page: Page) { this.page = page; }

  update(id: string, change: Partial<Job>) {
    const current = this.jobs.get(id);
    if (!current) throw new Error(`No job ${id}`);
    this.jobs.set(id, { ...current, ...change });
  }

  async start() {
    // Fonts and other outside requests stay out of the tests.
    await this.page.route((url) => url.hostname !== "localhost", (route) => route.abort());
    await this.page.route(/\/(api|health)(\/|\?|$)/, async (route) => {
      const url = new URL(route.request().url());
      const method = route.request().method();
      const [, , , id, view, target, action] = url.pathname.split("/");
      const json = (body: unknown, status = 200) => route.fulfill({ status, json: body });
      if (this.trouble === "down") return route.abort();
      if (this.trouble === "signed_out") return json({ error: { code: "session_invalid", message: "Your sign-in has expired or is no longer valid. Sign in again.", launch: "/launch/pdf-accessibility" } }, 401);
      if (url.pathname === "/health") return json({ status: "ok" });
      if (url.pathname.endsWith("/api/budget")) return json(this.budget);
      if (method !== "GET" && this.refuse) return json({ detail: this.refuse }, 409);
      if (method !== "GET" && this.trouble === "sign_in_ending") return json({ detail: "Your sign-in ends too soon for this PDF to finish." }, 401);
      if (!id && method === "POST") {
        this.uploads.push(url.searchParams.get("filename") ?? "");
        this.afterUpload?.();
        this.afterUpload = null;
        return json({ jobs: [this.jobs.get("running")] }, 201);
      }
      if (!id) {
        const status = url.searchParams.get("status");
        const jobs = [...this.jobs.values()].filter((item) => !status || item.status === status);
        return json({ jobs, total: jobs.length, sign_in_ending: this.trouble === "sign_in_ending" });
      }
      const found = this.jobs.get(id);
      if (!found) return json({ detail: "Job not found" }, 404);
      if (!view && method === "DELETE") {
        this.jobs.delete(id);
        return route.fulfill({ status: 204 });
      }
      if (!view) return json(found);
      if (view === "figures" || view === "pages") return route.fulfill({ contentType: "image/png", body: PIXEL });
      if (view === "preview") return route.fulfill({ contentType: "text/html", body: '<!doctype html><html lang="en"><title>Preview</title><main><h1>Preview</h1></main></html>' });
      if (view === "review-context") {
        const compliant = found.validation_compliant === true;
        const held = found.status === "manual_remediation";
        const issue = task(21, held ? "table_semantics" : "annotation_description", held, { poor_links: [{ page: 4 }], detected_tables: 2, llm_summary: "The table has two header rows." });
        const tasks = [issue, task(22, "reading_order", false, { hit_rate: 0.9 })].map((item) => this.resolved.has(item.id) ? { ...item, status: "resolved" } : item);
        return json({
          revision: `${found.id}:${found.updated_at}:${found.status}`,
          data: {
            repair: null, figures: this.figures, changes: this.figures.filter((item) => item.review_status === "pending_review"),
            tasks,
            validation: validation(compliant),
          },
        });
      }
      if (view === "applied-changes" && action === "edit") {
        const { text } = route.request().postDataJSON() as { text: string };
        this.figures = this.figures.map((item) => item.id === Number(target) ? { ...item, after: { edited_text: text } } : item);
        return json({ status: "edited", message: "", job_status: found.status });
      }
      if (view === "applied-changes" && action === "keep") {
        this.figures = this.figures.map((item) => item.id === Number(target) ? { ...item, review_status: "kept", reviewable: false } : item);
        // The Worker gives the job a new revision, which reloads the page's content.
        this.update(id, { updated_at: new Date(Date.parse(found.updated_at) + 1000).toISOString() });
        return json({ status: "kept", message: "", job_status: found.status });
      }
      if (view === "review-tasks" && (action === "resolve" || action === "reopen")) {
        if (action === "resolve") this.resolved.add(Number(target));
        else this.resolved.delete(Number(target));
        this.update(id, { issues_resolved: this.resolved.has(21), updated_at: new Date(Date.parse(found.updated_at) + 1000).toISOString() });
        return json({ status: action === "resolve" ? "resolved" : "pending_review", message: "", job_status: found.status });
      }
      return json({ detail: "Not in the made-up API" }, 404);
    });
  }

  async open(path: string) {
    await this.page.goto(path);
    await this.page.waitForLoadState("networkidle");
  }

  /** Waits for the app to tell screen reader users something. */
  async expectAnnounced(text: RegExp) {
    await expect(this.page.getByRole("status").filter({ hasText: text })).toHaveCount(1);
  }
}

export const test = base.extend<{ app: App }>({
  app: async ({ page }, provide) => {
    const app = new App(page);
    await app.start();
    await provide(app);
  },
});
export { expect };
