"""What the downloadable report tells the person who uploaded the PDF."""

from datetime import datetime

from app.models import Job
from app.services.html_report import render_html_report


def _report(harness: dict[str, object]) -> str:
    job = Job(id="job", original_filename="a.pdf", status="complete", updated_at=datetime(2026, 12, 30, 21, 49), steps=[])
    return render_html_report(job, {"remediation": {"model_led_harness": harness}}, [], [])


def test_the_report_lists_changed_numbers_and_the_text_left_silent() -> None:
    changed = {"page": 3, "was": "1O5", "now": "105", "before": "of", "after": "<men>", "times": 2, "row": 2, "column": 4}
    report = _report(
        {
            "changed_numbers": [changed, {"page": 4, "was": "17", "now": "", "before": "", "after": "", "times": 1}],
            "left_silent": [{"page": 5, "text": "Draft & copy", "reason": "A mark behind the text."}],
        }
    )

    for said in ("Page 3", "1O5", "105", "row 2, column 4", "of 105 &lt;men&gt;", "2 times", "Page 4", "17"):
        assert said in report
    for said in ("Page 5", "Draft &amp; copy", "A mark behind the text."):
        assert said in report


def test_the_report_names_the_time_zone() -> None:
    assert "09:49 PM UTC" in _report({})
