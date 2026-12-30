import { readFileSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const mutations = [
  ["upload retry selection", "src/state/upload.ts", 'outcome.status === "selected" || outcome.status === "failed"', 'outcome.status === "selected"', "retries a partial batch"],
  ["upload pending guard", "src/state/upload.ts", 'if (state.batch !== null || unsent.length === 0) throw illegal();', 'if (unsent.length === 0) throw illegal();', "rejects double submit"],
  ["upload result guard", "src/state/upload.ts", 'if (item?.outcome.status !== (event.type === "begin" ? "selected" : "uploading")) throw illegal();', '', "guards each per-file write"],
  ["review serialization", "src/state/reviewAction.ts", 'state.status === "pending" || !event.permitted', '!event.permitted', "rejects overlapping"],
  ["review permission", "src/state/reviewAction.ts", 'state.status === "pending" || !event.permitted', 'state.status === "pending"', "refuses non-reviewable"],
  ["review request identity", "src/state/reviewAction.ts", 'state.status === "idle" || event.requestId !== state.requestId', 'state.status === "idle"', "ignores stale successes"],
  ["editor freeze", "src/state/editor.ts", 'case "type":\n      if (state.status !== "drafting" && state.status !== "failed") throw illegal();', 'case "type":\n      if (false) throw illegal();', "freezes typing"],
  ["editor revision", "src/state/editor.ts", ' || state.revision !== event.revision', '', "refuses stale revision"],
  ["delete pending cancel", "src/state/deleteConfirmation.ts", 'deleting: ["deleted", "failed"]', 'deleting: ["deleted", "failed", "cancel"]', "deleting -> cancel is guarded"],
  ["native dialog cancel", "src/components/ConfirmDialog.tsx", '        event.preventDefault();', '        // mutant: allow native dismissal', "keeps .* dialog visible"],
  ["image identity", "src/state/image.ts", 'if (event.source !== state.source || event.attempt !== state.attempt) return state;', 'if (false) return state;', "retries failed source"],
  ["context identity", "src/state/jobView.ts", '!query.data || query.data.revision !== revision', '!query.data', "never treats absent validation"],
  ["compliance evidence", "src/state/jobView.ts", 'status === "complete" && validated && context === "ready"', 'status === "complete" && context === "ready"', "does not equate a complete job"],
  ["Doorway redirect boundary", "src/state/request.ts", ' && launch.startsWith("/launch/")', '', "only accepts a Doorway launch redirect"],
  ["unsaved work stays", "src/state/signIn.ts", 'if (held === 0) leave(launch);', 'if (true) leave(launch);', "stays on a page with unsaved work"],
  ["sign-in near its end", "src/state/signIn.ts", 'if (problem?.kind === "ended") set(null);', 'set(null);', "keeps saying a sign-in is too near its end"],
  ["batch stops at a sign-in", "src/state/upload.ts", 'if (!signedOut && !isPassing(error))', 'if (!isPassing(error))', "stops at a sign-in that has ended"],
  ["batch stops when the rest would fail", "src/state/upload.ts", 'if (!signedOut && !isPassing(error))', 'if (!signedOut)', "stops at a lost connection"],
  ["batch stops when left", "src/state/upload.ts", 'if (left()) break;', '', "sends nothing more once the person has left"],
  ["changed file replaced", "src/state/upload.ts", 'if (failed === -1) items.push(item);', 'if (true) items.push(item);', "in place of the one that failed"],
  ["loaded job kept", "src/state/jobView.ts", 'if (error && (missing || !job))', 'if (error)', "polls active and unknown states"],
  ["resolved is not a pass", "src/state/jobView.ts", 'issuesResolved ? "resolved" : "needs_fixes"', 'issuesResolved ? "passed" : "needs_fixes"', "does not equate a complete job"],
  ["typed text is asked about", "src/pages/ReviewPage.tsx", 'if (wouldLose && !await ask({', 'if (false && !await ask({', "asks before an action"],
  ["filter write guard", "src/state/modes.ts", 'if (next !== undefined && !JOB_STATUSES.includes(next))', 'if (false)', "permits all known filters"],
  ["late picker guard", "src/components/FileDropzone.tsx", 'if (!disabled && files', 'if (files', "rechecks disabled state"],
  ["upload size refusal", "src/state/upload.ts", 'file.size > MAX_UPLOAD_BYTES', 'false', "refuses a file over the Worker limit"],
  ["upload size boundary", "src/state/upload.ts", 'file.size > MAX_UPLOAD_BYTES', 'file.size >= MAX_UPLOAD_BYTES', "refuses a file over the Worker limit"],
  ["refused not retried", "src/state/upload.ts", 'outcome.status === "selected" || outcome.status === "failed"', 'outcome.status !== "uploading"', "refuses a file over the Worker limit"],
  ["not a PDF", "src/state/upload.ts", 'if (file.type !== "application/pdf" && !file.name.toLowerCase().endsWith(".pdf"))', 'if (false)', "one that is not a PDF"],
  ["Worker upload limit", "../worker/src/user-api.ts", 'MAX_UPLOAD_BYTES = 100 * 1024 * 1024', 'MAX_UPLOAD_BYTES = 200 * 1024 * 1024', "states the limits"],
  ["changed file noticed", "src/api/jobs.ts", 'await file.slice(0, 1).arrayBuffer()', 'await Promise.resolve()', "asks for a file again"],
  ["refusal message", "src/pages/UploadPage.tsx", 'outcome.status === "failed" || outcome.status === "refused" ?', 'outcome.status === "failed" ?', "refuses an oversized or Word file"],
  ["nothing to send", "src/pages/UploadPage.tsx", 'disabled={!busy && unsent.length === 0}', 'disabled={false}', "refuses an oversized or Word file"],
  ["removal focus", "src/pages/UploadPage.tsx", '(neighbor ? removeButtons.current.get(neighbor.id) : dropzone.current)?.focus();', '', "moves focus to the next control"],
  ["removal focus fallback", "src/pages/UploadPage.tsx", 'items[index + 1] ?? items[index - 1]', 'items[index + 1]', "moves focus to the next control"],
];
let failures = 0;
let restore = null;
const cleanup = () => { if (restore) { writeFileSync(restore.path, restore.source); restore = null; } };
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => { cleanup(); process.exit(1); });
try {
  for (const [name, relative, before, after, test] of mutations) {
    const path = root + relative;
    const source = readFileSync(path, "utf8");
    if (source.split(before).length !== 2 || before === after) {
      console.error(`PATTERN_FAILED ${name}`); failures++; continue;
    }
    const baseline = spawnSync("node", ["node_modules/vitest/vitest.mjs", "run", "-t", test], { cwd: root, encoding: "utf8" });
    if (baseline.status !== 0 || !/Tests\s+\d+ passed/.test(baseline.stdout)) {
      console.error(`BASELINE_FAILED ${name}\n${baseline.stdout}\n${baseline.stderr}`); failures++; continue;
    }
    restore = { path, source };
    writeFileSync(path, source.replace(before, after));
    const result = spawnSync("node", ["node_modules/vitest/vitest.mjs", "run", "-t", test], { cwd: root, encoding: "utf8" });
    cleanup();
    if (result.status !== 0 && /Tests\s+\d+ failed/.test(result.stdout)) console.log(`KILLED ${name}`);
    else { console.error(`SURVIVED_OR_INVALID ${name}\n${result.stdout}\n${result.stderr}`); failures++; }
  }
} finally { cleanup(); }
process.exitCode = failures ? 1 : 0;
