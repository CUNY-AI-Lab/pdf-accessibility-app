# Engineering assessment and improvement plan

[cail-integration-plan.md](cail-integration-plan.md) remains the plan of record
for the product. This document covers engineering quality: resilience,
security, testing and delivery. Decisions are recorded in
[DECISIONS.md](DECISIONS.md).

Assessment: 2026-11-18. Reconciled with `main` at 2159317 (2026-12-10), after
#96 (runner transfer and completion retries) and #103 (runner reliability,
health check and task release) landed overlapping work.

## Summary

The app is in good shape for its size. The CI source gate runs ruff, pyright,
pytest, eslint, vitest, oxlint and workerd tests. Actions are pinned by SHA and
lockfiles are frozen. Jobs, tasks, uploads and artifacts are explicit state
machines with idempotent completion and immutable revisions. Retention is
enforced twice (12 h in the Durable Object, a 2-day R2 rule checked before each
release). The runner token is compared in constant time and only lease hashes
are stored. The container runs as non-root under tini with veraPDF
GPG-verified. Worker releases refuse a stale `main` and roll back on failure.

The gaps were in four areas: failures nobody notices, isolation of the runner
host, tests across component boundaries, and the breadth of the gates.

## Delivery

The fixes ship as seven pull requests, each from `main`, each with its own
tests and end-to-end steps. The code PRs do not touch this file or
DECISIONS.md, so they merge in any order except where noted.

| PR | Branch | Items | Merge notes |
|---|---|---|---|
| #108 | `ci/P0-apt-mirror-fallback` | CI apt mirror fallback | Merge first: stabilizes CI for the rest |
| #109 | `docs/P2-engineering-plan` | This plan, DECISIONS.md, `.claude/CLAUDE.md`, diagram | Any time |
| #110 | `fix/P0-worker-queue-sweep` | 2 (last-attempt release), 4 | Worker only |
| #111 | `fix/P0-runner-lifecycle` | 1, 2 (drain), 3 | Release the Worker with #110 first or together |
| #112 | `fix/P0-bounded-work` | 5 | Stacked on #111 |
| #113 | `fix/P1-upload-preflight-limits` | 7 | Independent |
| #114 | `fix/P1-serving-relay-hardening` | 6, 8, token length | Independent |

## Workstreams

Status: **landed** (on `main`), **in PR** (open, ready to merge once reviewed
and CI is green), **open** (not started).

### P0: resilience

1. **A health check that tells the truth.**
   *Landed in #103:* the health file is touched only after a successful claim.
   *In #111:* `restart: unless-stopped` ignores "unhealthy", so a runner whose
   token is refused, or that can't reach the Worker, stays down without anyone
   noticing. The runner now exits non-zero after three refused claims in a row
   or 10 minutes without an answer, so Docker restarts it. CI checks that it
   exits against a dead Worker.
2. **Hand tasks back on shutdown.**
   *Landed in #103:* `POST /tasks/{id}/release` and release on shutdown.
   *In #110:* releasing a task on its last attempt hits the retry-limit guard
   and fails, so a restart during a second attempt still loses the job.
   *In #111:* running tasks get `RUNNER_DRAIN_SECONDS` to finish publishing
   before they are released; `stop_grace_period` is 60 s.
3. **Retry Worker calls.** *Landed in #96:* download, upload and completion.
   *In #111:* progress events and failure reports, which still give up on the
   first transient error.
4. **A sweep that one bad row can't stop, and a queue that can't fill with dead
   jobs.** *In #110:* each job's sweep work runs in a transaction and a row
   that throws is retired as inconsistent; the alarm re-arms in a `finally`;
   queued work fails when no runner has polled for 30 minutes.
5. **Work that can be stopped.** *In #112:* every synchronous child process
   runs through `run_bounded` (timeout, own process group, whole group
   killed); threads that outlive a task by `RUNNER_THREAD_JOIN_SECONDS`
   restart the runner.

### P0/P1: security

6. **Harden the runner container.** *Landed in #103:* `cap_drop: [ALL]` and
   `no-new-privileges`. *In #114:* `pids_limit`, log rotation, and a CI step
   that runs Ghostscript, qpdf, OCRmyPDF and veraPDF inside the hardened
   image. *Open:* read-only root and a bridge network (test on actual-dell
   first).
7. **Preflight limits.** *In #113:* non-image Flate streams refused past
   256 MB each or 2 GB together; more than 1,000,000 objects refused; soft
   masks and annotation-appearance images count toward image limits;
   `/UserUnit` scales page area. *Open:* inline images, bombs inside image or
   object streams, preflight in a memory-limited subprocess.
8. **Limit the relay and what the Worker serves.** *Landed in #103:*
   `nosniff` and a CSP on served files; relayed requests capped at 4 MB,
   limited to allowlisted models and to 4,096 calls per job.
   *In #114:* the route decides each runner file's content type, and the
   batch report gets `nosniff` and the CSP. *Open:* a per-person cap on
   uploads in flight; `max_tokens` limits on the relay.
   **Runner token length.** *In #114:* the Worker and runner log a token under
   32 characters by its length only. Enforcement follows once production
   confirms the token passes (see DECISIONS.md).

### P1: tests and gates (open)

9. A runner contract test: one JSON Schema both sides test against, and a
   runner version the Worker checks.
10. A hermetic end-to-end test in CI: workerd, the runner image, the Gateway
    double and a canned Docling, processing one PDF.
11. An `integration` pytest marker run inside the built image (#114 covers the
    tools' basic operation).
12. Broader gates by ratchet: more ruff families, `ruff format --check`,
    measured coverage, fixes for time-dependent tests.
13. The app's own accessibility: jsx-a11y lint, axe checks, page tests.
14. An evaluation regression gate on a fixed corpus subset.

### P1: delivery (open)

15. Container publishing: SBOM, provenance, image scan, base image by digest.
16. Dependabot (seven-day delay) and CodeQL.
17. Worker release: protected environment and a smoke test after promotion.
18. Runner deploy: scripted, with a health wait and rollback.

### P2: operations and code health (open)

19. Alerting on queue depth, time since the last claim and failure rate.
20. actual-dell is a single point of failure; runners pull work and hold no
    state, so a second one is cheap.
21. Split `pipeline/orchestrator.py` and `pipeline/fidelity.py`; move
    benchmark-only modules out of `app`; direct tests for `tagger_*` modules.

## Appendix: the AWS fork (`CUNY-AI-Lab/pdf-accessibility`)

Reviewed 2026-11-18 for reference; nothing is planned there. It is a mirror of
ASUCICREPO/PDF_Accessibility (Adobe Auto-Tag, Step Functions, ECS, Bedrock).
If it is ever deployed, these must be fixed first:

- `deploy.sh` builds upstream's `main` (`ASUCICREPO/PDF_Accessibility`), not
  the fork or a pinned commit, and its CodeBuild role can escalate to admin.
- No Step Functions state has a retry or catch; one throttled call fails the
  document. Several components (Java merger, title, checker Lambdas, splitter)
  report failures as success, so errors surface late or not at all.
- The autotag container can silently drop all alt text for a chunk.
- Images use `:latest`; the deployed merger is a committed jar never rebuilt
  from source; dependencies are unpinned; Node 18 is end-of-life.
- Document text is logged; the versioned bucket has no lifecycle rule on
  intermediate files.
- There are no tests and no CI.
