import asyncio

import pikepdf
import pytest

from app.services import bookmark_intelligence
from app.services.bookmark_intelligence import (
    collect_bookmark_heading_candidates,
    review_author_outline_with_intelligence,
)
from tests.pdf_fixtures import helvetica


def _outlined_pdf(path, page_texts, outline):
    """Pages showing ``page_texts``, with an outline of (title, page index or
    None, children) entries."""
    pdf = pikepdf.new()
    font = helvetica(pdf)
    for text in page_texts:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        page.Contents = pdf.make_stream(f"BT /F1 14 Tf 72 700 Td ({text}) Tj ET".encode())

    def items(spec):
        made = []
        for title, destination, *children in spec:
            item = pikepdf.OutlineItem(title, destination)
            item.children.extend(items(children[0] if children else []))
            made.append(item)
        return made

    with pdf.open_outline() as root:
        root.root.extend(items(outline))
    pdf.save(path)
    return path


class _FakeModel:
    """Stands in for the model: records each request, returns the given junk."""

    def __init__(self, monkeypatch, junk, fail_parts=()):
        # fail_parts: the first entry index of each part whose request fails
        self.requests = []
        self.previews = []
        self.junk = junk
        self.fail_parts = set(fail_parts)
        monkeypatch.setattr(bookmark_intelligence, "request_llm_json", self.reply)
        monkeypatch.setattr(bookmark_intelligence, "page_preview_parts", self.preview)

    def preview(self, job, pages):
        self.previews.append(list(pages))
        return [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{page}"}} for page in pages]

    async def reply(self, *, content, **kwargs):
        import json

        context = json.loads(content[-1]["text"].split("\n", 1)[1])
        self.requests.append((content, context))
        if context["entries"][0]["index"] in self.fail_parts:
            raise RuntimeError("cut off")
        return {"task_type": "author_outline_review", "junk": self.junk}


def test_the_model_sees_working_entries_and_only_confident_junk_is_dropped(tmp_path, monkeypatch):
    source = _outlined_pdf(
        tmp_path / "source.pdf",
        ["Annual Report", "Introduction", "Results", "Thanks"],
        [
            ("Cover", 0),
            ("Structure Bookmarks", None, [("Introduction", 1)]),
            ("tmp.88.pdf.Kd2", 2),
            ("Back matter", 3),
        ],
    )
    model = _FakeModel(monkeypatch, [
        {"index": 3, "confidence": "high"},
        {"index": 4, "confidence": "medium"},
        {"index": 1, "confidence": "high"},  # not sent: it leads nowhere and goes anyway
        {"index": 40, "confidence": "high"},
    ])

    updated, audit = asyncio.run(review_author_outline_with_intelligence(
        pdf_path=source, structure_json={"elements": []}, original_filename="report.pdf", llm_client=None,
    ))

    content, context = model.requests[0]
    assert [(e["index"], e["title"], e["page"], e["title_on_page"]) for e in context["entries"]] == [
        (0, "Cover", 1, False),
        (2, "Introduction", 2, True),
        (3, "tmp.88.pdf.Kd2", 3, False),
        (4, "Back matter", 4, False),
    ]
    assert model.previews and set(model.previews[0]) <= {1, 2, 3, 4}
    assert any(part.get("type") == "image_url" for part in content)
    assert updated["author_outline_review"] == {"drop": [{"index": 3, "title": "tmp.88.pdf.Kd2"}]}
    assert audit["unsure"] == [{"index": 4, "title": "Back matter"}]


def test_a_long_outline_is_reviewed_in_parts(tmp_path, monkeypatch):
    source = _outlined_pdf(
        tmp_path / "source.pdf", ["One", "Two", "Three"],
        [(f"Entry {n}", n % 3) for n in range(5)],
    )
    monkeypatch.setattr(bookmark_intelligence, "REVIEW_CHUNK_ENTRIES", 2)
    model = _FakeModel(monkeypatch, [{"index": 4, "confidence": "high"}])

    updated, _ = asyncio.run(review_author_outline_with_intelligence(
        pdf_path=source, structure_json={}, original_filename="x.pdf", llm_client=None,
    ))

    assert sorted([e["index"] for e in context["entries"]] for _, context in model.requests) == [[0, 1], [2, 3], [4]]
    # Each part may only name its own entries; index 4 was named in all three.
    assert updated["author_outline_review"]["drop"] == [{"index": 4, "title": "Entry 4"}]


def test_a_part_the_model_cannot_answer_keeps_its_entries(tmp_path, monkeypatch):
    source = _outlined_pdf(
        tmp_path / "source.pdf", ["One", "Two", "Three"],
        [(f"Entry {n}", n % 3) for n in range(4)],
    )
    monkeypatch.setattr(bookmark_intelligence, "REVIEW_CHUNK_ENTRIES", 2)
    _FakeModel(monkeypatch, [{"index": n, "confidence": "high"} for n in range(4)], fail_parts={0})

    updated, audit = asyncio.run(review_author_outline_with_intelligence(
        pdf_path=source, structure_json={}, original_filename="x.pdf", llm_client=None,
    ))

    assert [entry["index"] for entry in updated["author_outline_review"]["drop"]] == [2, 3]
    assert len(audit["failed_parts"]) == 1


def test_when_every_part_fails_the_review_fails(tmp_path, monkeypatch):
    source = _outlined_pdf(tmp_path / "source.pdf", ["One"], [("Entry", 0)])
    _FakeModel(monkeypatch, [], fail_parts={0})

    with pytest.raises(RuntimeError):
        asyncio.run(review_author_outline_with_intelligence(
            pdf_path=source, structure_json={}, original_filename="x.pdf", llm_client=None,
        ))


@pytest.mark.parametrize("outline", [[], [("Nowhere", None)]])
def test_no_working_outline_asks_nothing(tmp_path, monkeypatch, outline):
    source = _outlined_pdf(tmp_path / "source.pdf", ["One"], outline)
    model = _FakeModel(monkeypatch, [])

    updated, audit = asyncio.run(review_author_outline_with_intelligence(
        pdf_path=source, structure_json={"title": "x"}, original_filename="x.pdf", llm_client=None,
    ))

    assert model.requests == [] and updated == {"title": "x"} and audit["attempted"] is False


def test_collect_bookmark_heading_candidates_uses_toc_and_post_toc_headings():
    structure_json = {
        "elements": [
            {"type": "toc_caption", "text": "TABLE OF CONTENTS", "page": 2, "toc_group_ref": "toc-0"},
            {"type": "toc_item", "text": "1 Panel Report", "page": 2, "toc_group_ref": "toc-0"},
            {"type": "heading", "text": "U.S. Department of Commerce", "page": 1, "level": 6},
            {"type": "heading", "text": "2. ATLANTIC BLUEFISH", "page": 4, "level": 2},
            {"type": "paragraph", "text": "Bluefish stock status and management.", "page": 4},
            {"type": "heading", "text": "References", "page": 5, "level": 2},
        ],
    }

    payload = collect_bookmark_heading_candidates(structure_json)

    assert [item["text"] for item in payload["toc_entries"]] == ["TABLE OF CONTENTS", "1 Panel Report"]
    assert [item["text"] for item in payload["heading_candidates"]] == [
        "2. ATLANTIC BLUEFISH",
        "References",
    ]
    assert payload["pages"] == [3, 5, 6]
    assert payload["heading_candidates"][0]["section_key"] == "2"
    assert payload["heading_candidates"][0]["parent_section_key"] == "2"
    assert payload["heading_candidates"][0]["previous_heading_text"] == "U.S. Department of Commerce"
    assert payload["heading_candidates"][0]["next_heading_text"] == "References"
    assert payload["heading_candidates"][0]["following_body_text"] == "Bluefish stock status and management"


def test_collect_bookmark_heading_candidates_tracks_neighbor_body_text():
    structure_json = {
        "elements": [
            {"type": "toc_caption", "text": "TABLE OF CONTENTS", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "toc_item", "text": "4.3.8. Footnotes and endnotes", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "heading", "text": "4.3.8. Footnotes and endnotes", "page": 40, "level": 1},
            {"type": "paragraph", "text": "Section overview paragraph.", "page": 40},
            {"type": "heading", "text": "Adding IDs", "page": 42, "level": 1},
            {"type": "paragraph", "text": "Every footnote must have a unique ID.", "page": 42},
            {"type": "heading", "text": "Procedure:", "page": 42, "level": 1},
        ],
    }

    payload = collect_bookmark_heading_candidates(structure_json)
    adding_ids = next(entry for entry in payload["heading_candidates"] if entry["text"] == "Adding IDs")

    assert adding_ids["previous_body_text"] == "Section overview paragraph"
    assert adding_ids["following_body_text"] == "Every footnote must have a unique ID"


def test_collect_bookmark_heading_candidates_tracks_landmark_body_text():
    structure_json = {
        "elements": [
            {"type": "toc_caption", "text": "TABLE OF CONTENTS", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "toc_item", "text": "3 Links", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "heading", "text": "3 Links", "page": 30, "level": 1},
            {"type": "paragraph", "text": "Introductory body paragraph.", "page": 30},
            {"type": "paragraph", "text": "Link texts and the Contents key", "page": 31},
            {"type": "paragraph", "text": "Meaningful link texts help users understand the purpose of the link.", "page": 31},
        ],
    }

    payload = collect_bookmark_heading_candidates(structure_json)
    landmark = next(entry for entry in payload["landmark_candidates"] if entry["text"] == "Link texts and the Contents key")

    assert landmark["previous_body_text"] == "Introductory body paragraph"
    assert landmark["following_body_text"] == "Meaningful link texts help users understand the purpose of the link"


def test_collect_bookmark_heading_candidates_tracks_toc_target_pages():
    structure_json = {
        "elements": [
            {"type": "toc_caption", "text": "TABLE OF CONTENTS", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "toc_item", "text": "1 Introduction", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "toc_item", "text": "9 Resources", "page": 1, "toc_group_ref": "toc-0"},
            {"type": "heading", "text": "1 Introduction", "page": 5, "level": 1},
            {"type": "heading", "text": "9 Resources", "page": 80, "level": 1},
        ],
    }

    payload = collect_bookmark_heading_candidates(structure_json)

    assert [item["target_page"] for item in payload["toc_entries"]] == [None, 6, 81]
    assert [item["target_index"] for item in payload["toc_entries"]] == [None, 3, 4]
