"""Bookmarks and page labels a reader navigates the remediated PDF by.

The output has one outline: the author's when every entry opens a page that
shows its title, otherwise one built from the tagged headings. Page labels
match the numbers printed on the pages.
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
    """Replace the outline with (title, page index or destination) entries."""
    with pdf.open_outline() as outline:
        outline.root.clear()
        for title, destination in entries:
            item = pikepdf.OutlineItem(title, destination if isinstance(destination, int) else 0)
            outline.root.append(item)
    if any(not isinstance(destination, int) for _, destination in entries):
        item = pdf.Root.Outlines.First
        for _, destination in entries:
            if not isinstance(destination, int):
                del item["/Dest"]
                if destination is not None:
                    item.Dest = destination
            item = item.get("/Next")


def _titles(pdf):
    found = []
    with pdf.open_outline() as outline:
        def walk(items, depth):
            for item in items:
                found.append((depth, item.title))
                walk(item.children, depth + 1)
        walk(outline.root, 0)
    return found


TEXTS = ["Annual Report", "Introduction to the program", "Methods and data"]
HEADINGS = [
    {"level": 1, "text": "Annual Report", "page_index": 0},
    {"level": 2, "text": "Introduction to the program", "page_index": 1},
    {"level": 2, "text": "Methods and data", "page_index": 2},
]


def test_a_working_author_outline_is_kept_and_opens_by_default():
    pdf = pikepdf.new()
    for _ in TEXTS:
        pdf.add_blank_page()
    _outline(pdf, [("Introduction to the Program", 1), ("METHODS AND DATA", 2)])
    pdf.Root.Outlines.First.SE = pdf.make_indirect(pikepdf.Dictionary(S=pikepdf.Name.H1))

    count, source = _add_bookmarks(pdf, HEADINGS, lambda index: TEXTS[index])

    assert (count, source) == (2, "author")
    assert _titles(pdf) == [(0, "Introduction to the Program"), (0, "METHODS AND DATA")]
    # /SE pointed into the structure tree the tagger replaced.
    assert "/SE" not in pdf.Root.Outlines.First
    assert pdf.Root.PageMode == pikepdf.Name.UseOutlines


@pytest.mark.parametrize(
    "entries",
    [
        [("Introduction to the program", 1), ("Cover", 0)],  # a label the page does not show
        [("Introduction to the program", 1), ("Methods and data", None)],  # opens nothing
        [("Introduction to the program", 1), ("   ", 2)],  # no title
        [("report_final_v2.docx", 0)],  # a file name, not the page's text
    ],
)
def test_an_outline_with_a_broken_entry_is_replaced_by_the_headings(entries):
    pdf = pikepdf.new()
    for _ in TEXTS:
        pdf.add_blank_page()
    _outline(pdf, entries)

    count, source = _add_bookmarks(pdf, HEADINGS, lambda index: TEXTS[index])

    assert (count, source) == (3, "headings")
    assert _titles(pdf) == [(0, "Annual Report"), (1, "Introduction to the program"), (1, "Methods and data")]


def test_named_destinations_resolve_to_their_pages():
    pdf = pikepdf.new()
    for _ in TEXTS:
        pdf.add_blank_page()
    tree = pikepdf.NameTree.new(pdf)
    tree["methods"] = pikepdf.Array([pdf.pages[2].obj, pikepdf.Name.Fit])
    pdf.Root.Names = pikepdf.Dictionary(Dests=tree.obj)
    _outline(pdf, [("Methods and data", pikepdf.String("methods"))])

    assert _add_bookmarks(pdf, HEADINGS, lambda index: TEXTS[index]) == (1, "author")

    # The same title on a page that does not show it is not kept.
    tree["methods"] = pikepdf.Array([pdf.pages[0].obj, pikepdf.Name.Fit])
    _outline(pdf, [("Methods and data", pikepdf.String("methods"))])
    assert _add_bookmarks(pdf, HEADINGS, lambda index: TEXTS[index]) == (3, "headings")


def test_generated_bookmarks_nest_by_heading_level_and_skip_unreadable_headings():
    pdf = pikepdf.new()
    for _ in range(3):
        pdf.add_blank_page()
    headings = [
        {"level": 1, "text": "Part One", "page_index": 0},
        {"level": 2, "text": "Chapter 1", "page_index": 0},
        {"level": 3, "text": "•", "page_index": 1},
        {"level": 3, "text": "Section 1.1", "page_index": 1},
        {"level": 1, "text": "Part Two", "page_index": 2},
    ]

    assert _add_bookmarks(pdf, headings, lambda index: "") == (4, "headings")
    assert _titles(pdf) == [(0, "Part One"), (1, "Chapter 1"), (2, "Section 1.1"), (0, "Part Two")]


def test_no_headings_and_no_working_outline_leave_no_outline():
    pdf = pikepdf.new()
    pdf.add_blank_page()
    _outline(pdf, [("Cover", 0)])
    pdf.Root.PageMode = pikepdf.Name.UseOutlines

    assert _add_bookmarks(pdf, [], lambda index: "") == (0, "")
    assert "/Outlines" not in pdf.Root
    assert "/PageMode" not in pdf.Root


async def test_tagging_ships_one_outline_never_the_authors_and_a_generated_one(tmp_path):
    source = _pages(tmp_path / "source.pdf", [[text] for text in TEXTS])
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        _outline(pdf, [("Annual Report", 0), ("Introduction to the program", 1), ("Methods and data", 2)])
        pdf.save(source)
    elements = [
        {"type": "heading", "level": 1, "page": index, "text": text,
         "bbox": {"l": 70, "b": 695, "r": 400, "t": 715}}
        for index, text in enumerate(TEXTS)
    ]
    output = tmp_path / "tagged.pdf"

    result = await tag_pdf(source, output, {"elements": elements, "title": "Annual Report"})

    assert (result.bookmarks_added, result.bookmarks_source) == (3, "author")
    with pikepdf.open(output) as pdf:
        assert [title for _, title in _titles(pdf)] == TEXTS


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
