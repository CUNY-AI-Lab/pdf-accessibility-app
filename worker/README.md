# PDF Accessibility Worker

`cail-pdf-accessibility`: version 2 of PDF Accessibility behind CAIL Doorway.
It serves the React app (`../frontend`) at `/pdf-accessibility`, answers the
app's API for the signed-in person, keeps jobs in the `JobBoard` Durable
Object and files in R2, gives work to the runner, and relays the runner's
model calls to the Gateway with the person's credential. The design is in
[../docs/architecture.md](../docs/architecture.md#version-2).

## Commands

Bun installs and runs scripts; tests and `wrangler dev` run under Node 24.7
or later, the first Node with ML-DSA in WebCrypto.

```bash
bun install
bun run check        # lint, types, build (frontend at /pdf-accessibility/), tests
bun run test         # the Worker in workerd, with a Gateway double
```

`dev/e2e.mjs` runs this Worker (`wrangler dev`) and the real runner on one
PDF. Identity legs are signed by a throwaway local key, and the
dev-only `dev/gateway.ts` sends model calls to the real Gateway with your
own key:

```bash
DEV_GATEWAY_KEY="$(security find-generic-password -s cail-gateway -w)" \
DOCLING_SERVE_URL=https://actual-dell-1.taila37893.ts.net:8444 \
node dev/e2e.mjs path/to/file.pdf
```

With `E2E_BROWSER=1` it uploads through the app in Chromium
(`dev/ui_check.py`, via the backend's Playwright) and follows the job page to
its download link.

## Outcomes

When a process or review task ends, the JobBoard logs one `job_finished`
event to Workers Observability (`src/outcome.ts`): the final status
(`complete`, `manual_remediation`, `failed`), the
classification and pages, each step's seconds, the review tasks by type and
how many block, blocking tasks the review screen does not show, the release
gate checks that failed or could not run, and the model use the steps
report. It takes these from the runner's job view and the review tasks and
report it uploads, and holds no file name, person, error message, or text
from the document.

For a failure the event also has:

- `failure`: who ended the job (the pipeline, the runner, or the Worker for a
  deadline, a lost runner or an ending sign-in)
- `failed_step`: the step it was in
- `reason`: the kind of error and what caused it, such as
  `ModelAccessRefused:quota_exceeded` or `RuntimeError<HTTPStatusError:503`
- `where`: the calls in the runner that led to it; the runner's own log has
  the traceback under the same job ID
- `found`: how far the step had come, in counts

Its model use is what had been used by then. A change to a finished PDF
that could not be applied is logged as failed, though the person keeps the
result they had.

`dev/outcomes.ts` reads the events for a window (up to the seven days Workers
Logs keep) and prints the totals:

```bash
bun dev/outcomes.ts --days 7 --price-in 0.30 --price-out 1.00
```

It needs `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`. The Gateway
reports no cost per call. The runner works one out for each document from its
tokens, cached ones at their own price (`LLM_PRICES`), and the script prints
the sum. The prices given (the model's catalog price per million tokens) add
an estimate for all the tokens, as if none were cached.

Workers Logs stores each event without its null fields and empty arrays and
objects, and Cloudflare samples the events of a long query window. The script
restores the missing fields (`storedJobFinishedSchema`) and splits a sampled
window until each part comes back whole. If an event still cannot be read, or
a window stays sampled, it says so and exits with status 1.

## Configuration

- Bindings: `GATEWAY` (service `cail-model-api`, entrypoint
  `GatewayInternal`), `PDF_NOTICES` (service `cail-tools-admission`,
  entrypoint `AdmissionPdfNotices`), `FILES` (R2
  `cail-pdf-accessibility-files`), `JOB_BOARD` (Durable Object), `ASSETS`.
- Secrets: `CAIL_IDENTITY_JWKS` (Doorway's public JWKS, from
  `https://tools.ailab.gc.cuny.edu/cail-sso/.well-known/jwks.json`) and
  `RUNNER_TOKEN` (shared with the runner). `CAIL_IDENTITY_JWKS_NEXT`, a
  second key set, is set only during a key rotation; leave it unset
  otherwise.
- The R2 bucket needs a lifecycle rule expiring objects after four days; the
  release refuses to ship without it.

## Release

`.github/workflows/worker-release.yml`, run by hand on `main` with
`deploy: true`. It checks the Worker, reads back the bucket rule, uploads the
exact commit, reads back its bindings, promotes it to 100 percent, confirms,
and rolls back on failure. The first release uses `wrangler deploy`, which
creates the Worker and its Durable Object; set the two secrets after it
(`wrangler secret put`) and release again, which reads them back. Deploy
this Worker before the Doorway release that binds it.
