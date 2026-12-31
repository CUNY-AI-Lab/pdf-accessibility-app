# Frontend

The frontend is a React + TypeScript application that exposes:

- upload and job tracking
- outcome and validation reporting
- optional advanced review for visible changes and checks
- manual remediation reporting when a run stops short of a trustworthy output

## Main pages

- [src/pages/DashboardPage.tsx](src/pages/DashboardPage.tsx)
- [src/pages/UploadPage.tsx](src/pages/UploadPage.tsx)
- [src/pages/JobDetailPage.tsx](src/pages/JobDetailPage.tsx)
- [src/pages/ReviewPage.tsx](src/pages/ReviewPage.tsx)

## Important components

- [src/components/OutcomeHero.tsx](src/components/OutcomeHero.tsx)
- [src/components/RemediationSummary.tsx](src/components/RemediationSummary.tsx)
- [src/components/ValidationReport.tsx](src/components/ValidationReport.tsx)
- [src/components/AppliedChangeCard.tsx](src/components/AppliedChangeCard.tsx)
- [src/components/ReviewTaskCard.tsx](src/components/ReviewTaskCard.tsx)
- [src/components/PipelineProgress.tsx](src/components/PipelineProgress.tsx)

## UI model

The UI is organized around three questions:

1. did the run finish `complete`, `manual_remediation`, or `failed`?
2. what did the app change automatically?
3. do I want to spot-check any visible items?

A finished page opens on the result and its downloads. Progress shows only while
a PDF waits or runs. "Technical details" is folded away and holds the validator's
findings and the comparison with the original. The reading order, table, form and
font checks are shown on the review page when they found something to look at.

The pages say "PDF" for what a person uploads, "image" for a figure, and "Needs
fixes" for `manual_remediation`.

## Session Behavior

The frontend does not implement login, account management, or browser-side PDF persistence.

In v2, Doorway signs the person in before the app loads, and the Worker's API
returns only the signed-in person's jobs. Jobs and files are deleted 48 hours after
their last change.

## Development

The full local setup is the Worker/runner harness in
[../worker/README.md](../worker/README.md), `worker/dev/e2e.mjs`. It starts
the dev Worker on port 8791 and signs temporary identities for the test.
For UI iteration against that Worker, run the Vite server:

```bash
cd frontend
bun dev
```

Build production assets:

```bash
cd frontend
bun run build
```

Run lint, state tests, the production build and the accessibility tests with
`bun run check`. Tests use
[Vitest](https://vitest.dev/guide/environment) with pure transition tests and
jsdom for DOM interactions. `bun run test:mutations` temporarily breaks each main
guard, requires its named test to fail, and restores the source in cleanup. Run
mutation checks separately from other checks to avoid testing modified files.

`bun run test:a11y` opens the built app in Chromium against the made-up API in
`e2e/app.ts`. It runs [axe](https://github.com/dequelabs/axe-core) on every page,
checks that each page fits a 320-pixel window, and tests focus and screen reader
announcements. Build first. If Chromium is missing, run
`bunx playwright install chromium`. CI's container already has it, so the
`@playwright/test` version must match the container's tag in `ci.yml`.

Use `announce()` from `src/state/announcer.ts` for a change that people would
otherwise only see. When an action removes or disables the focused control, move
focus to the next useful one.

Call `useUnsavedWork(true)` while a page holds something a person would lose. It
covers a closed tab, a sign-in that ends, and links and Back inside the app;
`LeaveGuard` asks. Use `DownloadLink` for every download. It asks the API whether
the file is there before the browser starts, because a browser saves an error
under the PDF's name.

Vite proxies API requests to the dev Worker at
`http://127.0.0.1:8791/pdf-accessibility`. `VITE_DEV_PROXY_TARGET` overrides
the Worker origin. Requests with `VITE_APP_BASE_PATH=/pdf-accessibility/`
preserve that prefix; root-path development adds the Worker prefix. The
Worker still requires signed development identities for API access. For Vite
write requests, set the dev Worker's `CAIL_CANONICAL_ORIGIN` to the Vite origin.

## Current review surface

The UI supports:
- keeping, undoing, editing or asking again for an image's description, or marking the image as decorative
- editing several descriptions and applying them together
- marking issues as resolved, and reopening them
- optional checks for annotation and link descriptions, reading order, tables, forms and fonts
- downloads of the current PDF and report while a PDF needs fixes
- checking a copy that a person repaired in another tool

The frontend is intentionally not the source of truth for remediation logic. It renders output state and optional review context while the backend owns remediation, trust gating, and persistence.
