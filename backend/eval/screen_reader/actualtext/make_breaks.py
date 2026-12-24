"""One page of invented words: a paragraph whose correction has line breaks, and one without."""
import sys
import pikepdf
from pikepdf import Array, Dictionary, Name, String
out, apart = sys.argv[1], {"breaks": "\n", "spaces": " "}[sys.argv[2]]
pdf = pikepdf.new(); pdf.add_blank_page(page_size=(612, 792)); page = pdf.pages[0]
page.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding))))
root = pdf.make_indirect(Dictionary(Type=Name.StructTreeRoot)); content, parents = [], []
def element(kind, parent, **more):
    made = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name("/" + kind), P=parent, Pg=page.obj, K=Array(), **more))
    if parent is not root: parent.K.append(made)
    return made
def draw(owner, lines, y, mode=3):
    shown = " ".join(f"1 0 0 1 72 {y - 24 * n} Tm ({line}) Tj" for n, line in enumerate(lines))
    content.append(f"/P <</MCID {len(parents)}>> BDC BT {mode} Tr /F1 14 Tf {shown} ET EMC\n")
    owner.K.append(len(parents)); parents.append(owner)
document = element("Document", root); root.K = document
draw(element("H1", document), ["Harbour notes"], 740)
right = ["Call the harbour office", "Bring the blue forms", "Pay the boat crew", "Order more rope"]
wrong = ["Cal1 the harbour offlce", "Bring the b1ue forms", "Pay the boat crevv", "0rder more rope"]
draw(element("P", document, ActualText=String(apart.join(right))), wrong, 700)
draw(element("P", document), ["The last delivery came by boat."], 560)
page.Contents = pdf.make_stream("".join(content).encode()); page.StructParents = 0; page.Tabs = Name.S
root.ParentTree = pdf.make_indirect(Dictionary(Nums=Array([0, pdf.make_indirect(Array(parents))]))); root.ParentTreeNextKey = 1
pdf.Root.StructTreeRoot = root; pdf.Root.MarkInfo = Dictionary(Marked=True); pdf.Root.Lang = String("en-US")
pdf.Root.ViewerPreferences = Dictionary(DisplayDocTitle=True); pdf.docinfo["/Title"] = "Harbour notes"
pdf.save(out, static_id=True)
