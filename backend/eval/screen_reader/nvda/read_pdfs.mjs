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

const { nvda, windowsQuit } = guidepup;

const MAX_LINES = 600;
const MAX_HEADINGS = 200;
// The end of the document: the same speech (or none) for this many presses in a row.
const SAME_AT_END = 3;
// How long a viewer may take to show a document.
const LOAD_TIMEOUT = 90000;

// A viewer: where it may be installed, its processes, the title its window
// has once a document has loaded, and how to open a PDF.
const VIEWERS = {
  // Chrome's PDF viewer follows the tags only with this experimental feature.
  chrome: {
    exes: ["C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"],
    processes: ["chrome"],
    loaded: /. - Google Chrome$/,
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
    processes: ["firefox"],
    loaded: /. [—-] Mozilla Firefox$/,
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
  // Adobe Acrobat Reader, the 64-bit unified app or the 32-bit Reader. The
  // workflow turns off Protected Mode and first-run screens before this runs
  // (acrobat_setup.ps1); a dialog left in front is closed (see openDocument).
  acrobat: {
    exes: [
      "C:\\Program Files\\Adobe\\Acrobat DC\\Acrobat\\Acrobat.exe",
      "C:\\Program Files (x86)\\Adobe\\Acrobat Reader DC\\Reader\\AcroRd32.exe",
    ],
    processes: ["Acrobat", "AcroRd32"],
    loaded: /. - Adobe Acrobat/,
    args: ({ path }) => [path],
  },
};

// Chrome as people have it, without the experimental feature.
VIEWERS["chrome-default"] = {
  ...VIEWERS.chrome,
  args: (opened) => VIEWERS.chrome.args(opened).filter((arg) => arg !== "--enable-features=PdfTags"),
};
VIEWERS["firefox-nightly"] = {
  ...VIEWERS.firefox,
  exes: ["C:\\Program Files\\Firefox Nightly\\firefox.exe"],
  loaded: /. [—-] .*Nightly$/,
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

// The viewer's main window: its process ID, handle and title, or null.
function mainWindow(viewer) {
  const out = powershell(
    `Get-Process -Name ${viewer.processes.join(",")} -ErrorAction SilentlyContinue | ` +
      "Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1 | " +
      "ForEach-Object { [string]$_.Id + [char]9 + [string]$_.MainWindowHandle + [char]9 + $_.MainWindowTitle }",
  );
  const match = /^(\d+)\t(\d+)\t(.*)$/.exec(out);
  return match ? { id: Number(match[1]), hwnd: match[2], title: match[3] } : null;
}

// The window in front, whatever process it belongs to: its process name and
// title.
function foreground() {
  const out = powershell(
    "Add-Type -Namespace W -Name U -MemberDefinition '" +
      "[DllImport(\"user32.dll\")] public static extern System.IntPtr GetForegroundWindow();" +
      "[DllImport(\"user32.dll\")] public static extern uint GetWindowThreadProcessId(System.IntPtr h, out uint p);" +
      "[DllImport(\"user32.dll\", CharSet = CharSet.Unicode)] public static extern int GetWindowText(System.IntPtr h, System.Text.StringBuilder s, int n);'; " +
      "$h = [W.U]::GetForegroundWindow(); $p = [uint32]0; [void][W.U]::GetWindowThreadProcessId($h, [ref]$p); " +
      "$s = New-Object System.Text.StringBuilder 512; [void][W.U]::GetWindowText($h, $s, 512); " +
      "(Get-Process -Id $p).ProcessName + [char]9 + $s.ToString()",
  );
  const [process = "", title = ""] = out.split("\t");
  return { process, title };
}

async function waitFor(what, check, timeout) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const value = check();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await delay(1000);
  }
}

// Bring the viewer's main window to the front and maximize it. Using
// SetForegroundWindow on MainWindowHandle avoids focusing Reader's untitled
// floating Quick Tools bar instead of the document window.
async function activate(viewer) {
  const window = mainWindow(viewer);
  if (!window) throw new Error(`no window of ${viewer.processes.join(" or ")}`);
  powershell(
    "Add-Type -Namespace W -Name A -MemberDefinition '" +
      "[DllImport(\"user32.dll\")] public static extern bool SetForegroundWindow(System.IntPtr h);" +
      "[DllImport(\"user32.dll\")] public static extern bool ShowWindow(System.IntPtr h, int n);'; " +
      `[void](New-Object -ComObject WScript.Shell).AppActivate(${window.id}); ` +
      `[void][W.A]::ShowWindow([System.IntPtr]${window.hwnd}, 3); ` +
      `[void][W.A]::SetForegroundWindow([System.IntPtr]${window.hwnd})`,
  );
  await delay(1000);
  return window;
}

// Keys that close a viewer's dialog, tried in turn: Escape, then Alt+F4 for a
// dialog that ignores Escape (Reader's web-based prompts).
const CLOSE_DIALOG = ["Escape", "Alt+F4", "Alt+F4"];

// Launch the viewer on the PDF, wait until its window shows the document's
// title, and bring it to the front. While another window of the viewer (a
// first-run screen, a prompt) is in front instead, close it and look again.
// Keys go only to the viewer's own windows. Returns what NVDA said while
// opening and the windows found in front.
async function openDocument(viewer, pdf) {
  await nvda.clearSpokenPhraseLog();
  const profile = mkdtempSync(join(tmpdir(), `${basename(viewer.exe)}-`));
  if (viewer.prefs) {
    const lines = viewer.prefs.map(([key, value]) => `user_pref("${key}", ${JSON.stringify(value)});`);
    writeFileSync(join(profile, "user.js"), `${lines.join("\n")}\n`);
  }
  const path = resolve(pdf);
  const url = pathToFileURL(path).href;
  const child = spawn(viewer.exe, viewer.args({ profile, url, path }), { detached: true, stdio: "ignore" });
  child.unref();
  // Loaded: the window's title shows the document's own title, not the
  // file name or the bare application name.
  const window = await waitFor(
    "the document window",
    () => {
      const found = mainWindow(viewer);
      return found && viewer.loaded.test(found.title) && !found.title.startsWith(basename(pdf))
        ? found
        : null;
    },
    LOAD_TIMEOUT,
  );
  await activate(viewer);
  const inFront = [foreground()];
  const isViewerProcess = (front) =>
    viewer.processes.some((name) => name.toLowerCase() === front.process.toLowerCase());
  const isDocument = (front) =>
    isViewerProcess(front) && (front.title === window.title || viewer.loaded.test(front.title));
  for (const key of CLOSE_DIALOG) {
    const front = inFront.at(-1);
    if (isDocument(front)) break;
    if (isViewerProcess(front)) {
      await nvda.press(key);
      await delay(2000);
    }
    await activate(viewer);
    inFront.push(foreground());
  }
  const front = inFront.at(-1);
  if (!isDocument(front)) throw new Error(`${front.process} "${front.title}" stays in front`);
  // Time for NVDA to build its browse-mode view of the document.
  await delay(4000);
  return { opening: [...(await nvda.spokenPhraseLog())], inFront };
}

// Close the viewer, and kill it if it is still running after 15 seconds.
async function quit(viewer) {
  const image = basename(viewer.exe);
  await windowsQuit(image).catch(() => {});
  const gone = () => !powershell(`Get-Process -Name ${viewer.processes.join(",")} -ErrorAction SilentlyContinue`);
  try {
    await waitFor(`${image} to close`, gone, 15000);
  } catch {
    spawnSync("taskkill", ["/f", "/t", "/im", image]);
    await waitFor(`${image} to be killed`, gone, 15000);
  }
}

async function readPdf(viewer, pdf, shot) {
  const { opening, inFront } = await openDocument(viewer, pdf);
  const windows = windowTitles();
  screenshot(shot);

  let home = await spoken(() => nvda.press("Control+Home"));
  if (viewer === VIEWERS.acrobat) {
    // In Acrobat Reader, focus can land on a toolbar or side pane; F6 cycles
    // panes until focus enters the document and Control+Home speaks a line.
    for (let attempt = 0; attempt < 5 && !home.some((phrase) => phrase.trim()); attempt++) {
      await nvda.press("F6");
      await delay(1000);
      home = await spoken(() => nvda.press("Control+Home"));
    }
  }
  // In Acrobat Reader, Control+Home lands on the first line of the document
  // itself (unlike Chrome/Firefox, where it lands on the viewer toolbar).
  const lines = [
    ...(home.some((phrase) => phrase.trim()) ? [home] : []),
    ...(await readUntilEnd(() => nvda.next(), MAX_LINES, () => false)),
  ];

  const headingHome = await spoken(() => nvda.press("Control+Home"));
  const headings = [
    ...(headingHome.some((phrase) => /\bheading\b/i.test(phrase)) ? [headingHome] : []),
    ...(await readUntilEnd(
      () => nvda.nextHeading(),
      MAX_HEADINGS,
      (phrases) => phrases.some((phrase) => /no next heading/i.test(phrase)),
    )),
  ];

  await quit(viewer);
  return { opening, inFront, windows, home, lines, headings };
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
        screenshot(resolve(join(options.out, `${name}-failed.png`)));
        await quit(viewer).catch(() => {});
      }
    }
  } finally {
    await nvda.stop();
  }
  process.exitCode = failed ? 1 : 0;
}

await main();
