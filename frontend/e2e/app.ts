// The app's pages with a made-up API, so each state can be opened directly.
import { expect, test as base, type Page } from "@playwright/test";
import type { AppliedChange, Job, ReviewTask, ValidationReport } from "../src/types";

const TIME = "2026-01-05T12:00:00Z";
const STEPS = ["classify", "ocr", "structure", "alt_text", "tagging", "validation", "fidelity"];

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
    remediation: { auto_remediated_errors: 6, baseline_error_rules: 7, post_error_rules: compliant ? 0 : 1 },
    fidelity: { passed: compliant, summary: { blocking_tasks: compliant ? 0 : 1, advisory_tasks: 1 }, checks: ["pass", "fail", "warning", "skip"].map((status) => ({ check: `${status}_check`, status, message: "Checked.", metrics: { rate: 0.9 } })) },
    tagging: { headings_tagged: 14, tables_tagged: 2, figures_tagged: 3, title_set: true },
  };
}

const PIXEL = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkaPhfDwADIgGB0LkR2wAAAABJRU5ErkJggg==", "base64");

export class App {
  jobs = new Map<string, Job>([
    job("finished", "complete", { original_filename: LONG_NAME, validation_compliant: true, has_html: true, steps: steps(STEPS.length).map((step) => step.step_name === "alt_text" ? { ...step, result: { llm_usage: { cost_usd: 1.416 } } } : step) }),
    job("held", "manual_remediation", { validation_compliant: false, has_html: true, classification: "scanned" }),
    job("running", "processing", { steps: steps(3) }),
    job("failed", "failed", { error: "The document could not be read.", steps: [...steps(2).slice(0, 2), { step_name: "structure", status: "failed", error: "The document could not be read." }] }),
    job("queued", "queued", { steps: [], ahead: 11 }),
  ].map((item) => [item.id, item]));
  figures = [figure(1, "pending_review"), figure(2, "pending_review"), figure(3, "kept")];
  budget = { limit_usd: 5, remaining_usd: 3.75, pages_under_way: 0 };
  /** Answers every write with this error while set. */
  refuse: string | null = null;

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
      if (url.pathname === "/health") return json({ status: "ok" });
      if (url.pathname.endsWith("/api/budget")) return json(this.budget);
      if (url.pathname.endsWith("/api/options")) return json({ email_when_done: true });
      if (method !== "GET" && this.refuse) return json({ detail: this.refuse }, 409);
      if (!id && method === "POST") return json({ jobs: [this.jobs.get("running")] }, 201);
      if (!id) {
        const status = url.searchParams.get("status");
        const jobs = [...this.jobs.values()].filter((item) => !status || item.status === status);
        return json({ jobs, total: jobs.length });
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
        return json({
          revision: `${found.id}:${found.updated_at}:${found.status}`,
          data: {
            repair: null, figures: this.figures, changes: this.figures.filter((item) => item.review_status === "pending_review"),
            tasks: [task(21, compliant ? "annotation_description" : "table_semantics", !compliant, { poor_links: [{ page: 4 }], detected_tables: 2, llm_summary: "The table has two header rows." }), task(22, "reading_order", false, { hit_rate: 0.9 })],
            validation: validation(compliant),
          },
        });
      }
      if (view === "applied-changes" && action === "keep") {
        this.figures = this.figures.map((item) => item.id === Number(target) ? { ...item, review_status: "kept", reviewable: false } : item);
        // The Worker gives the job a new revision, which reloads the page's content.
        this.update(id, { updated_at: new Date(Date.parse(found.updated_at) + 1000).toISOString() });
        return json({ status: "kept", message: "", job_status: found.status });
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
