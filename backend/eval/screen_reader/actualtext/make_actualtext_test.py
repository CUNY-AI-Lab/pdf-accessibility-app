"""One tagged page with invented words, to hear whether a screen reader uses /ActualText."""
import sys

import pikepdf
from pikepdf import Array, Dictionary, Name, String

# Line label, words drawn, corrected words, where /ActualText is, text render mode (3 is invisible, as in a scan).
LINES = [
    ("Line one", "plain words", None, None, 0),
    ("Line two", "rcmoval", "removal", "element", 3),
    ("Line three", "schcdule", "schedule", "marked content", 3),
    ("Line four", "buiIding", "building", "element", 0),
    ("Line five", "wcather", "weather", "marked content", 0),
]

pdf = pikepdf.new()
pdf.add_blank_page(page_size=(612, 792))
page = pdf.pages[0]
page.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(
    Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding))))
root = pdf.make_indirect(Dictionary(Type=Name.StructTreeRoot))
document = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.Document, P=root, K=Array()))
root.K = document
content, parents = [], []
for n, (label, drawn, corrected, where, mode) in enumerate(LINES):
    y = 700 - 40 * n
    paragraph = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.P, P=document, Pg=page.obj, K=Array()))
    document.K.append(paragraph)
    word = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.Span, P=paragraph, Pg=page.obj, K=2 * n + 1))
    paragraph.K.append(2 * n)
    paragraph.K.append(word)
    parents += [paragraph, word]
    on_content = ""
    if where == "element":
        word.ActualText = String(corrected)
    elif where:
        on_content = f" /ActualText <FEFF{corrected.encode('utf-16-be').hex()}>"
    content.append(
        f"/P <</MCID {2 * n}>> BDC BT {mode} Tr /F1 14 Tf 72 {y} Td ({label}: ) Tj ET EMC\n"
        f"/Span <</MCID {2 * n + 1}{on_content}>> BDC BT {mode} Tr /F1 14 Tf 150 {y} Td ({drawn}) Tj ET EMC\n")
page.Contents = pdf.make_stream("".join(content).encode())
page.StructParents = 0
page.Tabs = Name.S
root.ParentTree = pdf.make_indirect(Dictionary(Nums=Array([0, pdf.make_indirect(Array(parents))])))
root.ParentTreeNextKey = 1
pdf.Root.StructTreeRoot = root
pdf.Root.MarkInfo = Dictionary(Marked=True)
pdf.Root.Lang = String("en-US")
pdf.Root.ViewerPreferences = Dictionary(DisplayDocTitle=True)
pdf.docinfo["/Title"] = "ActualText test"
pdf.save(sys.argv[1])
