"""Bookmarks and page labels a reader navigates the remediated PDF by.

The output has one outline: the author's, less entries that lead nowhere and
entries the model is confident are junk, or else one built from the tagged
headings. Page labels match the numbers printed on the pages and never invent
one.
"""

import pikepdf
import pytest

from app.pipeline.page_labels import (
    apply_page_labels,
    detect_label_ranges,
    labels_for,
    printed_numbers,
)
from app.pipeline.tagger import tag_pdf
from app.pipeline.tagger_bookmarks import _add_bookmarks
from tests.pdf_fixtures import helvetica


def _pages(path, page_lines):
    """A PDF whose pages show the given lines of text, top down."""
    pdf = pikepdf.new()
    font = helvetica(pdf)
    for lines in page_lines:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        commands = [f"BT /F1 14 Tf 72 {700 - 30 * i} Td ({line}) Tj ET" for i, line in enumerate(lines)]
        page.Contents = pdf.make_stream("\n".join(commands).encode())
    pdf.save(path)
    return path


def _outline(pdf, entries):
    """Replace the outline with (title, destination, children) entries; a
    destination is a page index, a named destination, or None for none."""
    def items(spec):
        made = []
        for title, destination, *children in spec:
            item = pikepdf.OutlineItem(title, destination)
            item.children.extend(items(children[0] if children else []))
            made.append(item)
        return made

    with pdf.open_outline() as outline:
        outline.root.clear()
        outline.root.extend(items(entries))


def _titles(pdf):
    found = []
    with pdf.open_outline() as outline:
        def walk(items, depth):
            for item in items:
                found.append((depth, item.title))
                walk(item.children, depth + 1)
        walk(outline.root, 0)
    return found


def _blank(pages=3):
    pdf = pikepdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    return pdf


TEXTS = ["Annual Report", "Introduction to the program", "Methods and data"]
HEADINGS = [
    {"level": 1, "text": "Annual Report", "page_index": 0},
    {"level": 2, "text": "Introduction to the program", "page_index": 1},
    {"level": 2, "text": "Methods and data", "page_index": 2},
]


def test_the_authors_outline_is_kept_whole_and_opens_by_default():
    pdf = _blank()
    # "Cover" is not printed on the cover; it is still a real label.
    _outline(pdf, [("Cover", 0), ("Introduction to the Program", 1, [("Methods", 2)])])
    pdf.Root.Outlines.First.SE = pdf.make_indirect(pikepdf.Dictionary(S=pikepdf.Name.H1))

    assert _add_bookmarks(pdf, HEADINGS) == (3, "author")
    assert _titles(pdf) == [(0, "Cover"), (0, "Introduction to the Program"), (1, "Methods")]
    # /SE pointed into the structure tree the tagger replaced.
    assert "/SE" not in pdf.Root.Outlines.First
    assert pdf.Root.PageMode == pikepdf.Name.UseOutlines


def test_entries_that_lead_nowhere_or_have_no_title_go_and_their_children_move_up():
    pdf = _blank()
    _outline(pdf, [
        ("Structure Bookmarks", None, [("Introduction", 1), ("Methods", 2)]),
        ("   ", 2),
        ("Missing", pikepdf.String("no-such-destination")),
    ])

    assert _add_bookmarks(pdf, HEADINGS) == (2, "author")
    assert _titles(pdf) == [(0, "Introduction"), (0, "Methods")]


def test_entries_the_model_is_confident_are_junk_go():
    pdf = _blank()
    _outline(pdf, [("Cover", 0), ("tmp.4417.pdf.Xq2", 1), ("Methods", 2)])
    drop = [
        {"index": 1, "title": "tmp.4417.pdf.Xq2"},
        {"index": 2, "title": "Results"},  # names another entry: the outline changed, so it stays
    ]

    assert _add_bookmarks(pdf, HEADINGS, drop) == (2, "author")
    assert _titles(pdf) == [(0, "Cover"), (0, "Methods")]


def test_when_no_entry_is_left_the_outline_follows_the_headings():
    pdf = _blank()
    _outline(pdf, [("Untitled", None), ("Binder1.pdf", 0)])

    assert _add_bookmarks(pdf, HEADINGS, [{"index": 1, "title": "Binder1.pdf"}]) == (3, "headings")
    assert _titles(pdf) == [(0, "Annual Report"), (1, "Introduction to the program"), (1, "Methods and data")]


def test_named_destinations_resolve_to_their_pages():
    pdf = _blank()
    tree = pikepdf.NameTree.new(pdf)
    tree["methods"] = pikepdf.Array([pdf.pages[2].obj, pikepdf.Name.Fit])
    pdf.Root.Names = pikepdf.Dictionary(Dests=tree.obj)
    _outline(pdf, [("Methods and data", pikepdf.String("methods"))])

    assert _add_bookmarks(pdf, HEADINGS) == (1, "author")


def test_generated_bookmarks_nest_by_heading_level_and_skip_unreadable_headings():
    pdf = _blank()
    headings = [
        {"level": 1, "text": "Part One", "page_index": 0},
        {"level": 2, "text": "Chapter 1", "page_index": 0},
        {"level": 3, "text": "•", "page_index": 1},
        {"level": 3, "text": "Section 1.1", "page_index": 1},
        {"level": 1, "text": "Part Two", "page_index": 2},
    ]

    assert _add_bookmarks(pdf, headings) == (4, "headings")
    assert _titles(pdf) == [(0, "Part One"), (1, "Chapter 1"), (2, "Section 1.1"), (0, "Part Two")]


def test_no_headings_and_no_working_outline_leave_no_outline():
    pdf = _blank(1)
    _outline(pdf, [("Cover", None)])
    pdf.Root.PageMode = pikepdf.Name.UseOutlines

    assert _add_bookmarks(pdf, []) == (0, "")
    assert "/Outlines" not in pdf.Root
    assert "/PageMode" not in pdf.Root


async def test_tagging_ships_one_outline_less_the_reviewed_junk(tmp_path):
    source = _pages(tmp_path / "source.pdf", [[text] for text in TEXTS])
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        _outline(pdf, [("Cover", 0), ("scan_0002", 1), ("Methods and data", 2)])
        pdf.save(source)
    elements = [
        {"type": "heading", "level": 1, "page": index, "text": text,
         "bbox": {"l": 70, "b": 695, "r": 400, "t": 715}}
        for index, text in enumerate(TEXTS)
    ]
    output = tmp_path / "tagged.pdf"
    structure = {
        "elements": elements, "title": "Annual Report",
        "author_outline_review": {"drop": [{"index": 1, "title": "scan_0002"}]},
    }

    result = await tag_pdf(source, output, structure)

    assert (result.bookmarks_added, result.bookmarks_source) == (2, "author")
    with pikepdf.open(output) as pdf:
        assert [title for _, title in _titles(pdf)] == ["Cover", "Methods and data"]


# ── Page labels ──


def _footers(texts):
    return [
        {"type": "artifact", "artifact_type": "page_footer", "page": page, "text": text}
        for page, text in enumerate(texts) if text is not None
    ]


def _labels(texts):
    return labels_for(detect_label_ranges(printed_numbers(_footers(texts), len(texts))), len(texts))


def test_roman_front_matter_and_an_unnumbered_cover_get_the_printed_labels():
    printed = [None, "ii", "iii", "iv", "1", "2", None, "4", "5"]
    assert _labels(printed) == ["i", "ii", "iii", "iv", "1", "2", "3", "4", "5"]


def test_a_cover_before_page_one_gets_roman_labels_and_restarted_numbering_is_followed():
    # A report with a cover, then a second report bound behind it that
    # starts again at 1 after its own unnumbered title page.
    printed = [None, "Page 1", "Page 2", "Page 3", None, "Page 2", "Page 3", "Page 4"]
    assert _labels(printed) == ["i", "1", "2", "3", "1", "2", "3", "4"]


def test_pages_before_the_first_printed_number_are_not_counted_back_past_page_one():
    # An offprint: a repository cover and the article's unnumbered first page,
    # then pages printed 20 to 22. Neither front page is page 18 or 19.
    assert _labels([None, None, "20", "21", "22"]) == ["i", "ii", "20", "21", "22"]


def test_pages_after_the_last_printed_number_are_unnumbered_matter():
    assert _labels(["5", "6", "7", None, None]) == ["5", "6", "7", "i", "ii"]


def test_printed_numbers_that_match_the_page_positions_need_no_labels_despite_an_unnumbered_back_cover():
    printed = [None, "2", "3", "4", None]
    pdf = pikepdf.new()
    for _ in printed:
        pdf.add_blank_page()

    assert apply_page_labels(pdf, _footers(printed)) == "default"
    assert "/PageLabels" not in pdf.Root


def test_two_pages_that_show_only_their_numbers_are_numbered():
    # A two-page insert numbered 1 and 2 ahead of a section numbered again
    # from 1: unnumbered pages share one roman sequence.
    printed = [None, None, "1", "2", None, "1", "2", "3"]
    assert _labels(printed) == ["i", "ii", "1", "2", "iii", "1", "2", "3"]


def test_unnumbered_pages_inside_a_numbering_take_its_numbers():
    # Full-page figures without page numbers between pages 3 and 9.
    printed = ["1", "2", "3", None, None, None, None, None, "9", "10", "11"]
    assert _labels(printed) == [str(n) for n in range(1, 12)]


def test_unnumbered_matter_uses_a_style_no_printed_numbering_uses():
    printed = [None, None, "II", "III", "IV", "v", "vi", "vii"]
    assert _labels(printed) == ["a", "I", "II", "III", "IV", "v", "vi", "vii"]


def test_chapter_prefixed_numbers_keep_their_prefix():
    printed = ["3-1", "3-2", "3-3", "4-1", "4-2", "4-3"]
    pdf = pikepdf.new()
    for _ in printed:
        pdf.add_blank_page()

    assert apply_page_labels(pdf, _footers(printed)) == "written"
    assert [page.label for page in pdf.pages] == printed


@pytest.mark.parametrize(
    "printed",
    [
        ["Spring 2024", "Spring 2024", "Spring 2024", "Spring 2024"],  # the same number on every page
        ["Volume 12", "Volume 12", "Volume 12"],
        ["12 13", "14 15"],  # two spreads agree by chance; a sequence needs three pages
    ],
)
def test_numbers_that_do_not_advance_page_by_page_are_not_page_numbers(printed):
    assert detect_label_ranges(printed_numbers(_footers(printed), len(printed))) == []


def test_numbers_equal_to_the_page_index_need_no_labels_and_wrong_ones_go():
    pdf = pikepdf.new()
    for _ in range(4):
        pdf.add_blank_page()
    pdf.Root.PageLabels = pikepdf.Dictionary(Nums=[0, pikepdf.Dictionary(S=pikepdf.Name.r)])

    assert apply_page_labels(pdf, _footers(["Page 1 of 4", "Page 2 of 4", "Page 3 of 4", "Page 4 of 4"])) == "default"
    assert "/PageLabels" not in pdf.Root


def test_existing_labels_that_match_the_print_are_kept_and_wrong_ones_replaced():
    printed = ["169", "170", "171", "172"]
    pdf = pikepdf.new()
    for _ in printed:
        pdf.add_blank_page()
    kept = pikepdf.Dictionary(Nums=[0, pikepdf.Dictionary(S=pikepdf.Name.D, St=169, P=pikepdf.String(""))])
    pdf.Root.PageLabels = kept
    assert apply_page_labels(pdf, _footers(printed)) == "kept"
    assert pdf.Root.PageLabels.Nums[1].get("/P") == ""

    pdf.Root.PageLabels = pikepdf.Dictionary(Nums=[0, pikepdf.Dictionary(S=pikepdf.Name.D, St=14)])
    assert apply_page_labels(pdf, _footers(printed)) == "written"
    assert [page.label for page in pdf.pages] == printed


async def test_tagging_writes_page_labels_from_the_page_number_artifacts(tmp_path):
    printed = ["i", "ii", "iii", "1", "2", "3"]
    source = _pages(tmp_path / "source.pdf", [[f"Page body {n}"] for n in printed])
    output = tmp_path / "tagged.pdf"

    result = await tag_pdf(source, output, {"elements": _footers(printed), "title": "Labels"})

    assert result.page_labels == "written"
    with pikepdf.open(output) as pdf:
        assert [page.label for page in pdf.pages] == printed
