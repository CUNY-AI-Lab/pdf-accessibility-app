"""Resumable head-to-head benchmark for the production `app.services.model_led_remediation` harness.

Runs the real production `remediate_with_harness()` + `tag_pdf()` + `validate_pdf()` on a
list of `<subset>/<stem>` documents from a `bench_data/fix6` directory, writing outputs as
`<out_dir>/<subset>/<stem>.tagged.pdf` (compatible with `score_structure.py` and
`screen_reader_check.py`) plus per-doc `.report.json` and an aggregate `summary.json`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import traceback
from contextvars import ContextVar
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS.parent))

from app.config import Settings  # noqa: E402
from app.pipeline.fonts.tounicode import with_readable_characters  # noqa: E402
from app.pipeline.tagger import tag_pdf  # noqa: E402
from app.pipeline.validator import validate_pdf  # noqa: E402
from app.services.llm_client import LlmClient, track_llm_usage  # noqa: E402
from app.services.model_led_plan import _check_visual_fidelity_sync  # noqa: E402
from app.services.model_led_remediation import remediate_with_harness  # noqa: E402
from app.services.thread_work import to_thread  # noqa: E402

CACHED_PRICES = {"inkling-2-small": 0.10}
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "inkling-2-small": (0.30, 1.00),
    "deepseek-v4.1-flash-1214": (0.30, 1.20),
    "deepseek-v4.1-flash-1017": (0.30, 1.20),
    "kimi-k2.5": (0.60, 3.00),
    "kimi-k3": (3.30, 16.50),
    "mistral-large-3-675b-instruct": (0.50, 1.50),
}


TRACE: ContextVar[Path | None] = ContextVar("trace", default=None)


def _without_pictures(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    return ["[picture]" if b.get("type") == "image_url" else b.get("text") for b in content]


def record_model_calls() -> None:
    """Write each call's newest message, answer and time beside the document's report."""
    send = LlmClient.chat_completion

    async def recorded(self: LlmClient, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        started = time.time()
        row: dict[str, Any] = {
            "model": self.model,
            "at": round(started, 1),
            "job": str(messages[0].get("content"))[:40],
            "messages": len(messages),
            "conversation": kwargs.get("conversation"),
            "newest": _without_pictures(messages[-1].get("content")),
        }
        try:
            response = await send(self, messages, **kwargs)
            message = response["choices"][0]["message"]
            row |= {
                "answer": message.get("content"),
                "calls": [c["function"] for c in message.get("tool_calls") or []],
                "usage": response.get("usage"),
            }
            return response
        except Exception as exc:
            row["error"] = repr(exc)[:300]
            raise
        finally:
            row["seconds"] = round(time.time() - started, 1)
            if (path := TRACE.get()) is not None:
                with path.open("a") as out:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")

    LlmClient.chat_completion = recorded  # type: ignore[method-assign]


def get_api_key() -> str:
    key = os.environ.get("CAIL_API_KEY") or os.environ.get("LLM_API_KEY")
    if key:
        return key.strip()
    return subprocess.check_output(
        ["security", "find-generic-password", "-s", "cail-gateway", "-w"],
        text=True,
    ).strip()


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> float:
    pin, pout = MODEL_PRICES.get(model, (0.30, 1.20))
    fresh = prompt_tokens - cached_tokens
    return (fresh * pin + cached_tokens * CACHED_PRICES.get(model, pin) + completion_tokens * pout) / 1_000_000.0


def cached_tokens_in(trace: Path) -> int:
    """How many tokens the model had read before, over a document's calls."""
    rows = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    details = [(row.get("usage") or {}).get("prompt_tokens_details") or {} for row in rows]
    return sum(int(detail.get("cached_tokens") or 0) for detail in details)


async def run_one(
    doc_key: str,
    bench_dir: Path,
    out_dir: Path,
    settings: Settings,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    subset, stem = doc_key.split("/", 1)
    inputs_dir = bench_dir / subset / f"{stem}.tag-inputs"
    out_sub = out_dir / subset
    out_sub.mkdir(parents=True, exist_ok=True)
    out_pdf = out_sub / f"{stem}.tagged.pdf"
    report_path = out_sub / f"{stem}.report.json"

    if report_path.exists() and out_pdf.exists():
        print(f"SKIP (cached) {doc_key}", flush=True)
        return json.loads(report_path.read_text())

    async with sem:
        t0 = time.time()
        print(f"START {doc_key}", flush=True)
        trace = out_sub / f"{stem}.calls.jsonl"
        trace.unlink(missing_ok=True)
        TRACE.set(trace)
        try:
            structure = json.loads((inputs_dir / "structure.json").read_text())
            args = json.loads((inputs_dir / "arguments.json").read_text())
            input_pdf = await with_readable_characters(inputs_dir / "input.pdf", out_sub / f"{stem}.readable.pdf")
            with track_llm_usage() as usage:
                result = await remediate_with_harness(
                    input_pdf=input_pdf,
                    structure_json=structure,
                    original_filename=args.get("original_filename", f"{stem}.pdf"),
                    settings=settings,
                    existing_alt_texts=args.get("alt_texts"),
                )
            alt_dicts = [
                {
                    "figure_index": a.figure_index,
                    "text": a.generated_text,
                    "status": "rejected" if a.status.value == "rejected" else "approved",
                    "decorative": a.status.value == "rejected",
                }
                for a in result.alt_texts
                if a.generated_text or a.status.value == "rejected"
            ]
            await tag_pdf(
                input_path=input_pdf,
                output_path=out_pdf,
                structure_json=result.structure_json,
                alt_texts=alt_dicts,
                original_filename=args.get("original_filename", f"{stem}.pdf"),
            )
            validation = await validate_pdf(
                pdf_path=out_pdf,
                verapdf_path=settings.verapdf_path,
                flavour=settings.verapdf_flavour,
                timeout_seconds=settings.subprocess_timeout_validation,
            )
            if validation.error:
                raise RuntimeError(f"PDF/UA check could not run: {validation.error}")
            failed_rules = sorted(
                v.rule_id
                for v in validation.violations
                if v.severity == "error" and "-7.21." not in v.rule_id
            )
            pc = int(structure.get("page_count", 1))
            vf = await to_thread(_check_visual_fidelity_sync, input_pdf, out_pdf)

            est_cost = estimate_cost(
                settings.llm_model, usage.prompt_tokens, usage.completion_tokens, cached_tokens_in(trace)
            )
            audit = result.audit
            rec: dict[str, Any] = {
                "doc": doc_key,
                "status": "ok",
                "pages": pc,
                "elapsed_s": round(time.time() - t0, 1),
                "requests": usage.request_count,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "est_cost_usd": round(est_cost, 4),
                "review": audit["review"],
                "rounds": audit["rounds"],
                "fixer_turns": sum(run["turns"] for run in audit["fixers"]),
                "total_edits": audit["total_edits"],
                "unresolved": audit["unresolved"],
                "failed_rules": failed_rules,
                "audit": audit,
                "zero_diff": vf.get("zero_diff"),
                "title": result.structure_json.get("title"),
            }
            report_path.write_text(json.dumps(rec, indent=2))
            print(
                f"DONE  {doc_key} ({pc}p) | {rec['elapsed_s']}s | req={usage.request_count} "
                f"rounds={rec['rounds']} turns={rec['fixer_turns']} edits={rec['total_edits']} "
                f"review={rec['review']} unresolved={len(rec['unresolved'])} rules={failed_rules} "
                f"zero_diff={rec['zero_diff']} cost~${rec['est_cost_usd']:.4f}",
                flush=True,
            )
            return rec
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            rec = {
                "doc": doc_key,
                "status": "error",
                "elapsed_s": round(time.time() - t0, 1),
                "error": repr(exc),
            }
            print(f"FAIL  {doc_key}: {exc!r}", flush=True)
            return rec


async def run_all(opts: argparse.Namespace) -> None:
    key = get_api_key()
    os.environ["LLM_API_KEY"] = key
    settings = Settings(
        llm_api_key=key,
        llm_model=opts.model,
        use_model_led_harness=True,
        llm_harness_workers=opts.workers,
        llm_harness_review_models=opts.reviewers,
        llm_harness_judge_model=opts.judge,
        llm_harness_fixer_effort=opts.fixer_effort,
        llm_harness_review_effort=opts.review_effort,
        llm_model_rpm_limit=opts.rpm_limit,
    )
    record_model_calls()
    sem = asyncio.Semaphore(max(1, opts.doc_concurrency))
    results = await asyncio.gather(
        *[run_one(doc, opts.bench_dir, opts.out_dir, settings, sem) for doc in opts.docs]
    )
    opts.out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = opts.out_dir / "summary.json"
    summary_path.write_text(json.dumps(results, indent=2))
    ok = [r for r in results if r.get("status") == "ok"]
    errs = [r for r in results if r.get("status") != "ok"]
    total_cost = sum(float(r.get("est_cost_usd") or 0.0) for r in ok)
    total_pages = sum(int(r.get("pages") or 0) for r in ok)
    print(
        f"\nSUMMARY: {len(ok)}/{len(results)} ok, {len(errs)} failed | "
        f"{total_pages} pages | est_cost~${total_cost:.4f} | saved to {summary_path}",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bench-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--model", default="inkling-2-small")
    parser.add_argument("--fixer-effort", default="low")
    parser.add_argument("--review-effort", default="low")
    parser.add_argument("--reviewers", default="inkling-2-small,inkling-2-small")
    parser.add_argument("--judge", default="", help="model that decides disputes (default: a reader)")
    parser.add_argument("--workers", type=int, default=24)
    parser.add_argument("--doc-concurrency", type=int, default=2)
    parser.add_argument("--rpm-limit", type=int, default=0)
    parser.add_argument("docs", nargs="+")
    opts = parser.parse_args()
    asyncio.run(run_all(opts))


if __name__ == "__main__":
    main()
