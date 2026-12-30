# PDF Accessibility v2 on actual-dell

actual-dell (native Ubuntu 24.04 since 2026-12-04, RTX 5000 Ada, NVIDIA
driver 620 with CUDA 13.5, Docker with the NVIDIA container toolkit) runs the
v2 pipeline:
the runner in `compose.yml` here and docling-serve in `docling.compose.yml`.
The runner makes only outbound calls. It claims work from the Worker at
`https://tools.ailab.gc.cuny.edu/pdf-accessibility/runner` (Doorway's public
route) with its own token, and sends every model call back through the
Worker, which adds the person's Gateway credential. No Gateway key is on
this machine.

Reach the host with `ssh nml@actual-dell-1.taila37893.ts.net` (Tailscale name
`actual-dell-1`; the Windows node `actual-dell` was retired when the disk was
reinstalled on 2026-12-04). There is no WSL step any more: run `docker`
directly. The services live under `/home/nml/services/`. Docker starts at
boot and both containers use `restart: unless-stopped`, so they come back
after a reboot without the old `CAIL WSL Startup` task.

## docling-serve

`~/services/docling/compose.yml` is `docling.compose.yml` from this
directory. Set the same secret `DOCLING_SERVE_TOKEN` in the Docling Compose environment, the runner’s `runner.env`, and authenticated development clients. Start Docling first so Compose creates the shared `pdf-docling` network. Docling accepts its key in `X-Api-Key`. To change the version, edit both, then on the host:

```bash
cd ~/services/docling
docker compose pull && docker compose up -d
curl -fsS http://127.0.0.1:5001/version
```

We compared 1.43.0 with 1.35.0 on 1,732 test files on 2026-12-28 and stayed on
1.35.0. The scores for reading order and tables were level or slightly better,
but 1.43.0 has two faults to recheck before any update:

- When a table is too long for the table model to finish, 1.43.0 discards the
  rows it did read and returns one empty cell, with the text in a child of the
  table that the app does not read. This happened in 8 files. 1.35.0 returns
  the rows it read.
- In scans whose text layer stretches words to fit the picture, 1.43.0 splits
  words ("t o"). The finished files read correctly, because the app takes the
  words it speaks from the PDF.

1.35.0 has Pillow 12.3.0, which has known holes in reading JPEG and JPEG 2000
pictures. PDFium draws the pages, and Pillow opened no picture while the service
converted 11 PDFs with JPEG, JPEG 2000, fax and JBIG2 pictures. An image file
sent straight to the service would reach Pillow. The app sends only PDFs.

Tailscale Serve also publishes it to the tailnet as
`https://actual-dell-1.taila37893.ts.net:8444`, which `worker/dev/e2e.mjs`
uses.

Memory: on 2026-10-27, after six days up and about 40 conversions in the
last three, docling-serve 1.12.0 held 44 GB in its server process and 10 GB
in 25 idle torch compile workers, of the host's 62 GB. The compose file
limits the compile pool to one thread, shares the models between the two
worker threads, caps the container at 24 GB, and disables the management HTTP endpoints.
Check growth with `docker stats --no-stream docling-serve` a day after a
restart and again after a week. Right after the 1.35.0 restart on 2026-10-28
it held 2.4 GB with no compile workers, and the host had 49 GB available.

The container mounts no cache volume: the image carries the models its own
version expects. On 2026-10-28 the old `docling-cache` volume, mounted over
the model directory, hid 1.35.0's models behind 1.12's, and the server
crash-looped for about nine minutes until it was rolled back. The rollback
volume and `compose.yml.bak-20261028` (1.12.0) were lost in the 2026-12-04
reinstall.

## The runner

First install:

```bash
mkdir -p ~/services/pdf-accessibility && cd ~/services/pdf-accessibility
# copy compose.yml and runner.env.example from this directory
cp runner.env.example runner.env   # set RUNNER_TOKEN and DOCLING_SERVE_TOKEN
chmod 600 runner.env
RUNNER_IMAGE_TAG=<published commit SHA> docker compose up -d
docker compose logs -f runner      # "Runner actual-dell taking work from ..."
```

Compose starts three copies of the runner, each working on two files. They
share the data volume; every attempt has its own locked folder in it. To work
on more or fewer files at once, change `replicas` in `compose.yml`. The host
has 24 processors and 125 GB of memory, and each copy may use 8 GB. The
Worker lets five model-led files run at once, three of them for one person
(`modelLedAtOnce` and `modelLedPerPerson` in `worker/src/board.ts`); keep
`replicas` × 2 above the first so quick uploads and review changes always
have room.

The image is the app's GHCR image (`Publish container` workflow), published
for a commit on main. To update, run the same `up -d` with the new tag; a
runner shutting down gives running tasks 40 seconds (`RUNNER_DRAIN_SECONDS`)
to finish, then releases the rest for immediate retry without using one of
their attempts. If it cannot reach the Worker, the lease expires after three
minutes.

The runner removes each job's working files after its task. A shared cache
keeps generated figure descriptions keyed by hashes of the image and exact
model request, model ID, and prompt version. It stores no source document
text, captions, images, or job identifiers. The file is
`/app/data/alt_text_cache.sqlite3` in the `runner_data` volume, outside job
archives. Its path follows `PROCESSING_DIR`: it lives in that directory's
parent.

Entries expire 48 hours after storage. Reads do not extend that lifetime.
Expired rows are deleted on cache open, get, and put. The cache holds at most
2,000 descriptions of at most 4,096 UTF-8 bytes each. LRU eviction removes the
least recently used entries when the count exceeds that bound. The SQLite
file is capped at 16 MiB and uses full auto-vacuum.

`ALT_TEXT_CACHE_ENABLED` defaults to `true`. Set
`ALT_TEXT_CACHE_ENABLED=false` in `runner.env` and recreate the runner to
turn it off. With it off, the runner creates no cache file and performs no
cache reads or writes. Any existing cache file is left untouched.

`RUNNER_TOKEN` must equal the Worker's `RUNNER_TOKEN` secret. To rotate it,
set the new value on the Worker, then in `runner.env`, then restart the
runner; tasks claimed under the old token fail their next call and retry.

## Checks

- `docker compose ps` shows the runner healthy after the runner has successfully contacted the Worker within the last three minutes. A runner that keeps restarting says why in its log: a refused `RUNNER_TOKEN`, no answer from the Worker, or `Timeout` and where each thread was, when one call froze the whole process for ten minutes. A file that does this twice is stopped, and the person is told to upload it again.
- A job uploaded at `/pdf-accessibility/` moves from queued to processing
  within a few seconds while the runner is up.
- The runner's log names each task it takes; model calls appear as
  `POST .../runner/tasks/<job>/v1/chat/completions`.
