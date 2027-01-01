import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { type App, chooseFiles, expect, steps, test } from "./app";

const resolve = (page: Page) => page.getByRole("button", { name: /^Mark as resolved Check the table/ }).click();

const PAGES: { name: string; path: string; prepare?: (page: Page, app: App) => Promise<void> }[] = [
  { name: "upload", path: "/" },
  { name: "upload with files chosen", path: "/", prepare: (page) => chooseFiles(page, "a.pdf", "b.pdf") },
  { name: "upload that would go over the budget", path: "/", prepare: async (page) => {
    await chooseFiles(page, "a.pdf", "b.pdf");
    await expect(page.getByText("Check your budget.")).toBeVisible();
  } },
  { name: "dashboard", path: "/dashboard" },
  { name: "delete dialog", path: "/dashboard", prepare: (page) => page.getByRole("button", { name: /^Delete Introduction/ }).click() },
  { name: "running job", path: "/jobs/running" },
  { name: "failed job", path: "/jobs/failed" },
  { name: "missing job", path: "/jobs/missing" },
  { name: "finished job with details", path: "/jobs/finished", prepare: (page) => page.getByRole("button", { name: "Technical Details" }).click() },
  { name: "finished job with its changed numbers", path: "/jobs/finished", prepare: (page) => page.getByText(/^Numbers to check/).click() },
  { name: "held job with details", path: "/jobs/held", prepare: (page) => page.getByRole("button", { name: "Technical Details" }).click() },
  { name: "review", path: "/jobs/finished/review", prepare: (page) => page.getByText("Ask the AI again").first().click() },
  { name: "review of a held job", path: "/jobs/held/review" },
  { name: "review with every issue resolved", path: "/jobs/judged/review", prepare: async (page) => {
    await resolve(page);
    await expect(page.getByRole("button", { name: /^Reopen/ })).toBeVisible();
  } },
  { name: "job with every issue resolved", path: "/jobs/judged/review", prepare: async (page) => {
    await resolve(page);
    await page.getByRole("link", { name: "Back to result" }).click();
    await expect(page.getByRole("heading", { name: "Every issue marked as resolved" })).toBeVisible();
  } },
  { name: "dashboard with a reviewed PDF", path: "/dashboard", prepare: async (page, app) => {
    app.update("judged", { issues_resolved: true });
    await page.reload();
    await expect(page.getByText("Reviewed")).toBeVisible();
  } },
  ...(["down", "signed_out", "sign_in_ending"] as const).map((trouble) => ({ name: `upload with the app ${trouble}`, path: "/", prepare: async (page: Page, app: App) => {
    await chooseFiles(page, "a.pdf");
    app.trouble = trouble;
    await page.getByRole("button", { name: "Start Processing" }).click();
    await expect(trouble === "down" ? page.getByText(/can't be reached/).first() : page.locator("[data-notice]")).toBeVisible();
    await expect(page.getByRole("button", { name: "Start Processing" })).toBeEnabled();
  } })),
  { name: "review while editing", path: "/jobs/finished/review", prepare: (page) => page.getByRole("button", { name: /^Edit Image 1/ }).click() },
  { name: "review preview tab", path: "/jobs/finished/review", prepare: (page) => page.getByRole("tab", { name: /preview/ }).click() },
  { name: "review with several drafts", path: "/jobs/held/review", prepare: async (page) => {
    await page.getByRole("button", { name: "Edit several descriptions at once" }).click();
    await page.getByRole("button", { name: /^Edit Image 1/ }).click();
    await page.getByRole("button", { name: "Save draft" }).click();
  } },
  { name: "asking before leaving", path: "/", prepare: async (page) => {
    await chooseFiles(page, "a.pdf", "syllabus.docx");
    await page.getByRole("link", { name: "Dashboard" }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
  } },
  { name: "job with a repaired copy", path: "/jobs/repaired" },
  { name: "review with a repaired copy", path: "/jobs/repaired/review" },
  { name: "review that is not ready", path: "/jobs/running/review" },
  { name: "unknown address", path: "/nowhere" },
];

for (const { name, path, prepare } of PAGES) {
  test(`${name}: passes axe and fits a 320-pixel window`, async ({ app, page }) => {
    await app.open(path);
    await prepare?.(page, app);
    // Judge the page as it settles: text halfway through a fade has colors nobody reads.
    await page.evaluate(async () => {
      const ending = document.getAnimations().filter((animation) => animation.effect?.getComputedTiming().endTime !== Infinity);
      await Promise.allSettled(ending.map((animation) => animation.finished));
    });
    // The preview frame runs no scripts, so axe cannot look inside it.
    const { violations } = await new AxeBuilder({ page }).exclude("iframe").analyze();
    expect(violations.map(({ id, nodes }) => ({ id, nodes: nodes.map((node) => node.html) }))).toEqual([]);

    // 1280 pixels at 400% zoom. Content must reflow, not scroll sideways.
    await page.setViewportSize({ width: 320, height: 640 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  });
}

test("says what a PDF cost and what protection it lost, when that is known", async ({ app, page }) => {
  await app.open("/jobs/finished");
  await expect(page.getByText("Used about $1.42 of your model budget")).toBeVisible();
  await expect(page.getByText(/digital signature/)).toBeVisible();
  await app.open("/jobs/held");
  await expect(page.getByRole("heading", { name: "What we did" })).toBeVisible();
  await expect(page.getByText(/model budget|digital signature/)).toHaveCount(0);
});

test("lists the numbers the AI changed by page, for a person to check", async ({ app, page }) => {
  await app.open("/jobs/finished");
  const change = page.getByRole("listitem").filter({ hasText: "450" });
  await expect(change).toBeHidden();
  await page.getByText(/^Numbers to check/).press("Enter");
  await expect(change).toContainText("540");
  await expect(change).toContainText("The fee is 540 dollars");
  await expect(page.getByRole("heading", { name: /^Page \d+$/ })).toHaveText(["Page 3", "Page 12"]);
  await expect(page.getByRole("listitem").filter({ hasText: "vp)" })).toContainText(/row 4, column 2/);

  await app.open("/jobs/held");
  await expect(page.getByRole("heading", { name: "What we did" })).toBeVisible();
  await expect(page.getByText(/^Numbers to check/)).toHaveCount(0);
});

test("warns about the budget before an upload, and still sends the files", async ({ app, page }) => {
  await app.open("/");
  await chooseFiles(page, "a.pdf");
  await app.expectAnnounced(/^60 pages: about \$3\.00\. .*could go over/);
  await chooseFiles(page, "b.pdf");
  await app.expectAnnounced(/^120 pages: about \$6\.00\. .*will probably go over/);
  const sent = page.waitForRequest((request) => request.method() === "POST" && request.url().includes("/api/jobs"));
  await page.getByRole("button", { name: "Start Processing" }).click();
  expect((await sent).url()).toContain("pages=60");
});

test("asks for an email only when the person ticks the box", async ({ app, page }) => {
  const send = async () => {
    const sent = page.waitForRequest((request) => request.method() === "POST" && request.url().includes("/api/jobs"));
    await page.getByRole("button", { name: "Start processing" }).click();
    return new URL((await sent).url()).searchParams.get("email");
  };
  const box = page.getByRole("checkbox", { name: "Email me when they're done" });
  await app.open("/");
  await chooseFiles(page, "a.pdf");
  await expect(box).not.toBeChecked();
  expect(await send()).toBeNull();
  await app.open("/");
  await chooseFiles(page, "a.pdf");
  await box.check();
  expect(await send()).toBe("1");
});

test("says when a running job finishes, but not when it was already finished", async ({ app, page }) => {
  await app.open("/jobs/running");
  const progress = page.getByRole("listitem");
  await expect(progress.nth(0)).toContainText("Done");
  await expect(progress.nth(3)).toContainText("In progress");
  await expect(progress.nth(6)).toContainText("Not started");

  app.update("running", { status: "complete", validation_compliant: true, steps: steps(7), updated_at: "2026-01-05T12:05:00Z" });
  await app.expectAnnounced(/Your PDF is ready/);

  await app.open("/jobs/finished");
  await expect(page.getByRole("heading", { name: "Your PDF is ready" })).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: /ready/ })).toHaveCount(0);
});

test("says when a PDF on the dashboard finishes", async ({ app }) => {
  await app.open("/dashboard");
  app.update("running", { status: "failed", steps: steps(7) });
  await app.expectAnnounced(/running\.pdf: Failed/);
});

test("choosing, removing, and failing to send files is announced and keeps focus", async ({ app, page }) => {
  await app.open("/");
  await chooseFiles(page, "a.pdf", "b.pdf");
  await app.expectAnnounced(/2 PDFs/);
  await page.getByRole("button", { name: "Remove a.pdf" }).press("Enter");
  await app.expectAnnounced(/Removed a\.pdf/);
  app.refuse = "Uploads are paused.";
  const start = page.getByRole("button", { name: /Start processing/ });
  await start.press("Enter");
  await expect(page.getByRole("listitem").filter({ hasText: "b.pdf" })).toContainText("Uploads are paused.");
  await app.expectAnnounced(/1 not sent/);
  await expect(start).toBeFocused();
});

test("deleting a PDF is announced and moves focus to the next one", async ({ app, page }) => {
  await app.open("/dashboard");
  await page.getByRole("button", { name: "Delete held.pdf" }).press("Enter");
  await page.getByRole("dialog").getByRole("button", { name: "Delete" }).press("Enter");
  await app.expectAnnounced(/Deleted held\.pdf/);
  await expect(page.getByRole("link", { name: "running.pdf" })).toBeFocused();
});

test("a PDF that can't be deleted says so once, and focus stays in the dialog", async ({ app, page }) => {
  await app.open("/dashboard");
  await page.getByRole("button", { name: "Delete held.pdf" }).press("Enter");
  const dialog = page.getByRole("dialog");
  const confirm = dialog.getByRole("button", { name: "Delete" });
  app.trouble = "down";
  await confirm.press("Enter");
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);
  await expect(confirm).toBeFocused();
  app.trouble = null;
  await confirm.press("Enter");
  await app.expectAnnounced(/Deleted held\.pdf/);
});

test("the technical details button says whether it is open", async ({ app, page }) => {
  await app.open("/jobs/finished");
  const details = page.getByRole("button", { name: "Technical Details" });
  await expect(details).toHaveAttribute("aria-expanded", "false");
  await details.press("Enter");
  await expect(details).toHaveAttribute("aria-expanded", "true");
});

test("review buttons name their figure, and focus stays on the work", async ({ app, page }) => {
  await app.open("/jobs/finished/review");
  for (const action of ["Edit", "Mark as decorative", "Keep", "Undo"]) {
    for (const id of [1, 2]) await expect(page.getByRole("button", { name: `${action} Image ${id}` })).toHaveCount(1);
  }

  const edit = page.getByRole("button", { name: "Edit Image 1" });
  await edit.press("Enter");
  await expect(page.getByRole("textbox", { name: "Alt text" })).toBeFocused();
  await page.getByRole("button", { name: "Cancel", exact: true }).press("Enter");
  await expect(edit).toBeFocused();

  const keep = page.getByRole("button", { name: "Keep Image 1" });
  app.refuse = "The output changed.";
  await keep.press("Enter");
  await expect(page.getByRole("alert").first()).toContainText("The output changed.");
  await expect(keep).toBeFocused();
  app.refuse = null;

  await keep.press("Enter");
  await app.expectAnnounced(/Kept: Image 1/);
  await expect(page.getByRole("heading", { name: "Image 2" })).toBeFocused();
  await page.getByRole("button", { name: "Keep Image 2" }).press("Enter");
  await expect(page.getByRole("heading", { name: "Review", exact: true })).toBeFocused();
});

test("a description that cannot be saved keeps its text and focus", async ({ app, page }) => {
  await app.open("/jobs/finished/review");
  await page.getByRole("button", { name: "Edit Image 2" }).press("Enter");
  await page.keyboard.type(" More.");
  app.refuse = "The output changed.";
  const save = page.getByRole("button", { name: "Save", exact: true });
  await save.press("Enter");
  await expect(page.getByRole("alert").first()).toContainText("The output changed.");
  await expect(save).toBeFocused();
  await expect(page.getByRole("textbox", { name: "Alt text" })).toHaveValue(/More\./);
});

test("tabbing backwards never leaves focus behind the header", async ({ app, page }) => {
  await page.setViewportSize({ width: 1280, height: 600 });
  for (const path of ["/jobs/held/review", "/jobs/finished"]) {
    await app.open(path);
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await page.getByRole("link", { name: "Report a problem" }).focus();
    for (let presses = 0; presses < 60; presses++) {
      await page.keyboard.press("Shift+Tab");
      const { inHeader, hidden, name } = await page.evaluate(() => {
        const header = document.querySelector("header")!;
        const focused = document.activeElement!;
        const box = focused.getBoundingClientRect();
        return { inHeader: header.contains(focused), hidden: box.bottom <= header.getBoundingClientRect().bottom, name: focused.id || focused.textContent };
      });
      if (inHeader) break;
      expect(hidden, `${path}: ${name}`).toBe(false);
    }
  }
});
