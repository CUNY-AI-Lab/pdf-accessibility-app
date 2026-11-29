from __future__ import annotations

import asyncio
import copy
import json
import logging
from types import SimpleNamespace
from typing import Any

from app.services.llm_client import make_llm_client_with_overrides, raise_if_model_access_refused
from app.services.remediation_intelligence import generate_remediation_intelligence
from app.services.structure_intelligence_apply import (
    apply_reading_order_change,
    can_accept_reading_order_change,
)
from app.services.table_decisions import queue_table_decisions

READING_ORDER_NOOP_ACTIONS = {"confirm_current_order"}
TABLE_NOOP_ACTIONS = {"confirm_current_headers"}
AUTO_STRUCTURE_TIMEOUT_BUFFER_SECONDS = 30.0

logger = logging.getLogger(__name__)


def _metadata(task: dict[str, Any]) -> dict[str, Any]:
    value = task.get("metadata")
    return dict(value) if isinstance(value, dict) else {}


def _pseudo_task(task: dict[str, Any]) -> Any:
    return SimpleNamespace(
        task_type=str(task.get("task_type") or "review_task"),
        title=str(task.get("title") or ""),
        detail=str(task.get("detail") or ""),
        severity=str(task.get("severity") or "medium"),
        source=str(task.get("source") or "fidelity"),
        metadata_json=json.dumps(_metadata(task)),
    )


def _auto_structure_llm_timeout_seconds(settings: Any) -> int:
    raw_timeout = getattr(settings, "llm_pretag_timeout", getattr(settings, "llm_timeout", 120))
    return max(1, int(raw_timeout or 120))


def _auto_structure_llm_max_retries(settings: Any) -> int:
    raw_retries = getattr(settings, "llm_pretag_max_retries", getattr(settings, "llm_max_retries", 0))
    return max(0, int(raw_retries or 0))


def _auto_structure_task_timeout_seconds(settings: Any) -> float:
    # Table follow-up can issue several sequential LLM calls; keep the whole
    # auto-apply lane bounded so optional assistance cannot stall the workflow.
    per_request_timeout = float(_auto_structure_llm_timeout_seconds(settings))
    return max(60.0, per_request_timeout * 6 + AUTO_STRUCTURE_TIMEOUT_BUFFER_SECONDS)


async def auto_apply_structure_tasks(
    *, job, settings, review_tasks: list[dict[str, Any]], structure_json: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """Generate and apply safe structure changes before persistence.

    Returns:
      remaining_tasks: tasks with attached model intelligence (noop confirmations removed)
      updated_structure: structure after safe applies
      applied_specs: change specs for tasks whose structure changes should be adopted if retry succeeds
    """
    remaining_tasks: list[dict[str, Any]] = []
    applied_specs: list[dict[str, Any]] = []
    current_structure = copy.deepcopy(structure_json)
    task_timeout_seconds = _auto_structure_task_timeout_seconds(settings)

    llm_client = make_llm_client_with_overrides(
        settings,
        timeout=_auto_structure_llm_timeout_seconds(settings),
        max_retries=_auto_structure_llm_max_retries(settings),
    )
    try:
        for index, task in enumerate(review_tasks):
            if not isinstance(task, dict):
                continue
            if not bool(task.get("blocking")) and task.get("task_type") != "table_semantics":
                remaining_tasks.append(task)
                continue
            task_type = str(task.get("task_type") or "")
            if task_type not in {"reading_order", "table_semantics"}:
                remaining_tasks.append(task)
                continue

            pseudo_task = _pseudo_task(task)
            task_metadata = _metadata(task)
            try:
                logger.info(
                    "Auto-applying structure intelligence for %s (timeout=%ss)",
                    task_type,
                    int(task_timeout_seconds),
                )
                intelligence = await asyncio.wait_for(
                    generate_remediation_intelligence(
                        job=job, task=pseudo_task, llm_client=llm_client
                    ),
                    timeout=task_timeout_seconds,
                )
            except TimeoutError:
                logger.warning(
                    "Auto structure intelligence timed out for %s after %.1fs; keeping manual review task.",
                    task_type,
                    task_timeout_seconds,
                )
                task_metadata["auto_apply_attempted"] = True
                task_metadata["auto_apply_error"] = "timeout"
                task_metadata["auto_apply_timeout_seconds"] = round(task_timeout_seconds, 1)
                remaining_tasks.append({**task, "metadata": task_metadata})
                continue
            except Exception as exc:
                raise_if_model_access_refused()
                logger.warning(
                    "Auto structure intelligence failed for %s: %s; keeping manual review task.",
                    task_type,
                    exc,
                )
                task_metadata["auto_apply_attempted"] = True
                task_metadata["auto_apply_error"] = str(exc)
                remaining_tasks.append({**task, "metadata": task_metadata})
                continue

            task_metadata["auto_apply_attempted"] = True
            task_metadata["remediation_intelligence"] = intelligence
            enriched_task = {**task, "metadata": task_metadata}
            suggested_action = str(intelligence.get("suggested_action") or "").strip()

            if task_type == "reading_order":
                page_intelligence = intelligence.get("page_text_intelligence") or {}
                table_items = page_intelligence.get("table_intelligence") or []
                next_structure, queued = queue_table_decisions(current_structure, table_items)
                if queued:
                    applied_specs.append({
                        "task_index": index, "task_type": "table_semantics",
                        "title": "Updated table interpretation",
                        "detail": "Applied table decisions returned during page review.",
                        "importance": "high",
                        "metadata": {"table_intelligence": table_items},
                        "before": {"structure_json": current_structure},
                        "after": {"structure_json": next_structure},
                        "undo_payload": {"kind": "structure_json", "structure_json": current_structure},
                    })
                    current_structure = next_structure

            if task_type == "reading_order":
                if suggested_action in READING_ORDER_NOOP_ACTIONS:
                    # model confirmed current structure; no review needed
                    continue
                if can_accept_reading_order_change(current_structure, intelligence):
                    next_structure = apply_reading_order_change(current_structure, intelligence)
                    if next_structure:
                        applied_specs.append(
                            {
                                "task_index": index,
                                "task_type": task_type,
                                "title": "Updated reading order",
                                "detail": str(
                                    intelligence.get("summary")
                                    or "The model reordered content to improve reading order."
                                ),
                                "importance": "high",
                                "metadata": {
                                    "suggested_action": suggested_action,
                                    "remediation_intelligence": intelligence,
                                },
                                "before": {"structure_json": current_structure},
                                "after": {"structure_json": next_structure},
                                "undo_payload": {
                                    "kind": "structure_json",
                                    "structure_json": current_structure,
                                },
                            }
                        )
                        current_structure = next_structure
                        continue

            if task_type == "table_semantics":
                if suggested_action in TABLE_NOOP_ACTIONS:
                    continue
                items = intelligence.get("table_intelligence") or intelligence.get("proposed_table_updates") or []
                next_structure, queued = queue_table_decisions(current_structure, items)
                if queued:
                    if next_structure:
                        applied_specs.append(
                            {
                                "task_index": index,
                                "task_type": task_type,
                                "title": "Updated table interpretation",
                                "detail": str(
                                    intelligence.get("summary")
                                    or "The model updated table semantics."
                                ),
                                "importance": "high",
                                "metadata": {
                                    "suggested_action": suggested_action,
                                    "remediation_intelligence": intelligence,
                                },
                                "before": {"structure_json": current_structure},
                                "after": {"structure_json": next_structure},
                                "undo_payload": {
                                    "kind": "structure_json",
                                    "structure_json": current_structure,
                                },
                            }
                        )
                        current_structure = next_structure
                        continue

            remaining_tasks.append(enriched_task)
    finally:
        await llm_client.close()

    return remaining_tasks, current_structure, applied_specs
