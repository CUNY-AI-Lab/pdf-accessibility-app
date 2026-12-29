"""What is kept when work on a PDF stops: why, and what the step had found and used.

An error's message can quote the document, so it goes only to the person. What
is described here is the program's own names and counts.
"""

import re
from typing import Any

from app.pipeline.llm_operations import empty_llm_usage, llm_usage_snapshot
from app.services.llm_client import active_llm_usage


def _kind(error: BaseException) -> str:
    """The error's type, and its code or the status a service answered with."""
    code = getattr(error, "code", None) or getattr(getattr(error, "response", None), "status_code", None)
    # A service chooses its codes, and could send a sentence.
    known = isinstance(code, str | int) and re.fullmatch(r"[\w.-]{1,40}", str(code))
    return f"{type(error).__name__}:{code}" if known else type(error).__name__


def describe_failure(error: BaseException) -> dict[str, str]:
    """The kind of error, what caused it, and the calls in this app that led to it.

    ``worker/src/contract.ts`` (failureDetailSchema) is the other side of this.
    """
    cause = error
    while cause.__cause__ is not None:
        cause = cause.__cause__
    calls: list[str] = []
    step = error.__traceback__
    while step is not None:
        module = str(step.tb_frame.f_globals.get("__name__", ""))
        if module.startswith("app."):
            name = step.tb_frame.f_code.co_name.strip("<>")
            calls.append(f"{module.rsplit('.', 1)[-1]}.{name}:{step.tb_lineno}")
        step = step.tb_next
    return {
        "reason": _kind(error) if cause is error else f"{_kind(error)}<{_kind(cause)}",
        # The last few say what was being done. An error raised again by many
        # tasks collects the calls of each.
        "where": " > ".join(calls[-6:]),
    }


class StepWork:
    """The step being worked on, with what it has found and used so far."""

    def __init__(self) -> None:
        self._usage = active_llm_usage()
        self.begin(None)

    def begin(self, step: str | None) -> None:
        self.step = step
        self.found: dict[str, int] = {}
        self._before = llm_usage_snapshot(self._usage)

    def so_far(self, saved: dict[str, Any] | None = None) -> dict[str, Any]:
        """The step's result as it stands, on top of what it had ``saved``.

        Every ``*llm_usage`` in a result counts towards the PDF's cost, so what
        was saved under another name is not counted again.
        """
        saved = saved or {}
        counted = [
            value for key, value in saved.items()
            if key.endswith("llm_usage") and key != "llm_usage" and isinstance(value, dict)
        ]
        now = llm_usage_snapshot(self._usage)
        used = {
            key: max(0, now[key] - self._before[key] - sum(usage.get(key) or 0 for usage in counted))
            for key in empty_llm_usage()
        }
        return {
            **saved,
            **({"found": dict(self.found)} if self.found else {}),
            **({"llm_usage": used} if used["request_count"] else {}),
        }
