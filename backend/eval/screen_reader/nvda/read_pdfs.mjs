// Read PDFs with NVDA on Windows and save what it says (see docs/screen-reader-testing.md).
//
//   node read_pdfs.mjs --viewer chrome --out transcripts/chrome a.pdf b.pdf
//
// Viewers: chrome, firefox, acrobat (Adobe Acrobat Reader).
//
// For each PDF: open it in the viewer, then from the top of the document press
// Down Arrow (NVDA browse mode: next line) until the end, and from the top
// again press H (next heading) until NVDA says there is none. Each key press's
// speech is saved as one entry of `lines` or `headings` in <out>/<name>.json,
// which scripts/screen_reader_compare.py reads. NVDA is driven through
// Guidepup, which installs a portable NVDA and captures its speech.

import guidepup from "@guidepup/guidepup";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { setTimeout as delay } from "node:timers/promises";

const { nvda, windowsActivate, windowsQuit } = guidepup;

const MAX_LINES = 600;
const MAX_HEADINGS = 200;
// The end of the document: the same speech (or none) for this many presses in a row.
const SAME_AT_END = 3;

// A viewer: where it may be installed, how to find its window (a title that
// starts or ends with `title`, or else a window of one of `processes`), and
// how to open a PDF. `settle` is how long to wait after launching.
const VIEWERS = {
  // Chrome's PDF viewer follows the tags only with this experimental feature.
  chrome: {
    exes: ["C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"],
    title: "Google Chrome",
    settle: 8000,
    args: ({ profile, url }) => [
      `--user-data-dir=${profile}`,
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-extensions",
      "--disable-features=PdfOcr",
      "--enable-features=PdfTags",
      "--force-renderer-accessibility",
      "--start-maximized",
      url,
    ],
  },
  // Firefox's PDF viewer (pdf.js) maps the tags to ARIA roles by default.
  firefox: {
    exes: ["C:\\Program Files\\Mozilla Firefox\\firefox.exe"],
    title: "Mozilla Firefox",
    settle: 8000,
    prefs: [
      ["browser.shell.checkDefaultBrowser", false],
      ["browser.aboutwelcome.enabled", false],
      ["browser.startup.homepage_override.mstone", "ignore"],
      ["datareporting.policy.dataSubmissionPolicyBypassNotification", true],
      ["toolkit.telemetry.reportingpolicy.firstRun", false],
      ["browser.tabs.warnOnClose", false],
      ["pdfjs.enableAltText", false],
    ],
    args: ({ profile, url }) => ["-no-remote", "-profile", profile, url],
  },
  // Adobe Acrobat Reader, the 64-bit unified app or the 32-bit Reader. Its
  // window title is the document's title, so its window is found by process.
  // The workflow turns off Protected Mode and first-run screens before this
  // runs; any dialog left is closed with Escape (see openDocument).
  acrobat: {
    exes: [
      "C:\\Program Files\\Adobe\\Acrobat DC\\Acrobat\\Acrobat.exe",
      "C:\\Program Files (x86)\\Adobe\\Acrobat Reader DC\\Reader\\AcroRd32.exe",
    ],
    processes: ["Acrobat", "AcroRd32"],
    settle: 20000,
    args: ({ path }) => [path],
  },
};

function parseArgs(argv) {
  const options = { viewer: "chrome", out: "transcripts", pdfs: [] };
  for (let index = 0; index < argv.length; index++) {
    if (argv[index] === "--viewer") options.viewer = argv[++index];
    else if (argv[index] === "--out") options.out = argv[++index];
    else options.pdfs.push(argv[index]);
  }
  if (!VIEWERS[options.viewer]) throw new Error(`unknown viewer ${options.viewer}`);
  if (!options.pdfs.length) throw new Error("no PDFs given");
  return options;
}

async function spoken(action) {
  await nvda.clearSpokenPhraseLog();
  await action();
  return [...(await nvda.spokenPhraseLog())];
}

async function readUntilEnd(action, max, isEnd) {
  const entries = [];
  for (let index = 0; index < max; index++) {
    const phrases = await spoken(action);
    entries.push(phrases);
    if (isEnd(phrases)) break;
    const recent = entries.slice(-SAME_AT_END).map((entry) => JSON.stringify(entry));
    if (recent.length === SAME_AT_END && new Set(recent).size === 1) {
      entries.splice(entries.length - (SAME_AT_END - 1));
      break;
    }
  }
  return entries;
}

function powershell(script) {
  const result = spawnSync("powershell", ["-NoProfile", "-NonInteractive", "-Command", script], {
    encoding: "utf-8",
  });
  return (result.stdout ?? "").trim();
}

// The titles of the open windows, and a screenshot, to show what was on
// screen when NVDA read the document.
function windowTitles() {
  const out = powershell(
    "Get-Process | Where-Object { $_.MainWindowTitle } | " +
      "ForEach-Object { $_.ProcessName + ': ' + $_.MainWindowTitle }",
  );
  return out ? out.split(/\r?\n/) : [];
}

function screenshot(path) {
  powershell(
    "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; " +
      "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; " +
      "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; " +
      "[System.Drawing.Graphics]::FromImage($bmp).CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); " +
      `$bmp.Save('${path.replaceAll("'", "''")}')`,
  );
}

// Bring the viewer's window to the front. Guidepup's windowsActivate finds it
// by title; a viewer whose title is not known in advance is found by process
// and activated by process ID.
async function activate(viewer) {
  if (!viewer.processes) {
    await windowsActivate(viewer.exe, viewer.title);
    return;
  }
  const title = powershell(
    `$p = Get-Process -Name ${viewer.processes.join(",")} -ErrorAction SilentlyContinue | ` +
      "Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1; " +
      "if ($p) { [void](New-Object -ComObject WScript.Shell).AppActivate($p.Id); $p.MainWindowTitle }",
  );
  if (!title) throw new Error(`no window of ${viewer.processes.join(" or ")}`);
}

const SAYS_DIALOG = /\b(dialog|alert)\b/i;

// Launch the viewer on the PDF and bring it to the front. If NVDA announces a
// dialog (a first-run screen, a prompt), press Escape and look again, at most
// three times. Returns everything NVDA said while opening.
async function openDocument(viewer, pdf) {
  const profile = mkdtempSync(join(tmpdir(), `${basename(viewer.exe)}-`));
  if (viewer.prefs) {
    const lines = viewer.prefs.map(([key, value]) => `user_pref("${key}", ${JSON.stringify(value)});`);
    writeFileSync(join(profile, "user.js"), `${lines.join("\n")}\n`);
  }
  const path = resolve(pdf);
  const url = pathToFileURL(path).href;
  const child = spawn(viewer.exe, viewer.args({ profile, url, path }), { detached: true, stdio: "ignore" });
  child.unref();
  await delay(viewer.settle);
  await activate(viewer);
  await delay(4000);
  const opening = [[...(await nvda.spokenPhraseLog())]];
  for (let attempt = 0; attempt < 3 && opening.at(-1).some((phrase) => SAYS_DIALOG.test(phrase)); attempt++) {
    opening.push(
      await spoken(async () => {
        await nvda.press("Escape");
        await delay(2000);
        await activate(viewer);
        await delay(4000);
      }),
    );
  }
  return opening;
}

async function readPdf(viewer, pdf, shot) {
  const opening = await openDocument(viewer, pdf);
  const windows = windowTitles();
  screenshot(shot);

  await spoken(() => nvda.press("Control+Home"));
  const lines = await readUntilEnd(() => nvda.next(), MAX_LINES, () => false);

  await spoken(() => nvda.press("Control+Home"));
  const headings = await readUntilEnd(
    () => nvda.nextHeading(),
    MAX_HEADINGS,
    (phrases) => phrases.some((phrase) => /no next heading/i.test(phrase)),
  );

  await windowsQuit(basename(viewer.exe));
  await delay(3000);
  return { opening, windows, lines, headings };
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  const viewer = VIEWERS[options.viewer];
  viewer.exe = viewer.exes.find((exe) => existsSync(exe));
  if (!viewer.exe) throw new Error(`${options.viewer} is not installed at ${viewer.exes.join(" or ")}`);
  console.log(`${options.viewer}: ${viewer.exe}`);
  mkdirSync(options.out, { recursive: true });
  await nvda.start({
    capture: "initial",
    settings: {
      // No say-all when a document opens; long lines, so fewer presses.
      virtualBuffers: { autoSayAllOnPageLoad: false, maxLineLength: 250 },
    },
  });
  let failed = false;
  try {
    for (const pdf of options.pdfs) {
      const name = basename(pdf).replace(/(\.tagged)?\.pdf$/i, "");
      const started = Date.now();
      try {
        const reading = await readPdf(viewer, pdf, resolve(join(options.out, `${name}.png`)));
        const record = { viewer: options.viewer, nvda: nvda.version, pdf: basename(pdf), ...reading };
        writeFileSync(join(options.out, `${name}.json`), `${JSON.stringify(record, null, 1)}\n`);
        const seconds = Math.round((Date.now() - started) / 1000);
        console.log(`${name}: ${reading.lines.length} lines, ${reading.headings.length} headings, ${seconds}s`);
      } catch (error) {
        failed = true;
        console.error(`${name}: ${error?.stack ?? error}`);
        await windowsQuit(basename(viewer.exe)).catch(() => {});
      }
    }
  } finally {
    await nvda.stop();
  }
  process.exitCode = failed ? 1 : 0;
}

await main();
