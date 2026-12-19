// Read PDFs with NVDA on Windows and save what it says (see docs/screen-reader-testing.md).
//
//   node read_pdfs.mjs --viewer chrome --out transcripts/chrome a.pdf b.pdf
//
// For each PDF: open it in the viewer, then from the top of the document press
// Down Arrow (NVDA browse mode: next line) until the end, and from the top
// again press H (next heading) until NVDA says there is none. Each key press's
// speech is saved as one entry of `lines` or `headings` in <out>/<name>.json,
// which scripts/screen_reader_compare.py reads. NVDA is driven through
// Guidepup, which installs a portable NVDA and captures its speech.

import guidepup from "@guidepup/guidepup";
import { spawn } from "node:child_process";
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

const VIEWERS = {
  // Chrome's PDF viewer follows the tags only with this experimental feature.
  chrome: {
    exe: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    image: "chrome.exe",
    title: "Google Chrome",
    args: (profile, url) => [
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
    exe: "C:\\Program Files\\Mozilla Firefox\\firefox.exe",
    image: "firefox.exe",
    title: "Mozilla Firefox",
    prefs: [
      ["browser.shell.checkDefaultBrowser", false],
      ["browser.aboutwelcome.enabled", false],
      ["browser.startup.homepage_override.mstone", "ignore"],
      ["datareporting.policy.dataSubmissionPolicyBypassNotification", true],
      ["toolkit.telemetry.reportingpolicy.firstRun", false],
      ["browser.tabs.warnOnClose", false],
      ["pdfjs.enableAltText", false],
    ],
    args: (profile, url) => ["-no-remote", "-profile", profile, url],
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

async function readPdf(viewer, pdf) {
  const profile = mkdtempSync(join(tmpdir(), `${viewer.image}-`));
  if (viewer.prefs) {
    const lines = viewer.prefs.map(([key, value]) => `user_pref("${key}", ${JSON.stringify(value)});`);
    writeFileSync(join(profile, "user.js"), `${lines.join("\n")}\n`);
  }
  const url = pathToFileURL(resolve(pdf)).href;
  const child = spawn(viewer.exe, viewer.args(profile, url), { detached: true, stdio: "ignore" });
  child.unref();
  await delay(8000);
  await windowsActivate(viewer.exe, viewer.title);
  await delay(4000);
  const opening = [...(await nvda.spokenPhraseLog())];

  await spoken(() => nvda.press("Control+Home"));
  const lines = await readUntilEnd(() => nvda.next(), MAX_LINES, () => false);

  await spoken(() => nvda.press("Control+Home"));
  const headings = await readUntilEnd(
    () => nvda.nextHeading(),
    MAX_HEADINGS,
    (phrases) => phrases.some((phrase) => /no next heading/i.test(phrase)),
  );

  await windowsQuit(viewer.image);
  await delay(3000);
  return { opening, lines, headings };
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  const viewer = VIEWERS[options.viewer];
  if (!existsSync(viewer.exe)) throw new Error(`${options.viewer} is not installed at ${viewer.exe}`);
  mkdirSync(options.out, { recursive: true });
  await nvda.start({
    capture: "initial",
    settings: {
      // No say-all when a document opens; long lines, so fewer presses.
      virtualBuffers: { autoSayAllOnPageLoad: false, maxLineLength: 250 },
      // Symbol level "none": punctuation and symbols are not spoken ("slash",
      // "dot", "bullet"), so the speech compares with the text word for word.
      speech: { symbolLevel: 0 },
    },
  });
  let failed = false;
  try {
    for (const pdf of options.pdfs) {
      const name = basename(pdf).replace(/(\.tagged)?\.pdf$/i, "");
      const started = Date.now();
      try {
        const reading = await readPdf(viewer, pdf);
        const record = { viewer: options.viewer, nvda: nvda.version, pdf: basename(pdf), ...reading };
        writeFileSync(join(options.out, `${name}.json`), `${JSON.stringify(record, null, 1)}\n`);
        const seconds = Math.round((Date.now() - started) / 1000);
        console.log(`${name}: ${reading.lines.length} lines, ${reading.headings.length} headings, ${seconds}s`);
      } catch (error) {
        failed = true;
        console.error(`${name}: ${error?.stack ?? error}`);
        await windowsQuit(viewer.image).catch(() => {});
      }
    }
  } finally {
    await nvda.stop();
  }
  process.exitCode = failed ? 1 : 0;
}

await main();
