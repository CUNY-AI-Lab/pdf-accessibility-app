"""What may still change in a document once the models have finished its plan.

Reviewers compared every page with what a screen reader says for it
(model_led_remediation). The steps after that may repair the file, but what is
heard in it stays as they left it, and so do the problems they left open.
"""

from pathlib import Path
from typing import Any

from app.services.structure_text import screen_reader_page_markdown


def is_settled(structure_json: dict[str, Any] | None) -> bool:
    return isinstance(structure_json, dict) and bool(structure_json.get("plan_decided"))


def sounds_the_same(changed: Path, reviewed: Path) -> bool:
    """Whether a listener hears the same on every page: the words and their
    order, headings, lists, tables with their headers, links and descriptions,
    as the reviewers were given them."""
    return screen_reader_page_markdown(changed)[0] == screen_reader_page_markdown(reviewed)[0]
