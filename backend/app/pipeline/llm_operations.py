"""Counts of what the pipeline's model requests used."""

from typing import Any


def empty_llm_usage() -> dict[str, float | int]:
    return {
        "request_count": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
    }


def llm_usage_snapshot(recorder: Any) -> dict[str, float | int]:
    if recorder is None:
        return empty_llm_usage()
    return {
        "request_count": int(getattr(recorder, "request_count", 0) or 0),
        "prompt_tokens": int(getattr(recorder, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(recorder, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(recorder, "total_tokens", 0) or 0),
        "cost_usd": float(getattr(recorder, "cost_usd", 0.0) or 0.0),
    }
