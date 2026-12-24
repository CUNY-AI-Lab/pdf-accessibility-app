"""One tagged page of invented words: the corrected words are in invisible text, and drawn words they replace are artifacts."""
import sys

import pikepdf
from pikepdf import Array, Dictionary, Name, String

pdf = pikepdf.new()
pdf.add_blank_page(page_size=(612, 792))
page = pdf.pages[0]
page.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(
    Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding))))
root = pdf.make_indirect(Dictionary(Type=Name.StructTreeRoot))
content, parents = [], []


def element(kind, parent, **more):
    made = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name("/" + kind), P=parent, Pg=page.obj, K=Array(), **more))
    if parent is not root:
        parent.K.append(made)
    return made


def draw(owner, words, x, y, mode=3, actual=None):
    mark = f" /ActualText <FEFF{actual.encode('utf-16-be').hex()}>" if actual else ""
    content.append(f"/Span <</MCID {len(parents)}{mark}>> BDC BT {mode} Tr /F1 14 Tf {x} {y} Td ({words}) Tj ET EMC\n")
    owner.K.append(len(parents))
    parents.append(owner)


def drawn_only(words, x, y):
    content.append(f"/Artifact BMC BT 0 Tr /F1 14 Tf {x} {y} Td ({words}) Tj ET EMC\n")


document = element("Document", root)
root.K = document
line = element("P", document)
draw(line, "Layer one: ", 72, 740)
draw(line, "removal", 170, 740)
line = element("P", document)
draw(line, "Swapped two: ", 72, 710, mode=0)
drawn_only("buiIding", 170, 710)
draw(line, "building", 170, 710)
draw(line, " after", 240, 710, mode=0)
line = element("P", document)
draw(line, "Math three: ", 72, 680, mode=0)
drawn_only("x2 + y2", 170, 680)
draw(line, "x squared plus y squared", 170, 680)
draw(line, " after", 330, 680, mode=0)
line = element("P", document)
draw(line, "Silent four: ", 72, 650, mode=0)
drawn_only("xqzzy", 170, 650)
draw(line, " after", 240, 650, mode=0)

page.Contents = pdf.make_stream("".join(content).encode())
page.StructParents = 0
page.Tabs = Name.S
root.ParentTree = pdf.make_indirect(Dictionary(Nums=Array([0, pdf.make_indirect(Array(parents))])))
root.ParentTreeNextKey = 1
pdf.Root.StructTreeRoot = root
pdf.Root.MarkInfo = Dictionary(Marked=True)
pdf.Root.Lang = String("en-US")
pdf.Root.ViewerPreferences = Dictionary(DisplayDocTitle=True)
pdf.docinfo["/Title"] = "Text layer test"
pdf.save(sys.argv[1], static_id=True)
