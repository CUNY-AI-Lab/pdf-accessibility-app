// What a person has typed, chosen or decided stays when something goes wrong around it.
import type { Page } from "@playwright/test";
import { chooseFiles, expect, test } from "./app";

const names = (page: Page) => page.getByText(/^[abc]\.pdf$/);

test("files not yet sent are still there after the sign-in ends partway", async ({ app, page }) => {
  await app.open("/");
  await chooseFiles(page, "a.pdf", "b.pdf", "c.pdf");
  app.afterUpload = () => { app.trouble = "signed_out"; };
  const start = page.getByRole("button", { name: "Start Processing" });
  await start.click();
  const signIn = page.getByRole("link", { name: /Sign in again/ });
  await expect(signIn).toHaveAttribute("href", "/launch/pdf-accessibility");
  await expect(signIn).toHaveAttribute("target", "_blank");
  // What was sent has left the list. The rest wait for the sign-in instead of each being refused in turn.
  await expect(names(page)).toHaveText(["b.pdf", "c.pdf"]);
  await expect(page.getByText(/wasn't sent/)).toHaveCount(0);

  app.trouble = null;
  await start.click();
  await page.waitForURL("**/dashboard");
  expect(app.uploads).toEqual(["a.pdf", "b.pdf", "c.pdf"]);
});

test("a description being written is still there after the sign-in ends", async ({ app, page }) => {
  await app.open("/jobs/finished/review");
  await page.getByRole("button", { name: "Edit Image 2" }).click();
  const box = page.getByRole("textbox", { name: "Alt text" });
  await box.fill("Two bars, the second twice as tall.");
  app.trouble = "signed_out";
  const save = page.getByRole("button", { name: "Save", exact: true });
  await save.click();
  await expect(page.getByRole("link", { name: /Sign in again/ })).toBeVisible();
  await expect(box).toHaveValue("Two bars, the second twice as tall.");

  // Signed in again in the other tab, the notice goes by itself and the save works.
  app.trouble = null;
  await expect(page.getByRole("link", { name: /Sign in again/ })).toHaveCount(0);
  await app.expectAnnounced(/signed in again/);
  await save.click();
  await page.waitForURL("**/jobs/finished");
  expect(app.remade).toEqual(['edit 2 {"text":"Two bars, the second twice as tall."}']);
});

test("a page with nothing to lose goes straight to sign-in", async ({ app, page }) => {
  await app.open("/jobs/running");
  app.trouble = "signed_out";
  await page.waitForURL("**/launch/pdf-accessibility");
});

test("feedback being typed on one figure stays when another is kept", async ({ app, page }) => {
  await app.open("/jobs/finished/review");
  await page.getByText("Ask the AI again").last().click();
  const box = page.getByRole("textbox").last();
  await box.fill("Say which building it is");
  await page.getByRole("button", { name: /^Keep/ }).first().click();
  await app.expectAnnounced(/^Kept/);
  await expect(page.getByRole("button", { name: /^Keep/ }).last()).toBeEnabled();
  await expect(box).toHaveValue("Say which building it is");
});

test("a sign-in too near its end says to sign out first, and keeps the files", async ({ app, page }) => {
  await app.open("/");
  await chooseFiles(page, "a.pdf", "b.pdf");
  app.trouble = "sign_in_ending";
  await page.getByRole("button", { name: "Start Processing" }).click();
  // Signing in again while still signed in would only bring back the same sign-in.
  const signOut = page.getByRole("button", { name: /Sign out/ });
  await expect(signOut).toBeVisible();
  expect(await signOut.evaluate((button: HTMLButtonElement) => ({ to: button.form?.getAttribute("action"), by: button.form?.method, in: button.form?.target })))
    .toEqual({ to: "/auth/logout", by: "post", in: "_blank" });
  await expect(names(page)).toHaveCount(2);
});

test("a dropped connection leaves the page as it was, and mends by itself", async ({ app, context, page }) => {
  await app.open("/jobs/finished/review");
  await page.getByRole("button", { name: "Edit Image 2" }).click();
  const box = page.getByRole("textbox", { name: "Alt text" });
  await box.fill("My long draft");
  // A laptop wakes: the browser says it is online before anything can be reached.
  app.trouble = "down";
  await context.setOffline(true);
  await context.setOffline(false);
  const notice = page.locator("[data-notice=unreachable]");
  await expect(notice).toBeVisible();
  await expect(box).toHaveValue("My long draft");
  app.trouble = null;
  await expect(notice).toHaveCount(0, { timeout: 20_000 });
  await expect(box).toHaveValue("My long draft");
});

test("a page opened while the app can't be reached loads once it can", async ({ app, page }) => {
  app.trouble = "down";
  await page.goto("/jobs/finished");
  await expect(page.locator("[data-notice=unreachable]")).toBeVisible();
  app.trouble = null;
  await expect(page.getByRole("heading", { name: "Your PDF is ready" })).toBeVisible({ timeout: 20_000 });
});

test("a resolved issue is shown as resolved everywhere, and can be reopened", async ({ app, page }) => {
  await app.open("/jobs/judged/review");
  const issue = page.getByRole("heading", { name: "Check the table semantics" });
  await page.getByRole("button", { name: "Mark as resolved Check the table semantics" }).click();
  await app.expectAnnounced(/Marked as resolved: Check the table/);
  await expect(page.getByRole("heading", { name: "Resolved", exact: true })).toBeVisible();
  await expect(issue).toBeVisible();

  await page.getByRole("link", { name: "Back to result" }).click();
  await expect(page.getByRole("heading", { name: "Every issue marked as resolved" })).toBeVisible();
  await page.getByRole("link", { name: "Dashboard", exact: true }).first().click();
  const card = page.getByRole("article").filter({ hasText: "judged.pdf" });
  await expect(card).toContainText("Reviewed");
  await expect(card).not.toContainText("Needs");

  await card.getByRole("link").click();
  await page.getByRole("link", { name: /^Review/ }).click();
  await page.getByRole("button", { name: "Reopen Check the table semantics" }).click();
  await app.expectAnnounced(/Reopened: Check the table/);
  await expect(issue).toBeFocused();
  await expect(page.getByRole("heading", { name: "Issues to review" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Resolved", exact: true })).toHaveCount(0);
});

test("closing the tab asks first when something would be lost", async ({ app, page }) => {
  await app.open("/jobs/finished/review");
  await page.getByRole("button", { name: "Edit Image 2" }).click();
  await page.getByRole("textbox", { name: "Alt text" }).fill("Half a descrip");
  const asked = page.waitForEvent("dialog");
  await page.close({ runBeforeUnload: true });
  const dialog = await asked;
  expect(dialog.type()).toBe("beforeunload");
  await dialog.dismiss();
});

test("leaving a page inside the app asks first when something would be lost", async ({ app, page }) => {
  await app.open("/jobs/finished");
  await page.getByRole("link", { name: /^Review/ }).click();
  await page.getByRole("button", { name: "Edit Image 2" }).click();
  const box = page.getByRole("textbox", { name: "Alt text" });
  await box.fill("Half a descrip");
  const dialog = page.getByRole("dialog");

  const back = page.getByRole("link", { name: "Back to result" });
  await back.press("Enter");
  await expect(dialog.getByRole("button", { name: "Stay" })).toBeFocused();
  await dialog.getByRole("button", { name: "Stay" }).press("Enter");
  await expect(back).toBeFocused();
  await expect(box).toHaveValue("Half a descrip");

  await page.goBack();
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page).toHaveURL(/\/review$/);
  await expect(box).toHaveValue("Half a descrip");

  await page.goBack();
  await expect(dialog).toBeVisible();
  // The browser can report the last closing only once the dialog is open again.
  await dialog.dispatchEvent("close");
  await dialog.getByRole("button", { name: "Leave" }).click();
  await expect(page.getByRole("heading", { name: "Your PDF is ready" })).toBeVisible();
  // With nothing left to lose, nothing is asked.
  await page.getByRole("link", { name: /^Review/ }).click();
  await page.getByRole("link", { name: "Dashboard" }).first().click();
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();
});

test("someone who leaves while files are being sent stays where they went, and no more are sent", async ({ app, page }) => {
  await app.open("/");
  await chooseFiles(page, "a.pdf", "b.pdf");
  let answer = () => {};
  const taken = new Promise<void>((sent) => {
    app.afterUpload = () => { sent(); return new Promise((resolve) => { answer = resolve; }); };
  });
  await page.getByRole("button", { name: "Start processing" }).click();
  await taken;
  await page.getByRole("link", { name: "Dashboard" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Leave" }).click();
  await page.getByRole("link", { name: "held.pdf" }).click();
  await expect(page.getByRole("heading", { name: "held.pdf" })).toBeVisible();
  const settled = page.waitForResponse((response) => response.request().method() === "POST");
  answer();
  await settled;
  await page.waitForLoadState("networkidle");
  await expect(page).toHaveURL(/\/jobs\/held$/);
  expect(app.uploads).toEqual(["a.pdf"]);
});

test("a lost connection stops the sending once, and says how many are left", async ({ app, page }) => {
  await app.open("/");
  await chooseFiles(page, "a.pdf", "b.pdf", "c.pdf");
  app.afterUpload = () => { app.trouble = "down"; };
  const start = page.getByRole("button", { name: "Start processing" });
  await start.click();
  await app.expectAnnounced(/1 sent, 2 not sent/);
  await expect(names(page)).toHaveText(["b.pdf", "c.pdf"]);
  await expect(page.getByText(/^2 not sent yet/)).toBeVisible();
  app.trouble = null;
  await start.click();
  await page.waitForURL("**/dashboard");
  expect(app.uploads).toEqual(["a.pdf", "b.pdf", "c.pdf"]);
});

test("a PDF dropped beside the drop zone does not replace the page", async ({ app, page }) => {
  await app.open("/");
  const drop = (selector: string, name: string, type: string) => page.locator(selector).evaluate((target, [fileName, fileType]) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(["%PDF-1.7"], fileName, { type: fileType }));
    // The browser opens a dropped file itself unless the page takes these events.
    return ["dragover", "drop"].map((kind) => !target.dispatchEvent(new DragEvent(kind, { dataTransfer, bubbles: true, cancelable: true })));
  }, [name, type]);
  expect(await drop("h1", "a.pdf", "application/pdf")).toEqual([true, true]);
  await expect(names(page)).toHaveCount(0);
  await drop("button:has-text('Upload PDFs')", "a.pdf", "application/pdf");
  await expect(names(page)).toHaveCount(1);
  await drop("button:has-text('Upload PDFs')", "syllabus.docx", "application/msword");
  await expect(page.getByRole("listitem").filter({ hasText: "syllabus.docx" })).toContainText("Not a PDF");
  await app.expectAnnounced(/1 file can't be sent/);
});
