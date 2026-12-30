// Finding out how a PDF came out, getting its files, and changing what the app decided.
import { expect, steps, test } from "./app";

test("a download starts only once the app has said the file is there", async ({ app, page }) => {
  await app.open("/jobs/finished");
  const link = page.getByRole("link", { name: "Download accessible PDF" });
  const started = page.waitForEvent("download");
  await link.press("Enter");
  expect((await started).url()).toContain("/api/jobs/finished/download");

  let downloads = 0;
  page.on("download", () => { downloads += 1; });
  app.trouble = "down";
  await link.click();
  await expect(page.getByRole("alert")).toContainText("can't be reached");
  await expect(link).toBeFocused();

  app.trouble = null;
  app.jobs.delete("finished");
  await link.click();
  await expect(page.getByRole("heading", { name: "PDF not found" })).toBeVisible();
  expect(downloads).toBe(0);
});

for (const { path, name } of [
  { path: "/jobs/finished", name: "Download accessible PDF" },
  { path: "/jobs/finished", name: "Accessible HTML" },
  { path: "/jobs/finished", name: "Download report" },
  { path: "/jobs/repaired/review", name: "Download the checked PDF" },
  { path: "/dashboard", name: "Download course pack" },
  { path: "/dashboard", name: "Download all reports" },
]) {
  test(`${name} on ${path} goes to sign in once the sign-in has ended, and saves nothing`, async ({ app, page }) => {
    // Nothing on the dashboard is running, so no other request would notice.
    for (const id of ["running", "queued"]) app.jobs.delete(id);
    await app.open(path);
    let downloads = 0;
    page.on("download", () => { downloads += 1; });
    app.trouble = "signed_out";
    await page.getByRole("link", { name }).first().click();
    await page.waitForURL("**/launch/pdf-accessibility");
    expect(downloads).toBe(0);
  });
}

test("a filtered dashboard keeps up, and focus stays on it when a card goes", async ({ app, page }) => {
  await app.open("/dashboard");
  await page.getByRole("button", { name: "Processing", exact: true }).click();
  await page.getByRole("link", { name: "running.pdf" }).focus();
  app.update("running", { status: "complete", validation_compliant: true, steps: steps(7) });
  await app.expectAnnounced(/running\.pdf: Complete/);
  await expect(page.getByRole("article")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeFocused();
  await page.getByRole("button", { name: "Complete", exact: true }).click();
  await expect(page.getByRole("link", { name: "running.pdf" })).toBeVisible();
});

test("the dashboard says how many PDFs the course pack holds and leaves out", async ({ app, page }) => {
  await app.open("/dashboard");
  // One is complete; three are held.
  await expect(page.getByRole("link", { name: "Download course pack" })).toHaveAccessibleDescription(/ 1 PDF .* 3 /);
});

test("an image can be marked as decorative, whether or not it was looked over", async ({ app, page }) => {
  for (const id of [2, 3]) {
    app.update("finished", { status: "complete" });
    await app.open("/jobs/finished/review");
    await page.getByRole("button", { name: `Mark as decorative Image ${id}` }).press("Enter");
    await app.expectAnnounced(new RegExp(`Marked as decorative: Image ${id}`));
    await page.waitForURL("**/jobs/finished");
  }
  expect(app.remade).toEqual(["mark-decorative 2", "mark-decorative 3"]);
});

test("someone who sends a copy they fixed is told how that copy did", async ({ app, page }) => {
  await app.open("/jobs/held/review");
  await page.getByLabel("Your repaired PDF").setInputFiles({ name: "fixed.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7") });
  await page.getByRole("button", { name: "Check my copy" }).click();
  await page.waitForURL("**/jobs/held");
  await expect(page.getByRole("heading", { name: "Progress" })).toBeVisible();
  app.update("held", { status: "manual_remediation", has_repair_check: true, updated_at: "2026-01-05T13:00:00Z" });
  await app.expectAnnounced(/repaired copy passed/);
  await expect(page.getByRole("heading", { level: 2 }).first()).toHaveText("Your repaired copy");
});

test("a held PDF leads to its issues, and a failed one to uploading it again", async ({ app, page }) => {
  await app.open("/jobs/held");
  await page.getByRole("link", { name: /^See the issue/ }).click();
  await expect(page.getByRole("heading", { name: "Check the table semantics" })).toBeVisible();
  await app.open("/jobs/failed");
  await expect(page.getByText("The document could not be read.")).toBeVisible();
  await page.getByRole("link", { name: "Upload again" }).click();
  await expect(page.getByRole("button", { name: /Upload PDFs/ })).toBeVisible();
});

test("what is chosen can be told apart in forced colors", async ({ app, page }) => {
  await page.emulateMedia({ forcedColors: "active" });
  const look = (name: string) => page.getByText(name, { exact: true }).first().evaluate((element) => {
    const { textDecorationLine, borderBottomColor } = getComputedStyle(element);
    return `${textDecorationLine} ${borderBottomColor}`;
  });
  await app.open("/dashboard");
  expect(await look("All")).not.toBe(await look("Failed"));
  expect(await page.getByRole("link", { name: "Dashboard" }).evaluate((link) => getComputedStyle(link).textDecorationLine)).toBe("underline");
  await app.open("/jobs/finished/review");
  expect(await look("PDF review")).not.toBe(await look("Screen-reader preview"));
});
