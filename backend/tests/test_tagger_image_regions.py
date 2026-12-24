"""Descriptions of one part of a larger image: a logo on a poster, a picture
in a screenshot, a photo whose neighbour reaches under it."""

import pikepdf
import pytest

from app.pipeline.tagger import tag_pdf
from app.services.structure_text import screen_reader_text
from tests.pdf_fixtures import helvetica, rendered

POSTER = (40, 90, 320, 140)
LOGO = {"l": 60, "b": 110, "r": 120, "t": 150}
# What a soft mask lets through, and how that is to be read.
MASKS = {"soft mask": (128, [0, 1]), "white mask": (255, [0, 1]), "black mask": (255, [1, 0])}
CODE = {"l": 280, "b": 110, "r": 330, "t": 160}


def page_with_images(path, content, *, text="", image=None, state=None, form=None):
    """Two passages with ``content`` painted between them. /Im0 and /Im1 are
    images, and /Gs0 a graphics state. ``text`` is hidden, as OCR leaves it."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(400, 300))
    font = pikepdf.Dictionary(F1=helvetica(pdf))

    def grey(step):
        # A different grey in every cell, so a misplaced repaint shows.
        stream = pdf.make_stream(
            bytes((x * 23 + y * step) % 200 + 40 for y in range(30) for x in range(40))
        )
        stream.Type, stream.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        stream.Width, stream.Height, stream.BitsPerComponent = 40, 30, 8
        stream.ColorSpace = pikepdf.Name.DeviceGray
        return stream

    xobjects = pikepdf.Dictionary(Im0=grey(41), Im1=grey(17))
    if image in MASKS:
        shown, decode = MASKS[image]
        mask = pdf.make_stream(bytes([shown]))
        mask.Type, mask.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        mask.Width, mask.Height, mask.BitsPerComponent = 1, 1, 8
        mask.ColorSpace, mask.Decode = pikepdf.Name.DeviceGray, decode
        xobjects.Im0.SMask = mask
    elif image == "stencil":
        stencil = pdf.make_stream(bytes([0b10101010, 0b01010101] * 4))
        stencil.Type, stencil.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        stencil.Width, stencil.Height, stencil.BitsPerComponent = 8, 8, 1
        stencil.ImageMask = True
        xobjects.Im0 = stencil
    resources = pikepdf.Dictionary(
        Font=font, XObject=xobjects,
        ExtGState=pikepdf.Dictionary(
            Gs0=pikepdf.Dictionary(state or {}),
            Gs1=pikepdf.Dictionary({"/ca": 1, "/BM": pikepdf.Name.Normal}),
        ),
    )
    page.Resources = resources
    if form is not None:
        xobject = pdf.make_stream(form)
        xobject.Type, xobject.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        xobject.BBox = [0, 0, 400, 300]
        xobject.Resources = pikepdf.Dictionary(Font=font, XObject=pikepdf.Dictionary(Im0=xobjects.Im0))
        page.Resources.XObject.Fm0 = xobject
    page.Contents = pdf.make_stream(
        b"BT /F1 10 Tf 30 270 Td (First passage) Tj ET\n" + content + b"\n"
        + (b"BT 3 Tr /F1 9 Tf 150 180 Td (%s) Tj ET\n" % text.encode() if text else b"")
        + b"BT 0 Tr /F1 10 Tf 30 60 Td (Last passage) Tj ET"
    )
    pdf.save(path)
    return path


def place(name, x, y, width, height, *, clip=None):
    cut = b"%d %d %d %d re W n " % clip if clip else b""
    return b"q %s%d 0 0 %d %d %d cm /%s Do Q" % (cut, width, height, x, y, name.encode())


def figure(index, box):
    return {"type": "figure", "page": 0, "figure_index": index, "bbox": box}


def approved(index, text):
    return {"figure_index": index, "status": "approved", "text": text}


async def tagged(source, *elements, alt_texts):
    output = source.with_name("tagged.pdf")
    await tag_pdf(source, output, {"elements": [
        {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 265, "r": 120, "t": 282}},
        *elements,
        {"type": "paragraph", "page": 0, "bbox": {"l": 25, "b": 55, "r": 120, "t": 72}},
    ]}, alt_texts)
    assert rendered(output) == rendered(source)
    heard = screen_reader_text(output)
    assert heard.index("First passage") < heard.index("Last passage")
    return output


def images(path):
    """{description: [(image, box it is cut to)]} for each Figure, the box
    being None where the figure has the whole placement."""
    with pikepdf.open(path) as pdf:
        page = pdf.pages[0]
        alts = {}
        for node in pdf.Root.StructTreeRoot.K[0].K:
            kids = node.K if isinstance(node.K, pikepdf.Array) else [node.K]
            if node.S == pikepdf.Name.Figure:
                alts |= {(k.get("/Stm", page.obj).objgen, int(k.MCID)): str(node.Alt) for k in kids}
        found = {alt: [] for alt in alts.values()}

        def read(owner, objgen):
            alt, points = None, []
            for instruction in pikepdf.parse_content_stream(owner):
                operator, operands = str(instruction.operator), instruction.operands
                if operator == "BDC" and "/MCID" in operands[1]:
                    alt, points = alts.get((objgen, int(operands[1].MCID))), []
                elif operator == "EMC":
                    alt = None
                elif operator in {"m", "l"}:
                    points.append((float(operands[0]), float(operands[1])))
                elif operator == "Do":
                    xobject = owner.Resources.XObject[str(operands[0])]
                    if xobject.Subtype == pikepdf.Name.Form:
                        read(xobject, xobject.objgen)
                    elif alt is not None:
                        # The points are in the unit square of the image.
                        cut = None
                        if points:
                            xs, ys = zip(*points)
                            cut = tuple(round(v, 2) for v in (min(xs), min(ys), max(xs), max(ys)))
                        found[alt].append((str(operands[0]), cut))

        read(page, page.obj.objgen)
        return found


def part(box, whole=POSTER):
    x, y, width, height = whole
    return tuple(round(v, 2) for v in (
        (box["l"] - x) / width, (box["b"] - y) / height,
        (box["r"] - x) / width, (box["t"] - y) / height,
    ))


@pytest.mark.parametrize("text", ["", "Poster session on Friday"])
async def test_a_small_part_of_a_larger_image_is_tagged_alone(tmp_path, text):
    source = page_with_images(tmp_path / "poster.pdf", place("Im0", *POSTER), text=text)
    output = await tagged(
        source, figure(0, LOGO), figure(1, CODE),
        alt_texts=[approved(0, "College logo"), approved(1, "Code to scan")],
    )
    assert images(output) == {
        "College logo": [("/Im0", part(LOGO))], "Code to scan": [("/Im0", part(CODE))],
    }


async def test_an_image_the_figure_mostly_covers_stays_whole(tmp_path):
    banner = (100, 120, 200, 100)
    source = page_with_images(tmp_path / "banner.pdf", place("Im0", *banner))
    box = {"l": 115, "b": 130, "r": 285, "t": 210}
    output = await tagged(source, figure(0, box), alt_texts=[approved(0, "Banner with a logo")])
    assert images(output) == {"Banner with a logo": [("/Im0", None)]}


async def test_photos_that_reach_under_each_other_keep_their_own_descriptions(tmp_path):
    # The upper photo continues below what shows of it, under the lower one.
    content = place("Im0", 100, 90, 200, 160, clip=(100, 180, 200, 70)) + b"\n" + place(
        "Im1", 100, 95, 200, 75,
    )
    upper = {"l": 100, "b": 180, "r": 300, "t": 250}
    lower = {"l": 100, "b": 95, "r": 300, "t": 170}
    output = await tagged(
        page_with_images(tmp_path / "photos.pdf", content), figure(0, upper), figure(1, lower),
        alt_texts=[approved(0, "Two speakers"), approved(1, "An audience")],
    )
    assert images(output) == {"Two speakers": [("/Im0", None)], "An audience": [("/Im1", None)]}


async def test_an_image_cropped_to_its_figure_stays_whole(tmp_path):
    # One sprite sheet, of which a tenth shows.
    content = place("Im0", 0, 0, 400, 300, clip=(60, 110, 60, 40))
    output = await tagged(
        page_with_images(tmp_path / "sprite.pdf", content), figure(0, LOGO),
        alt_texts=[approved(0, "College logo")],
    )
    assert images(output) == {"College logo": [("/Im0", None)]}


@pytest.mark.parametrize("in_form", [False, True])
async def test_a_logo_drawn_on_a_photo_does_not_carry_the_photo(tmp_path, in_form):
    shapes = b"q 1 0 0 rg 62 112 56 36 re f Q"
    source = page_with_images(
        tmp_path / "cover.pdf", place("Im0", *POSTER) + b"\n" + (b"/Fm0 Do" if in_form else shapes),
        form=shapes if in_form else None,
    )
    output = await tagged(source, figure(0, LOGO), alt_texts=[approved(0, "College logo")])
    assert images(output) == {"College logo": []}


@pytest.mark.parametrize("whole", [POSTER, (0, 0, 400, 300)])
async def test_thin_lines_over_a_picture_do_not_take_its_place(tmp_path, whole):
    # Strokes along two edges, such as a scanner leaves, span the figure.
    strokes = b"q 1 w 61 111 m 61 149 l S 61 149 m 119 149 l S Q"
    source = page_with_images(tmp_path / "scan.pdf", place("Im0", *whole) + b"\n" + strokes)
    output = await tagged(source, figure(0, LOGO), alt_texts=[approved(0, "College logo")])
    assert images(output) == {"College logo": [("/Im0", part(LOGO, whole))]}


async def test_a_small_image_on_a_larger_one_does_not_carry_it(tmp_path):
    content = place("Im0", *POSTER) + b"\n" + place("Im1", 60, 110, 60, 40)
    output = await tagged(
        page_with_images(tmp_path / "cover.pdf", content), figure(0, LOGO),
        alt_texts=[approved(0, "College logo")],
    )
    assert images(output) == {"College logo": [("/Im1", None)]}


async def test_a_part_with_a_small_image_on_it_still_gets_its_part(tmp_path):
    content = place("Im0", *POSTER) + b"\n" + place("Im1", 65, 115, 20, 20)
    output = await tagged(
        page_with_images(tmp_path / "poster.pdf", content), figure(0, LOGO),
        alt_texts=[approved(0, "College logo")],
    )
    assert images(output) == {"College logo": [("/Im0", part(LOGO)), ("/Im1", None)]}


@pytest.mark.parametrize("image,state", [
    ("soft mask", None),
    ("black mask", None),
    ("stencil", None),
    (None, {"/ca": 0.5}),
    (None, {"/BM": pikepdf.Name.Multiply}),
])
async def test_a_see_through_image_is_not_painted_twice(tmp_path, image, state):
    """Its description stays on the whole image, rather than being lost."""
    source = page_with_images(
        tmp_path / "poster.pdf", b"q /Gs0 gs " + place("Im0", *POSTER) + b" Q",
        image=image, state=state,
    )
    output = await tagged(source, figure(0, LOGO), alt_texts=[approved(0, "College logo")])
    assert images(output) == {"College logo": [("/Im0", None)]}


async def test_an_image_whose_soft_mask_hides_nothing_is_tagged_in_part(tmp_path):
    """A screenshot had a mask that is white all over. A line of it that text
    recognition missed could then never be spoken."""
    source = page_with_images(tmp_path / "poster.pdf", place("Im0", *POSTER), image="white mask")
    output = await tagged(source, figure(0, LOGO), alt_texts=[approved(0, "College logo")])
    assert images(output) == {"College logo": [("/Im0", part(LOGO))]}
    assert rendered(output) == rendered(source)


async def test_an_image_after_a_see_through_one_is_tagged_in_part(tmp_path):
    for end in (b" Q", b" /Gs1 gs"):
        source = page_with_images(
            tmp_path / "poster.pdf",
            b"q /Gs0 gs 1 0 0 rg 350 10 20 20 re f%s\n" % end + place("Im0", *POSTER)
            + (b"\nQ" if b"gs" in end else b""),
            state={"/ca": 0.5, "/BM": pikepdf.Name.Multiply},
        )
        output = await tagged(source, figure(0, LOGO), alt_texts=[approved(0, "College logo")])
        assert images(output) == {"College logo": [("/Im0", part(LOGO))]}


async def test_a_large_image_in_a_form_keeps_the_description(tmp_path):
    source = page_with_images(
        tmp_path / "poster.pdf", b"/Fm0 Do", form=place("Im0", *POSTER),
    )
    output = await tagged(source, figure(0, LOGO), alt_texts=[approved(0, "College logo")])
    assert images(output) == {"College logo": [("/Im0", None)]}


@pytest.mark.parametrize("decision", [[], [{"figure_index": 0, "status": "rejected", "text": "decorative"}]])
async def test_a_part_without_an_approved_description_gets_none(tmp_path, decision):
    source = page_with_images(tmp_path / "poster.pdf", place("Im0", *POSTER))
    output = await tagged(
        source, figure(0, LOGO), figure(1, CODE), alt_texts=[*decision, approved(1, "Code to scan")],
    )
    assert images(output)["Code to scan"] == [("/Im0", part(CODE))]
