"""One tagged page of invented words: /ActualText on each kind of element the app puts it on."""
import sys

import pikepdf
from pikepdf import Array, Dictionary, Name, String

pdf = pikepdf.new()
pdf.add_blank_page(page_size=(612, 792))
page = pdf.pages[0]
page.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(
    Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding))))
page.Resources.XObject = Dictionary(Im=pdf.make_stream(b"\x80", Type=Name.XObject, Subtype=Name.Image, Width=1, Height=1, ColorSpace=Name.DeviceGray, BitsPerComponent=8))
MODE = int(sys.argv[2])
root = pdf.make_indirect(Dictionary(Type=Name.StructTreeRoot))
content, parents = [], []


def element(kind, parent, **more):
    made = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name("/" + kind), P=parent, Pg=page.obj, K=Array(), **more))
    if parent is not root:
        parent.K.append(made)
    return made


def draw(owner, words, x, y, mode=None, actual=None):
    mark = f" /ActualText <FEFF{actual.encode('utf-16-be').hex()}>" if actual else ""
    content.append(f"/Span <</MCID {len(parents)}{mark}>> BDC BT {MODE if mode is None else mode} Tr /F1 14 Tf {x} {y} Td ({words}) Tj ET EMC\n")
    owner.K.append(len(parents))
    parents.append(owner)


document = element("Document", root)
root.K = document
heading = element("H1", document)
draw(heading, "Heading one: ", 72, 740)
draw(element("Span", heading, ActualText=String("holiday")), "ho1iday", 170, 740)
draw(element("H2", document, ActualText=String("Heading two: garden")), "Heading two: gardcn", 72, 710)
draw(element("P", document, ActualText=String("Paragraph three: kitchen")), "Paragraph three: kitchcn", 72, 680)
pieces = element("P", document)
draw(pieces, "Pieces four: ", 72, 650)
split = element("Span", pieces, ActualText=String("window"))
draw(split, "win", 170, 650)
draw(split, "clow", 191.1, 650)
draw(pieces, " after", 240, 650)
line = element("P", document)
faculty = element("P", document, ActualText=String("Picture ten: spotlight"))
content.append(f"/Span <</MCID {len(parents)}>> BDC q 150 0 0 16 72 467 cm /Im Do Q EMC\n")
faculty.K.append(len(parents))
parents.append(faculty)
both = element("P", document)
draw(both, "Both five: ", 72, 620)
draw(element("Span", both, ActualText=String("market")), "markct", 170, 620, actual="market")
gone = element("P", document)
draw(gone, "Silent six: ", 72, 590)
draw(element("Span", gone, ActualText=String("")), "xqzzy", 170, 590)
draw(gone, " after", 240, 590)
item = element("LI", element("L", document))
draw(element("Lbl", item), "1.", 72, 560)
draw(element("Span", element("LBody", item), ActualText=String("List seven: bridge")), "List seven: bridgc", 100, 560)
sums = element("P", document)
draw(sums, "Sum eleven: ", 72, 440, mode=0)
power = element("Span", sums, ActualText=String("x squared plus y squared"))
draw(power, "x2", 170, 440, mode=0)
draw(power, " + y2", 184.8, 440, mode=0)
draw(sums, " after", 230, 440, mode=0)
table = element("Table", document)
row = element("TR", table)
for n, words in enumerate(("Name", "Place")):
    draw(element("TH", row, A=Dictionary(O=Name.Table, Scope=Name.Column)), words, 72 + 150 * n, 530)
row = element("TR", table)
draw(element("TD", row, ActualText=String("Cell eight: river")), "Cell eight: rivcr", 72, 500)
draw(element("Span", element("TD", row), ActualText=String("Cell nine: forest")), "Cell nine: forcst", 222, 500)

page.Contents = pdf.make_stream("".join(content).encode())
page.StructParents = 0
page.Tabs = Name.S
root.ParentTree = pdf.make_indirect(Dictionary(Nums=Array([0, pdf.make_indirect(Array(parents))])))
root.ParentTreeNextKey = 1
pdf.Root.StructTreeRoot = root
pdf.Root.MarkInfo = Dictionary(Marked=True)
pdf.Root.Lang = String("en-US")
pdf.Root.ViewerPreferences = Dictionary(DisplayDocTitle=True)
pdf.docinfo["/Title"] = "ActualText shapes"
pdf.save(sys.argv[1], static_id=True)
