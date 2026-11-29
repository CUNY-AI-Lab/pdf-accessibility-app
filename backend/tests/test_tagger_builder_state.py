import pikepdf
import pytest

from app.pipeline.tagger import StructTreeBuilder


def test_reading_order_scope_restores_nested_positions_and_preserves_page_order():
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        builder = StructTreeBuilder(pdf)
        builder.setup()
        with builder.at_reading_order(2):
            builder.add_paragraph(0, page.obj)
            with pytest.raises(ValueError, match="allocation failed"):
                with builder.at_reading_order(1):
                    builder.add_heading(1, 0, page.obj, "First")
                    raise ValueError("allocation failed")
            assert builder.reading_order == 2
            builder.add_paragraph(0, page.obj)
        assert builder.reading_order is None
        builder.order_page_kids(0)
        assert [str(kid.S) for kid in builder.doc_elem.K] == ["/H1", "/P", "/P"]
        assert builder.struct_elems_created == 3
        assert builder.headings == [{"level": 1, "text": "First", "page_index": 0}]
        headings = builder.headings
        headings.clear()
        assert len(builder.headings) == 1


def test_final_tree_indexes_each_emitted_note(tmp_path):
    path = tmp_path / "notes.pdf"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        builder = StructTreeBuilder(pdf)
        builder.setup()
        for _ in range(12):
            builder.add_note(0, page.obj)
        builder.finalize()
        pdf.save(path)
    with pikepdf.open(path) as pdf:
        root = pdf.Root.StructTreeRoot
        ids = pikepdf.NameTree(root.IDTree)
        for note in root.K[0].K:
            assert ids[str(note.ID)].objgen == note.objgen


def test_link_keeps_corrected_text_and_later_fragments(tmp_path):
    path = tmp_path / "corrected-link.pdf"
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        builder = StructTreeBuilder(pdf)
        builder.setup()
        first = builder.add_paragraph(0, page.obj)
        paragraph = builder.doc_elem.K[0]
        paragraph["/ActualText"] = pikepdf.String("Corrected sentence.")
        annotation = pdf.make_indirect(pikepdf.Dictionary(Subtype=pikepdf.Name.Link))
        page.Annots = [annotation]
        builder.put_mcid_in_link(page.obj, first, page.obj, annotation)
        second = builder.add_mcr_to_struct_elem(paragraph, 0, page.obj)
        builder.finalize()
        pdf.save(path)
    with pikepdf.open(path) as pdf:
        root = pdf.Root.StructTreeRoot
        paragraph = root.K[0].K[0]
        span, link = paragraph.K
        assert str(span.ActualText) == "Corrected sentence."
        assert [kid.MCID for kid in span.K] == [first, second]
        assert str(link.S) == "/Link"
        assert link.K.Obj.objgen == pdf.pages[0].Annots[0].objgen
        owners = pikepdf.NumberTree(root.ParentTree)[pdf.pages[0].StructParents]
        assert owners[first].objgen == owners[second].objgen == span.objgen
