#!/usr/bin/env bash
# Run pipeline_bench.py over one benchmark subset in parallel containers, with
# structure from a docling-serve on the host (DOCLING_SERVE_URL, as in
# production).
#   run_pipeline_bench.sh <candidate> <subset> --llm <model> [--image <name>]
#     [--worktree] [--gateway-ocr] [--cassette-mode <mode>] [--shards N]
#     [--docling-device <device>] [--no-docling-cache]
# The pipeline runs in pdf-a11y-eval:branch, the production image's recipe
# built from this checkout:
#   docker build --label org.opencontainers.image.revision=$(git rev-parse HEAD) \
#     -t pdf-a11y-eval:branch .
# --image        runs another image instead, such as a published runner image
#                (ghcr.io/cuny-ai-lab/pdf-accessibility-app:<commit>).
# --worktree     runs this worktree's app/ (a snapshot, so later edits do not
#                leak into a running bench) in that image.
# --gateway-ocr  recognizes text through the CAIL Gateway (OCR_ENGINE=gateway),
#                with the key from the Keychain item "cail-gateway".
# --llm          the Gateway model that fixes and checks the pages; its calls
#                go through a cassette in data/eval/cache/llm-cassette,
#                replayed where it has them (--cassette-mode record|replay|strict).
# --docling-device  the device docling-serve runs on, for capture.json.
# Conversions are cached by PDF bytes, request options and Docling version in
# data/eval/cache/docling-serve.
set -euo pipefail
candidate=$1 subset=$2
shift 2
backend=$(cd "$(dirname "$0")/.." && pwd)
bench=$backend/data/eval/olmocr-bench/bench_data
cache=$backend/data/eval/cache
shards=4
image=pdf-a11y-eval:branch
app_source=image
snapshot=
gateway=https://tools.ailab.gc.cuny.edu/v1
llm=
gateway_ocr=
cassette_mode=replay
docling_device=unknown
docling_cache=1
# A long document takes docling-serve on a Mac GPU longer than production's
# five minutes.
env=(-e DOCLING_SERVE_URL=http://host.docker.internal:5001 -e DOCLING_SERVE_TIMEOUT=1800)
mounts=(-v "$bench:/bench" -v "$cache:/cache" -v "$backend/scripts:/app/backend/scripts:ro")
while [ $# -gt 0 ]; do
  case $1 in
    --image) image=$2; shift ;;
    --worktree)
      app_source=worktree
      snapshot=$(mktemp -d "$bench/.app-snapshot-XXXXXX")
      cp -R "$backend/app/." "$snapshot"
      mounts+=(-v "$snapshot:/app/backend/app:ro") ;;
    --gateway-ocr) gateway_ocr=1 ;;
    --llm) llm=$2; shift ;;
    --cassette-mode) cassette_mode=$2; shift ;;
    --shards) shards=$2; shift ;;
    --docling-device) docling_device=$2; shift ;;
    --no-docling-cache) docling_cache= ;;
    *) echo "unknown flag $1" >&2; exit 2 ;;
  esac
  shift
done
[ -n "$llm" ] || { echo "name the model that fixes the pages: --llm <model>" >&2; exit 2; }
LLM_API_KEY=$(security find-generic-password -s cail-gateway -w)
export LLM_API_KEY
env+=(-e LLM_API_KEY -e "LLM_BASE_URL=$gateway" -e "LLM_MODEL=$llm")
[ -n "$gateway_ocr" ] && env+=(-e OCR_ENGINE=gateway)
bench_args=(--bench-dir /bench --candidate "$candidate" --subsets "$subset")
[ -n "$docling_cache" ] && bench_args+=(--docling-cache /cache/docling-serve)
bench_args+=(--cassette /cache/llm-cassette --cassette-mode "$cassette_mode")
# The commit of the app code that runs: the image's, or this checkout's.
revision='{{index .Config.Labels "org.opencontainers.image.revision"}}'
commit=$(docker image inspect -f "$revision" "$image")
if [ "$app_source" = worktree ]; then
  commit=$(git -C "$backend" rev-parse HEAD)
  if [ -n "$(git -C "$backend" status --porcelain -- app)" ]; then commit=$commit-dirty; fi
fi
env+=(-e "BENCH_GIT_COMMIT=${commit:-unknown}" -e "BENCH_APP_SOURCE=$app_source"
  -e "BENCH_IMAGE=$image" -e "BENCH_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$image")"
  -e "BENCH_DOCLING_DEVICE=$docling_device")
mkdir -p "$bench/logs" "$cache"
[ -n "$snapshot" ] && trap 'rm -rf "$snapshot"' EXIT

for i in $(seq 0 $((shards - 1))); do
  docker run --rm --no-healthcheck --name "pipe-$candidate-$subset-$i" --user 0 "${env[@]}" "${mounts[@]}" \
    -e PYTHONPATH=/app/backend "$image" \
    python /app/backend/scripts/pipeline_bench.py "${bench_args[@]}" --shard "$i/$shards" \
    >> "$bench/logs/$candidate.$subset.$i.log" 2>&1 &
done
wait
out=$bench/$candidate/$subset
echo "$candidate $subset: $(find "$out" -name '*.tagged.pdf' | wc -l) tagged," \
  "$(find "$out" -name '*.failed' | wc -l) failed," \
  "of $(find "$bench/pdfs/$subset" -name '*.pdf' | wc -l) PDFs"
