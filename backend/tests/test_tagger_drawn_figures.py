"""Approved descriptions of figures drawn as vector shapes, such as charts."""

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

CHART = {"l": 100, "b": 100, "r": 300, "t": 220}
INTRO = {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 245, "r": 120, "t": 262}}
CLOSING = {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 55, "r": 120, "t": 72}}

# Axes, a gridline and three bars, each in a graphics state of its own.
SHAPES = b"""q .5 w 110 110 m 110 210 l S Q
q .5 w 110 110 m 290 110 l S Q
q .8 G 110 160 m 290 160 l S Q
q .2 .4 .8 rg 130 110 30 40 re f Q
q .8 .4 .2 rg 180 110 30 90 re f Q
q .2 .7 .3 rg 230 110 30 60 re f Q
"""
LABELS = b"""BT /F1 8 Tf 135 101 Td (Spring) Tj ET
BT /F1 8 Tf 185 101 Td (Summer) Tj ET
BT /F1 8 Tf 112 212 Td (Visits) Tj ET
"""


def digital_page(path, drawing, *, form=None, matrix=(1, 0, 0, 1, 0, 0), form_box=(0, 0, 400, 300)):
    """Two passages with ``drawing`` painted between them. ``form`` is the
    content of a form XObject that ``drawing`` can paint as /Fm0, and /Im0 is
    a small grey image."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    image = pdf.make_stream(bytes(range(40, 240, 2)))
    image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    image.Width, image.Height, image.BitsPerComponent = 10, 10, 8
    image.ColorSpace = pikepdf.Name.DeviceGray
    resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(F1=helvetica(pdf)), XObject=pikepdf.Dictionary(Im0=image),
    )
    page.Resources = resources
    if form is not None:
        xobject = pdf.make_stream(form)
        xobject.Type, xobject.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        xobject.BBox, xobject.Matrix = list(form_box), list(matrix)
        xobject.Resources = pikepdf.Dictionary(
            Font=resources.Font, XObject=pikepdf.Dictionary(Im0=image),
        )
        page.Resources.XObject.Fm0 = xobject
    page.Contents = pdf.make_stream(
        b"BT /F1 10 Tf 30 250 Td (First passage) Tj ET\n" + drawing
        + b"\nBT /F1 10 Tf 30 60 Td (Last passage) Tj ET"
    )
    pdf.save(path)
    return path


def figure(index=0, box=CHART):
    return {"type": "figure", "page": 0, "figure_index": index, "bbox": box}


def approved(index=0, text="Bar chart of visits by season"):
    return {"figure_index": index, "status": "approved", "text": text}


async def tagged(source, *elements, alt_texts=(approved(),)):
    """Tag the page, with ``elements`` between its passages, and check that it
    looks the same."""
    output = source.with_name("tagged.pdf")
    await tag_pdf(source, output, {"elements": [INTRO, *elements, CLOSING]}, list(alt_texts))
    assert rendered(output) == rendered(source)
    return output


def heard(path):
    return " ".join(screen_reader_text(path).split())


def painted(path):
    """What each structure element or artifact paints, in painting order:
    (role, operator) for every mark of a path, image or shading, with the
    role looked up in the structure tree rather than read from the stream."""
    paints = {"S", "f", "B", "sh", "Do", "INLINE IMAGE"}
    with pikepdf.open(path) as pdf:
        page = pdf.pages[0]
        roles = {}

        def walk(node):
            for kid in node.K if isinstance(node.get("/K"), pikepdf.Array) else [node.get("/K")]:
                if not isinstance(kid, pikepdf.Dictionary):
                    continue
                if kid.get("/Type") == pikepdf.Name.MCR:
                    owner = kid.get("/Stm", page.obj)
                    roles[(owner.objgen, int(kid.MCID))] = (str(node.S), str(node.get("/Alt", "")))
                else:
                    walk(kid)

        walk(pdf.Root.StructTreeRoot.K[0])

        def read(owner, objgen):
            marks, found = [], []
            for instruction in pikepdf.parse_content_stream(owner):
                operator = str(instruction.operator)
                if operator == "BDC" and "/MCID" in instruction.operands[1]:
                    marks.append(roles[(objgen, int(instruction.operands[1].MCID))][0])
                elif operator in {"BMC", "BDC"}:
                    marks.append(str(instruction.operands[0]))
                elif operator == "EMC":
                    marks.pop()
                elif operator in paints:
                    name = str(instruction.operands[0]) if operator == "Do" else ""
                    if name.startswith("/Fm"):
                        assert not marks
                        form = owner.Resources.XObject[name]
                        found += read(form, form.objgen)
                    else:
                        assert len(marks) == 1
                        found.append((marks[-1].lstrip("/"), name.lstrip("/") or operator))
            assert not marks
            return found

        return read(page, page.obj.objgen)


def structure(path):
    """The document's children: a role, or (role, description, pieces of content)."""
    with pikepdf.open(path) as pdf:
        return [
            (str(kid.Alt), len(kid.K) if isinstance(kid.K, pikepdf.Array) else 1)
            if kid.S == pikepdf.Name.Figure else str(kid.S)
            for kid in pdf.Root.StructTreeRoot.K[0].K
        ]


async def test_described_chart_is_one_figure_and_its_labels_stay_readable(tmp_path):
    source = digital_page(tmp_path / "chart.pdf", SHAPES + LABELS)
    output = await tagged(source, figure())
    assert painted(output) == [("Figure", "S")] * 3 + [("Figure", "f")] * 3
    # One piece of content, not one for each line and bar.
    assert structure(output) == ["/P", ("Bar chart of visits by season", 1), "/P", "/P"]
    assert heard(output) == "First passage Spring Summer Visits Last passage"


async def test_chart_labels_drawn_between_its_shapes_stay_readable(tmp_path):
    shapes, labels = SHAPES.splitlines(), LABELS.splitlines()
    drawing = b"\n".join([*shapes[:3], labels[0], shapes[3], labels[1], *shapes[4:], labels[2]])
    output = await tagged(digital_page(tmp_path / "chart.pdf", drawing), figure())
    assert {role for role, _ in painted(output)} == {"Figure"}
    assert structure(output) == ["/P", ("Bar chart of visits by season", 3), "/P", "/P"]
    assert heard(output) == "First passage Spring Summer Visits Last passage"


@pytest.mark.parametrize("in_form", [False, True])
async def test_drawing_of_shapes_and_images_is_one_figure(tmp_path, in_form):
    inline = b"q 30 0 0 30 250 180 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q\n"
    drawing = SHAPES + b"q 190 0 0 110 105 105 cm /Im0 Do Q\n" + inline + SHAPES
    # The image fills the form, as a placed picture's does, but not the page.
    source = digital_page(
        tmp_path / "mixed.pdf", b"q /Fm0 Do Q" if in_form else drawing,
        form=drawing, form_box=(105, 105, 295, 215),
    )
    output = await tagged(source, figure())
    assert painted(output) == [
        *[("Figure", "S")] * 3, *[("Figure", "f")] * 3, ("Figure", "Im0"),
        ("Figure", "INLINE IMAGE"), *[("Figure", "S")] * 3, *[("Figure", "f")] * 3,
    ]
    assert structure(output) == ["/P", ("Bar chart of visits by season", 2), "/P"]
    assert heard(output) == "First passage Last passage"


async def test_chart_in_a_scaled_form_is_a_figure_and_its_labels_stay_readable(tmp_path):
    # The form draws the chart at twice its size, down and to the left.
    half = b"2 0 0 2 -40 -60 cm\n" + SHAPES + LABELS
    source = digital_page(
        tmp_path / "form.pdf", b"q 1 0 0 1 10 15 cm /Fm0 Do Q", form=half,
        matrix=(.5, 0, 0, .5, 10, 15), form_box=(0, 0, 800, 600),
    )
    output = await tagged(source, figure())
    assert painted(output) == [("Figure", "S")] * 3 + [("Figure", "f")] * 3
    assert structure(output) == ["/P", ("Bar chart of visits by season", 1), "/P", "/P"]
    assert heard(output) == "First passage Spring Summer Visits Last passage"


async def test_rules_borders_and_table_lines_stay_artifacts(tmp_path):
    table = {
        "type": "table", "page": 0, "num_rows": 1, "num_cols": 2,
        "bbox": {"l": 200, "b": 120, "r": 290, "t": 140},
        "cells": [
            {"row": 0, "col": col, "text": text,
             "bbox": {"l": left, "b": 120, "r": left + 45, "t": 140}}
            for col, left, text in [(0, 200, "One"), (1, 245, "Two")]
        ],
    }
    around = b"""q 5 5 390 290 re S Q
q 30 240 m 380 240 l S Q
q 95 20 m 95 280 l S Q
q .9 g 90 80 220 160 re f Q
"""
    grid = b"""q 200 120 90 20 re S Q
q 245 120 m 245 140 l S Q
BT /F1 8 Tf 205 126 Td (One) Tj 45 0 Td (Two) Tj ET
"""
    chart = b"q .2 .4 .8 rg 110 110 30 100 re f Q\n"
    source = digital_page(tmp_path / "page.pdf", around + chart + grid)
    output = await tagged(source, figure(), table)
    assert painted(output) == [
        *[("Artifact", "S")] * 3, ("Artifact", "f"), ("Figure", "f"), *[("Artifact", "S")] * 2,
    ]
    assert heard(output) == "First passage One Two Last passage"


async def test_only_the_part_of_a_shape_that_shows_decides_where_it_belongs(tmp_path):
    # A gradient and a page-wide fill, both clipped to the chart, then a
    # chart-sized fill clipped to the margin.
    drawing = b"""q 110 110 180 100 re W n .7 g 0 0 400 300 re f Q
q 110 110 90 100 re W n /Sh0 sh Q
q 0 0 99 300 re W n .5 g 20 110 270 100 re f Q
"""
    source = digital_page(tmp_path / "clipped.pdf", drawing)
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Resources.Shading = pikepdf.Dictionary(Sh0=pikepdf.Dictionary(
            ShadingType=2, ColorSpace=pikepdf.Name.DeviceGray, Coords=[110, 0, 200, 0],
            Function=pikepdf.Dictionary(FunctionType=2, Domain=[0, 1], C0=[0], C1=[1], N=1),
        ))
        pdf.save(source)
    output = await tagged(source, figure())
    assert painted(output) == [("Figure", "f"), ("Figure", "sh"), ("Artifact", "f")]


async def test_each_drawing_gets_its_own_description(tmp_path):
    left, right = {**CHART, "r": 170}, {**CHART, "l": 220}
    drawing = b"q 110 110 40 60 re f Q\nq 230 110 40 90 re f Q\n0 g 115 180 20 20 re f"
    output = await tagged(
        digital_page(tmp_path / "pair.pdf", drawing), figure(0, left), figure(1, right),
        alt_texts=[approved(0, "Left drawing"), approved(1, "Right drawing")],
    )
    assert structure(output) == ["/P", ("Left drawing", 2), ("Right drawing", 1), "/P"]


@pytest.mark.parametrize("decision", [
    [], [{"figure_index": 0, "status": "rejected", "text": "Ornament", "decorative": True}],
])
async def test_drawing_without_an_approved_description_stays_an_artifact(tmp_path, decision):
    source = digital_page(tmp_path / "chart.pdf", SHAPES)
    output = await tagged(source, figure(), alt_texts=decision)
    assert {role for role, _ in painted(output)} == {"Artifact"}
    assert structure(output) == ["/P", "/P"]


async def test_panel_behind_text_read_as_text_stays_an_artifact(tmp_path):
    words = b"".join(
        b"BT /F1 20 Tf 102 %d Td (Visit the reading room) Tj ET\n" % y for y in range(102, 215, 19)
    )
    source = digital_page(tmp_path / "panel.pdf", b"q .9 g 100 100 200 120 re f Q\n" + words)
    output = await tagged(source, figure())
    assert painted(output) == [("Artifact", "f")]
    assert structure(output) == ["/P", "/P", "/P"]


async def test_a_bar_across_a_photo_does_not_carry_its_description(tmp_path):
    # The page-wide photo is behind the page's text. Only the figure's part of
    # it, painted beneath it, is the figure.
    photo = b"q 400 0 0 300 0 0 cm /Im0 Do Q\n"
    bar = b"q .8 0 0 rg 100 100 200 8 re f Q\n"
    output = await tagged(digital_page(tmp_path / "photo.pdf", photo + bar), figure())
    assert painted(output) == [("Figure", "Im0"), ("Artifact", "Im0"), ("Artifact", "f")]
    # A chart over the same photo is still the figure.
    output = await tagged(digital_page(tmp_path / "chart.pdf", photo + SHAPES), figure())
    assert painted(output) == [("Artifact", "Im0"), *[("Figure", "S")] * 3, *[("Figure", "f")] * 3]


async def test_the_picture_behind_a_drawing_in_a_form_is_not_part_of_it(tmp_path):
    form = b"q 280 0 0 230 20 20 cm /Im0 Do Q\n" + SHAPES
    source = digital_page(
        tmp_path / "form.pdf", b"q /Fm0 Do Q", form=form, form_box=(20, 20, 300, 250),
    )
    output = await tagged(source, figure())
    assert painted(output) == [("Artifact", "Im0"), *[("Figure", "S")] * 3, *[("Figure", "f")] * 3]


async def test_a_form_drawn_twice_gets_a_description_for_each_place(tmp_path):
    logo = b"q 0 0 60 60 re f Q"
    source = digital_page(
        tmp_path / "logos.pdf", b"q 1 0 0 1 105 130 cm /Fm0 Do Q q 1 0 0 1 225 130 cm /Fm0 Do Q",
        form=logo, form_box=(0, 0, 60, 60),
    )
    output = await tagged(
        source, figure(0, {**CHART, "r": 170}), figure(1, {**CHART, "l": 220}),
        alt_texts=[approved(0, "Left logo"), approved(1, "Right logo")],
    )
    assert painted(output) == [("Figure", "f")] * 2
    assert structure(output) == ["/P", ("Left logo", 1), ("Right logo", 1), "/P"]


@pytest.mark.parametrize("wrapper", [
    b"/Span <</ActualText (Key)>> BDC %s EMC",
    # Not valid, but some producers draw inside text objects.
    b"BT %s ET",
])
async def test_a_drawing_is_not_joined_across_markers_or_text_objects(tmp_path, wrapper):
    bar = b"120 110 20 60 re f"
    drawing = b"\n".join([bar, wrapper % b"160 110 20 80 re f", bar.replace(b"120", b"200", 1)])
    output = await tagged(digital_page(tmp_path / "chart.pdf", drawing), figure())
    assert structure(output) == ["/P", ("Bar chart of visits by season", 3), "/P"]
    with pikepdf.open(output) as pdf:
        inside, opened = False, []
        for instruction in pikepdf.parse_content_stream(pdf.pages[0]):
            operator = str(instruction.operator)
            if operator in {"BT", "ET"}:
                inside = operator == "BT"
            elif operator == "BDC":
                opened.append((str(instruction.operands[0]), inside))
            elif operator == "EMC":
                # Each marker closes in the text object it was opened in.
                assert opened.pop()[1] == inside
        assert not opened


async def test_a_drawn_logo_full_of_ocr_text_gets_its_description(tmp_path):
    # OCR's reading of the logo covers it, which does not make it a text box.
    reading = b"".join(
        b"BT 3 Tr /F1 20 Tf 102 %d Td (Public reading rooms) Tj ET\n" % y for y in range(102, 215, 19)
    )
    source = digital_page(tmp_path / "logo.pdf", b"q .2 .4 .8 rg 100 100 200 120 re f Q\n" + reading)
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        page.Contents = pdf.make_stream(page.Contents.read_bytes().replace(b"BT /F1", b"BT 3 Tr /F1"))
        pdf.save(source)
    output = await tagged(source, figure())
    assert painted(output) == [("Figure", "f")]
    assert "Public reading rooms" in heard(output)
