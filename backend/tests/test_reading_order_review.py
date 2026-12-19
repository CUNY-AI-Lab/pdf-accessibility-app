"""The pre-tag reading-order review and the check that verifies its result."""

import asyncio
from types import SimpleNamespace

from app.pipeline import fidelity
from app.pipeline.reading_order import (
    READING_ORDER_REVIEW_KEY,
    text_order_difference,
    xycut_labels,
    xycut_plus_plus_order,
)
from app.services import intelligence_reading_order as review
from app.services.release_policy import apply_release_policy

LONG = "a sentence of running text long enough to count as a fragment"


def _two_columns(page=0, rows=3):
    """Docling-style order that reads across the columns, row by row."""
    return [
        {"type": "paragraph", "page": page, "text": f"{column} column row {row} {LONG}",
         "bbox": {"l": x, "b": 680 - 70 * row, "r": x + 210, "t": 700 - 70 * row}}
        for row in range(rows) for column, x in (("left", 50), ("right", 340))
    ]


def _one_column(page):
    return [
        {"type": "paragraph", "page": page, "text": f"line {row} {LONG}",
         "bbox": {"l": 50, "b": 680 - 70 * row, "r": 550, "t": 700 - 70 * row}}
        for row in range(3)
    ]


def test_xycut_plus_plus_reads_columns_top_to_bottom():
    elements = _two_columns()
    order = xycut_plus_plus_order(
        [element["bbox"] for element in elements], xycut_labels([element["type"] for element in elements])
    )
    assert order == [0, 2, 4, 1, 3, 5]


def test_moved_text_is_what_one_order_reads_elsewhere_ignoring_figures():
    elements = [
        {"type": "paragraph", "text": "x" * 40},
        {"type": "paragraph", "text": "y" * 25},
        {"type": "figure", "text": "z" * 90},
        {"type": "paragraph", "text": "w" * 50},
    ]
    moved = text_order_difference(elements, [0, 1, 2, 3], [2, 0, 3, 1])
    assert moved["same"] is False
    assert moved["moved_chars"] == 25
    assert text_order_difference(elements, [0, 1, 2, 3], [2, 0, 1, 3])["same"] is True


def test_only_pages_where_the_orders_disagree_go_to_the_model():
    short = [
        {"type": "paragraph", "page": 2, "text": "1.", "bbox": {"l": 340, "b": 680, "r": 360, "t": 700}},
        {"type": "paragraph", "page": 2, "text": f"left {LONG}", "bbox": {"l": 50, "b": 680, "r": 260, "t": 700}},
    ]
    elements = _two_columns(0) + _one_column(1) + short
    targets = review.reading_order_review_targets(elements)
    assert [target["page"] for target in targets] == [0]
    blocks = review.reading_order_page_blocks(elements, targets[0])
    assert blocks["page"] == 1
    assert blocks["layout_order"] == [f"review-{i}" for i in (0, 2, 4, 1, 3, 5)]


def _answer(ids, confidence="high", updates=()):
    return {"confidence": confidence, "suggested_action": "reorder_review",
            "ordered_review_ids": ids, "element_updates": list(updates)}


def test_a_confident_answer_reorders_the_page_and_artifacts_keep_their_slots():
    elements = [{"type": "artifact", "page": 0, "text": "running head"}] + _two_columns()
    elements[2] = {**elements[2], "type": "heading", "level": 2}
    structure = {"elements": elements}
    target = review.reading_order_review_targets(elements)[0]
    decided = ["review-1", "review-3", "review-5", "review-2", "review-4", "review-6"]
    record = review.decide_reading_order_page(
        elements, target,
        _answer(decided, updates=[{"review_id": "review-2", "new_type": "paragraph"}]),
    )
    assert record["status"] == "applied"
    applied = review.apply_reading_order_decisions(structure, [target], [record])
    texts = [element["text"] for element in applied["elements"]]
    assert texts[0] == "running head"
    assert texts[1:] == [elements[int(review_id.split("-")[1])]["text"] for review_id in decided]
    right_top = next(element for element in applied["elements"] if element["text"].startswith("right column row 0"))
    assert right_top["type"] == "paragraph" and "level" not in right_top
    assert all(element.get("reading_order_source") == "model" for element in applied["elements"][1:])
    assert applied[READING_ORDER_REVIEW_KEY]["pages"][0]["status"] == "applied"


def test_an_unsure_or_incomplete_answer_changes_nothing():
    elements = _two_columns()
    target = review.reading_order_review_targets(elements)[0]
    ids = ["review-0", "review-2", "review-4", "review-1", "review-3", "review-5"]
    unsure = review.decide_reading_order_page(elements, target, _answer(ids, confidence="medium"))
    incomplete = review.decide_reading_order_page(elements, target, _answer(ids[:4]))
    assert (unsure["status"], incomplete["status"]) == ("uncertain", "failed")
    structure = review.apply_reading_order_decisions({"elements": elements}, [target, target], [unsure, incomplete])
    assert structure["elements"] == elements


def _settings(enabled=True):
    return SimpleNamespace(
        auto_apply_reading_order=enabled, llm_max_concurrency=2, llm_timeout=30,
        llm_retry_max_backoff_seconds=0, llm_pretag_timeout=30, llm_pretag_max_retries=0,
    )


class _Client:
    async def close(self):
        pass


def test_the_pretag_review_asks_about_each_disputed_page_and_applies_the_answer(monkeypatch):
    asked = []

    async def fake_generate(**kwargs):
        asked.append(kwargs["page_blocks"])
        return _answer(kwargs["page_blocks"]["layout_order"])

    monkeypatch.setattr(review, "generate_reading_order_intelligence", fake_generate)
    monkeypatch.setattr(review, "make_pretag_llm_client", lambda settings: _Client())
    elements = _two_columns(0) + _one_column(1)
    structure, audit = asyncio.run(review.apply_pretag_reading_order_review(
        job=SimpleNamespace(), settings=_settings(), structure_json={"elements": elements},
    ))
    assert [blocks["page"] for blocks in asked] == [1]
    assert audit["status_counts"] == {"applied": 1}
    assert [element["text"] for element in structure["elements"][:6]] == [
        elements[i]["text"] for i in (0, 2, 4, 1, 3, 5)
    ]

    unchanged, audit = asyncio.run(review.apply_pretag_reading_order_review(
        job=SimpleNamespace(), settings=_settings(enabled=False), structure_json={"elements": elements},
    ))
    assert unchanged == {"elements": elements} and audit["reason"] == "disabled"


def _check(structure, heard_pages):
    out = fidelity._FidelityCollector()
    out.heard_pages = heard_pages
    fidelity._check_reading_order(SimpleNamespace(structure_json=structure, output_text_error=None), out)
    report = {"checks": out.checks}
    tasks = list(out.tasks_by_key.values())
    apply_release_policy(report, tasks, compliant=True)
    return out.checks[0], tasks


def _heard(elements, order):
    return " ".join(elements[i]["text"] for i in order)


def test_reading_order_check_compares_with_the_model_or_the_layout_not_docling():
    elements = _two_columns()
    columns = [0, 2, 4, 1, 3, 5]
    # Unreviewed: the tagged reading follows Docling across the columns.
    check, tasks = _check({"elements": elements}, [_heard(elements, range(6))])
    assert check["status"] == "warning"
    assert tasks and not tasks[0]["blocking"]
    check, tasks = _check({"elements": elements}, [_heard(elements, columns)])
    assert check["status"] == "pass" and not tasks

    settled = {"elements": elements, READING_ORDER_REVIEW_KEY: {"pages": [{"page": 1, "status": "confirmed"}]}}
    check, tasks = _check(settled, [_heard(elements, range(6))])
    assert check["status"] == "pass" and not tasks
    check, tasks = _check(settled, [_heard(elements, columns)])
    assert check["status"] == "fail" and tasks[0]["blocking"]


def test_a_page_the_model_could_not_settle_holds_the_job():
    elements = _two_columns()
    unsettled = {"elements": elements, READING_ORDER_REVIEW_KEY: {"pages": [{"page": 1, "status": "uncertain"}]}}
    check, tasks = _check(unsettled, [_heard(elements, range(6))])
    assert check["status"] == "fail"
    assert check["metrics"]["unsettled_pages"] == [1]
    assert tasks[0]["blocking"]


def test_the_review_changes_roles_but_leaves_heading_levels_to_the_document():
    elements = _two_columns()
    elements[0] = {**elements[0], "type": "heading", "level": 6}
    target = review.reading_order_review_targets(elements)[0]
    ids = ["review-0", "review-2", "review-4", "review-1", "review-3", "review-5"]
    record = review.decide_reading_order_page(elements, target, _answer(ids, updates=[
        {"review_id": "review-0", "new_type": "heading", "new_level": 1},
        {"review_id": "review-1", "new_type": "heading", "new_level": 2},
    ]))
    assert record["element_updates"] == [
        {"page": 1, "review_id": "review-1", "new_type": "heading", "new_level": 2}
    ]


def test_a_second_model_settles_what_the_first_could_not(monkeypatch):
    asked = []

    class Named(_Client):
        def __init__(self, model):
            self.model = model

    async def fake_generate(**kwargs):
        model = kwargs["llm_client"].model
        asked.append(model)
        confidence = "high" if model == "second" else "medium"
        return _answer(kwargs["page_blocks"]["layout_order"], confidence=confidence)

    monkeypatch.setattr(review, "generate_reading_order_intelligence", fake_generate)
    monkeypatch.setattr(review, "make_pretag_llm_client", lambda settings: Named(settings.llm_model))
    settings = _settings()
    settings.llm_model, settings.llm_review_model = "first", "second"
    structure, audit = asyncio.run(review.apply_pretag_reading_order_review(
        job=SimpleNamespace(), settings=settings, structure_json={"elements": _two_columns()},
    ))
    assert asked == ["first", "second"]
    page = structure[READING_ORDER_REVIEW_KEY]["pages"][0]
    assert (page["status"], page["first_status"], page["decided_by"]) == ("applied", "uncertain", "review_model")
    assert audit["status_counts"] == {"applied": 1}

    # Empty or same review model makes no second call.
    asked.clear()
    settings.llm_review_model = ""
    structure, audit = asyncio.run(review.apply_pretag_reading_order_review(
        job=SimpleNamespace(), settings=settings, structure_json={"elements": _two_columns()},
    ))
    assert asked == ["first"]
    assert audit["status_counts"] == {"uncertain": 1}


def test_a_failed_second_model_keeps_the_first_models_uncertain_record(monkeypatch):
    class Named(_Client):
        def __init__(self, model):
            self.model = model

    async def fake_generate(**kwargs):
        if kwargs["llm_client"].model == "second":
            raise RuntimeError("timeout")
        return _answer(kwargs["page_blocks"]["layout_order"], confidence="medium")

    monkeypatch.setattr(review, "generate_reading_order_intelligence", fake_generate)
    monkeypatch.setattr(review, "make_pretag_llm_client", lambda settings: Named(settings.llm_model))
    settings = _settings()
    settings.llm_model, settings.llm_review_model = "first", "second"
    structure, audit = asyncio.run(review.apply_pretag_reading_order_review(
        job=SimpleNamespace(), settings=settings, structure_json={"elements": _two_columns()},
    ))
    page = structure[READING_ORDER_REVIEW_KEY]["pages"][0]
    assert page["status"] == "uncertain"
    assert page["review_model_status"] == "failed"
    assert page["proposed_review_ids"] == [f"review-{i}" for i in (0, 2, 4, 1, 3, 5)]
    assert audit["status_counts"] == {"uncertain": 1}


def test_unsettled_pages_warn_instead_of_holding_when_set_to(monkeypatch):
    async def fake_generate(**kwargs):
        return _answer(kwargs["page_blocks"]["layout_order"], confidence="medium")

    monkeypatch.setattr(review, "generate_reading_order_intelligence", fake_generate)
    monkeypatch.setattr(review, "make_pretag_llm_client", lambda settings: _Client())
    elements = _two_columns()
    settings = _settings()
    settings.reading_order_hold_unsettled = False
    structure, _ = asyncio.run(review.apply_pretag_reading_order_review(
        job=SimpleNamespace(), settings=settings, structure_json={"elements": elements},
    ))
    assert structure[READING_ORDER_REVIEW_KEY]["hold_unsettled"] is False
    check, tasks = _check(structure, [_heard(elements, range(6))])
    assert check["status"] == "warning"
    assert tasks and not tasks[0]["blocking"]
