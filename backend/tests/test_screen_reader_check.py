"""The screen-reader check: the reading the tags intend, what PDFKit and NVDA
present, and the mismatches between them."""

from pathlib import Path

import pikepdf

from scripts.screen_reader_check import intended_reading
from scripts.screen_reader_compare import (
    compare,
    reading_from_nvda,
    reading_from_pdfkit,
)
from tests.pdf_fixtures import helvetica


def _tagged_pdf(path: Path) -> None:
    """H2, a paragraph, a described Figure, a two-item list with labels, and a
    table whose second row is one cell spanning both columns."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 400))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    lines = [
        ("H2", "Getting started"),
        ("P", "Read this first"),
        ("Lbl", "1."),
        ("LBody", "Open the file"),
        ("Lbl", "2."),
        ("LBody", "Save a copy"),
        ("TH", "Year"),
        ("TH", "Price"),
        ("TD", "No sales"),
    ]
    stream = b"".join(
        b"/%s <</MCID %d>> BDC BT /F1 10 Tf 20 %d Td (%s) Tj ET EMC\n"
        % (role.encode(), mcid, 380 - 20 * mcid, text.encode())
        for mcid, (role, text) in enumerate(lines)
    )
    page.Contents = pdf.make_stream(stream)

    def element(role, kids, **extra):
        return pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.StructElem, S=pikepdf.Name(f"/{role}"), Pg=page.obj,
                K=kids, **extra,
            )
        )

    items = [
        element("LI", pikepdf.Array([element("Lbl", 2 * n + 2), element("LBody", 2 * n + 3)]))
        for n in range(2)
    ]
    spanning = pikepdf.Dictionary(O=pikepdf.Name.Table, ColSpan=2)
    table = element("Table", pikepdf.Array([
        element("TR", pikepdf.Array([element("TH", 6), element("TH", 7)])),
        element("TR", pikepdf.Array([element("TD", 8, A=spanning)])),
    ]))
    document = element("Document", pikepdf.Array([
        element("H2", 0),
        element("P", 1),
        element("Figure", pikepdf.Array([]), Alt=pikepdf.String("A map of the campus")),
        element("L", pikepdf.Array(items)),
        table,
    ]))
    pdf.Root.StructTreeRoot = pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot, K=document)
    )
    pdf.save(path)


def test_intended_reading_holds_headings_figures_lists_and_table_cells(tmp_path):
    path = tmp_path / "tagged.pdf"
    _tagged_pdf(path)
    reading = intended_reading(path)
    assert reading["headings"] == [{"level": 2, "text": "Getting started"}]
    assert reading["figures"] == [{"alt": "A map of the campus"}]
    assert reading["lists"] == [{"depth": 0, "items": [
        {"label": "1.", "text": "Open the file"},
        {"label": "2.", "text": "Save a copy"},
    ]}]
    [table] = reading["tables"]
    assert (table["rows"], table["columns"]) == (2, 2)
    assert [(c["row"], c["column"], c["header"], c["text"]) for c in table["cells"]] == [
        (0, 0, True, "Year"), (0, 1, True, "Price"), (1, 0, False, "No sales"),
    ]
    assert reading["text"].split() == (
        "Getting started Read this first 1. Open the file 2. Save a copy Year Price No sales"
    ).split()


def _text(value, *runs):
    """PDFKit's paragraph: a static text whose children repeat it in runs."""
    return {"role": "AXStaticText", "value": value, "children": [
        {"role": "AXStaticText", "value": run} for run in (runs or (value,))
    ]}


def _pdfkit_tree(*, heading_level=2, alt="A map of the campus", label="1.", order=None):
    blocks = [
        {"role": "AXHeading", "value": heading_level, "children": [_text("Getting started")]},
        _text("Read this first"),
        {"role": "AXImage", "label": alt, "children": [{"role": "AXStaticText", "value": ""}]},
        {"role": "AXList", "children": [
            {"role": "AXGroup", "children": [_text(f"{label}\nOpen the file")]},
            {"role": "AXGroup", "children": [_text("2.\nSave a copy")]},
        ]},
        {"role": "AXTable", "row_count": 2, "column_count": 2, "children": [
            {"role": "AXRow", "children": [
                {"role": "AXCell", "row": 0, "column": 0, "children": [_text("Year")]},
                {"role": "AXCell", "row": 0, "column": 1, "children": [_text("Price")]},
            ]},
            {"role": "AXRow", "children": [
                {"role": "AXCell", "row": 1, "column": 0, "children": [_text("No sales")]},
            ]},
        ]},
    ]
    if order:
        blocks = [blocks[index] for index in order]
    return {"role": "AXScrollArea", "children": [
        {"role": "AXPage", "children": [{"role": "AXGroup", "children": blocks}]},
        {"role": "AXScrollBar", "children": [{"role": "AXButton"}]},
    ]}


def _intended(tmp_path):
    path = tmp_path / "tagged.pdf"
    _tagged_pdf(path)
    return intended_reading(path)


def test_a_faithful_presentation_scores_one(tmp_path):
    result = compare(_intended(tmp_path), reading_from_pdfkit(_pdfkit_tree()))
    assert result["score"] == 1
    assert result["text"]["extra_words"] == 0  # repeated runs are read once


def test_paragraph_runs_are_read_not_the_parent_value_that_pdfkit_cuts_short():
    tree = {"role": "AXGroup", "children": [_text("Read this", "Read this", "first")]}
    assert reading_from_pdfkit(tree)["text"].split() == ["Read", "this", "first"]


def test_each_kind_of_mismatch_is_found(tmp_path):
    presented = reading_from_pdfkit(
        _pdfkit_tree(heading_level=3, alt="", label="", order=[1, 0, 2, 3, 4])
    )
    result = compare(_intended(tmp_path), presented)
    assert result["headings"]["level_differs"] == 1
    assert result["figures"]["not_spoken"] == 1
    assert result["figures"]["without_description"] == 1
    assert result["lists"]["labels_lost"] == 1
    assert result["text"]["moved_words"] == 2  # "Getting started" now comes second
    assert result["text"]["missing_words"] == 1  # the lost label "1."
    assert result["score"] < 1


def test_missing_and_misplaced_table_cells_are_counted(tmp_path):
    tree = _pdfkit_tree()
    table = tree["children"][0]["children"][0]["children"][4]
    table["children"][1]["children"][0]["column"] = 1
    result = compare(_intended(tmp_path), reading_from_pdfkit(tree))
    assert result["tables"]["cells_in_place"] == 2
    assert result["scores"]["tables"] == 2 / 3


def test_nvda_speech_from_either_viewer_is_read_as_the_same_reading():
    # Chrome says a graphic's role before its name, Firefox a figure's name
    # before its role; both announce pages as landmarks or regions after
    # their toolbar.
    chrome = {
        "lines": [
            ["button, Zoom in"],
            ["Page 1, landmark, heading, Getting started"],
            ["Read this first, grouping, graphic, A map of the campus, out of grouping"],
            ["list, with 2 items, 1. Open the file"],
            ["2. Save a copy, out of list"],
            ["table, with 2 rows and 2 columns, row 1, column 1, Year"],
        ],
        "headings": [["Page 1, landmark, Getting started, heading"], ["no next heading"]],
    }
    firefox = {
        "lines": [
            ["Notification, region, clickable, graphic, Info"],
            ["out of region, Page 1, region, heading, level 2, Getting, started"],
            ["Read, this, first"],
            ["A, map, of, the, campus, figure"],
            ["out of figure, list, with 2 items, 1., Open, the, file"],
            ["2., Save, a, copy, out of list"],
            ["table, with 2 rows and 2 columns, row 1, column 1, Year"],
        ],
        "headings": [["Page 1, region, Getting, started, heading, level 2"], ["no next heading"]],
    }
    for transcript, level in ((chrome, 0), (firefox, 2)):
        reading = reading_from_nvda(transcript)
        assert reading["headings"] == [{"level": level, "text": "Getting started"}]
        assert reading["figures"] == [{"alt": "A map of the campus"}]
        assert reading["lists"] == [{"depth": 0, "count": 2, "items": []}]
        assert (reading["tables"][0]["rows"], reading["tables"][0]["columns"]) == (2, 2)
        assert reading["text"].split() == (
            "Getting started Read this first 1. Open the file 2. Save a copy Year"
        ).split()


def test_nvda_announced_sizes_are_compared_with_the_tags(tmp_path):
    transcript = {
        "lines": [
            ["Page 1, landmark, heading, level 2, Getting started"],
            ["Read this first, graphic, A map of the campus"],
            ["list, with 3 items, 1. Open the file 2. Save a copy"],
            ["table, with 2 rows and 3 columns, Year Price No sales"],
        ],
        "headings": [["Getting started, heading, level 2"]],
    }
    result = compare(_intended(tmp_path), reading_from_nvda(transcript))
    assert result["lists"]["lists_size_differs"] == 1
    assert result["tables"]["size_differs"] == 1
    assert result["scores"]["lists"] == 0
    assert result["scores"]["tables"] == 0
    assert result["scores"]["headings"] == 1
    assert result["scores"]["figures"] == 1
