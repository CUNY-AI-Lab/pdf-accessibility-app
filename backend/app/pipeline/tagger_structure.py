"""Build structure elements, MCIDs, annotations and the ParentTree.

The finished tree follows the PDF Association's Tagged PDF Best Practice
Guide (BPG) where it gives a rule a program can apply:

- /ActualText goes on a Span holding the content it replaces, never on a
  block, a table cell or a Formula (BPG 5.5.3, 4.3.2.2).
- A Figure, Formula or Table has a Layout attribute object with /Placement
  /Block and, when it lies on one page, the /BBox of its visible content in
  default user space (BPG 5.1.1, Table 1).
- A data table's leading header rows are a THead and the rest a TBody
  (BPG 4.2.6), an empty cell is a TD (BPG 4.2.6.2), and a table's /Summary
  is kept only when it says something not read elsewhere (BPG 5.4.2).
- The document title is an H1 only when it is the only H1; otherwise it is a
  Title role-mapped to P (BPG 4.2.2.2, 4.2.2.5). Heading levels start at H1
  and skip none (PDF/UA-1, 7.4.2), by renumbering, never by adding headings.
- Each heading and what follows it, up to the next heading of the same or a
  higher level, is a Sect, nested by level (WTPDF 8.2.5.5; BPG 4.1.1.3).
"""

import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pikepdf

from app.pipeline.tagger_geometry import _as_positive_int, _obj_key
from app.pipeline.tagger_layout_tables import BULLET, MARKER
from app.pipeline.tagger_link_labels import _infer_link_contents
from app.pipeline.tagger_normalization import _normalize_heading_hierarchy
from app.pipeline.tagger_tables import (
    _complete_table_grid_cells,
    _set_list_numbering_attr,
    _table_summary_text,
)
from app.services.pdf_objects import pdf_text

HEADING_ROLE = re.compile(r"/H([1-6])")
# The structure types whose Layout BBox is required (BPG 5.1.1, Table 1).
LAYOUT_BOX_ROLES = {"/Figure", "/Formula", "/Table"}


def _text_key(value: Any) -> str:
    """Text compared by its letters and digits alone."""
    return "".join(char for char in str(value or "").casefold() if char.isalnum())


def _union_box(first: dict[str, float] | None, second: dict[str, float]) -> dict[str, float]:
    if first is None:
        return dict(second)
    return {
        "l": min(first["l"], second["l"]), "b": min(first["b"], second["b"]),
        "r": max(first["r"], second["r"]), "t": max(first["t"], second["t"]),
    }


def _has_content(node: Any) -> bool:
    """Whether a structure element holds any marked content or object."""
    if isinstance(node, int):
        return True
    if isinstance(node, pikepdf.Array):
        return any(_has_content(kid) for kid in node)
    if isinstance(node, pikepdf.Dictionary):
        if node.get("/Type") in ("/MCR", "/OBJR"):
            return True
        return _has_content(node.get("/K"))
    return False


def _attribute_objects(node: pikepdf.Object) -> list[pikepdf.Dictionary]:
    attributes = node.get("/A")
    if isinstance(attributes, pikepdf.Array):
        return [item for item in attributes if isinstance(item, pikepdf.Dictionary)]
    return [attributes] if isinstance(attributes, pikepdf.Dictionary) else []


def _add_attribute_object(node: pikepdf.Object, attributes: pikepdf.Dictionary) -> None:
    """Give an element another attribute object, keeping those it has: /A
    becomes an array when it holds more than one (ISO 32000-1, 14.7.5)."""
    existing = node.get("/A")
    if existing is None:
        node["/A"] = attributes
    elif isinstance(existing, pikepdf.Array):
        node["/A"] = pikepdf.Array([attributes, *list(existing)])
    else:
        node["/A"] = pikepdf.Array([attributes, existing])


def _source_key(source_element: dict[str, Any]) -> Any:
    """The structure element an element's content goes to: its own, or, for
    text Docling continues on a later page, the one it continues
    (continued_ref, see structure)."""
    return source_element.get("continued_ref") or id(source_element)


class StructTreeBuilder:
    """Manages MCID allocation, StructElem creation, and ParentTree construction."""

    def __init__(
        self, pdf: pikepdf.Pdf, doc_lang: str = "en", document_title: str | None = None,
    ):
        self.pdf = pdf
        self.doc_lang = doc_lang.lower().strip()
        self.struct_tree_root = None
        self.doc_elem = None
        self._content_owner_mcid_counter: dict[tuple[Any, ...], int] = {}
        self._content_owner_entries: dict[
            tuple[Any, ...],
            dict[str, Any],
        ] = {}
        self._content_owner_order = 0
        self._struct_parents_counter = 0
        self._object_parent_entries: list[tuple[pikepdf.Object, pikepdf.Object]] = []
        # The Span child holding an element's content and its /ActualText
        # (see set_actual_text), by the element; and the /ActualText of an
        # element that gets its Span with its first content.
        self._replacement_spans: dict[tuple[int, int], pikepdf.Object] = {}
        self._pending_actual_text: dict[tuple[int, int], str] = {}
        # The page and box of each marked-content sequence's visible content,
        # in page user space, by its stream and MCID (see note_content_box).
        self._content_boxes: dict[tuple[Any, int], tuple[int, dict[str, float]]] = {}
        # Data tables' Table elements, by their structure-json element.
        self._table_structs: dict[int, pikepdf.Object] = {}
        # Headings that show the document's title (its metadata title, or
        # the structure step's title block).
        self._document_title_key = _text_key(document_title)
        self._title_headings: set[tuple[int, int]] = set()
        self._source_element_structs: dict[Any, pikepdf.Object] = {}
        self._author_heading_levels: dict[tuple[int, int], int] = {}
        self._headings: list[dict] = []
        self._heading_entries: dict[tuple[int, int], dict] = {}
        self._struct_elems_created = 0
        # The chosen reading-order position (see _page_reading_order) of the
        # element whose content is being tagged, and that of each element
        # added to /Document, so a page's elements can be put in reading
        # order (see order_page_kids).
        self.reading_order: float | None = None
        self._reading_order_of: dict[tuple[int, int], float] = {}
        self._link_structs: dict[tuple[int, int], pikepdf.Object] = {}
        self._list_cache: dict[str, tuple[pikepdf.Object, pikepdf.Object | None]] = {}
        self._note_counter = 0
        self._table_counter = 0
        self._fragmented_table_cache: dict[int, dict[tuple[int, int], pikepdf.Object]] = {}
        self._toc_cache: dict[str, pikepdf.Object] = {}

    @property
    def headings(self) -> list[dict]:
        """The heading entries recorded for bookmark planning."""
        return list(self._headings)

    @property
    def struct_elems_created(self) -> int:
        """Number of structure elements created by this builder."""
        return self._struct_elems_created

    @contextmanager
    def at_reading_order(self, position: float | None) -> Iterator[None]:
        """Scope the position used by nested structure allocations.

        A source element can allocate several children (table cells, list
        bodies or links). All inherit its position, including in Form
        XObjects; restore the caller's position even if allocation fails.
        """
        previous = self.reading_order
        self.reading_order = position
        try:
            yield
        finally:
            self.reading_order = previous

    def setup(self):
        """Create StructTreeRoot and Document element."""
        self.struct_tree_root = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructTreeRoot"),
            "/K": pikepdf.Array([]),
            "/ParentTree": self.pdf.make_indirect(pikepdf.Dictionary({
                "/Nums": pikepdf.Array([]),
            })),
        }))
        self.pdf.Root["/StructTreeRoot"] = self.struct_tree_root

        self.doc_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Document"),
            "/P": self.struct_tree_root,
            "/K": pikepdf.Array([]),
        }))
        self.struct_tree_root["/K"] = pikepdf.Array([self.doc_elem])

    def _content_owner_key(self, owner: pikepdf.Object) -> tuple[Any, ...]:
        key = _obj_key(owner)
        if key is not None:
            return ("obj", *key)
        return ("direct", id(owner))

    def _alloc_mcid(self, owner: pikepdf.Object) -> int:
        """Allocate a new MCID for one content stream owner."""
        owner_key = self._content_owner_key(owner)
        mcid = self._content_owner_mcid_counter.get(owner_key, 0)
        self._content_owner_mcid_counter[owner_key] = mcid + 1
        return mcid

    def _alloc_struct_parent_key(self) -> int:
        """Allocate a StructParent key for ParentTree entries."""
        key = self._struct_parents_counter
        self._struct_parents_counter += 1
        return key

    def _register_mcid(
        self,
        *,
        owner: pikepdf.Object,
        page_index: int,
        mcid: int,
        elem: pikepdf.Object | None,
    ) -> None:
        """Register an MCID-to-StructElem mapping for one page or form stream owner."""
        owner_key = self._content_owner_key(owner)
        entry = self._content_owner_entries.get(owner_key)
        if entry is None:
            entry = {
                "owner": owner,
                "page_index": page_index,
                "mcids": [],
                "order": self._content_owner_order,
            }
            self._content_owner_entries[owner_key] = entry
            self._content_owner_order += 1
        entry["mcids"].append((mcid, elem))

    def _make_mcr(
        self,
        mcid: int,
        page_ref: pikepdf.Object,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> pikepdf.Dictionary:
        """Create a Marked Content Reference (MCR) dictionary."""
        mcr = pikepdf.Dictionary({
            "/Type": pikepdf.Name("/MCR"),
            "/Pg": page_ref,
            "/MCID": mcid,
        })
        if stream_owner is not None and _obj_key(stream_owner) != _obj_key(page_ref):
            mcr["/Stm"] = stream_owner
        return mcr

    def _append_child(self, parent: pikepdf.Object, child: pikepdf.Object):
        """Append a child element to a parent's /K array."""
        if self.reading_order is not None:
            self._reading_order_of[child.objgen] = self.reading_order
        parent_k = parent.get("/K")
        if isinstance(parent_k, pikepdf.Array):
            parent_k.append(child)
        elif parent_k is not None:
            parent["/K"] = pikepdf.Array([parent_k, child])
        else:
            parent["/K"] = pikepdf.Array([child])

    def order_page_kids(self, start: int) -> None:
        """Put the elements added to /Document since position ``start`` (one
        page's) in reading order. The content stream draws them in whatever
        order its producer chose; the page vote selects their reading order. An
        element without a position keeps its place after the one before it.
        """
        kids = self.doc_elem.get("/K")
        if not isinstance(kids, pikepdf.Array):
            return
        def position(kid):
            order = self._reading_order_of.get(kid.objgen)
            if kid.get("/S") == "/L":
                items = list(kid.get("/K") or [])
                items.sort(key=lambda item: self._reading_order_of.get(item.objgen, -1))
                kid["/K"] = pikepdf.Array(items)
                positions = [position(item) for item in items]
                positions = [value for value in positions if value is not None]
                if positions:
                    order = min(positions)
            return order

        page_kids = [kids[i] for i in range(start, len(kids))]
        keys: list[float] = []
        for kid in page_kids:
            order = position(kid)
            keys.append(order if order is not None else (keys[-1] if keys else -1))
        ordered = [kid for _key, _i, kid in sorted(zip(keys, range(len(keys)), page_kids))]
        self.doc_elem["/K"] = pikepdf.Array([kids[i] for i in range(start)] + ordered)

    def _struct_elem_for_mcid(self, owner: pikepdf.Object, mcid: int) -> pikepdf.Object | None:
        owner_key = self._content_owner_key(owner)
        entry = self._content_owner_entries.get(owner_key)
        if not entry:
            return None
        for registered_mcid, elem in entry["mcids"]:
            if registered_mcid == mcid:
                return elem
        return None

    def remember_source_element(
        self,
        source_element: dict[str, Any],
        owner: pikepdf.Object,
        mcid: int,
    ) -> None:
        """Remember which StructElem represents a structure-json element."""
        elem = self._struct_elem_for_mcid(owner, mcid)
        if elem is not None:
            self._source_element_structs[_source_key(source_element)] = elem
            if source_element.get("author_heading_level"):
                self._author_heading_levels[elem.objgen] = int(source_element["author_heading_level"])

    def source_element_struct(self, source_element: dict[str, Any] | None) -> pikepdf.Object | None:
        if source_element is None:
            return None
        return self._source_element_structs.get(_source_key(source_element))

    def add_mcr_to_struct_elem(
        self,
        elem: pikepdf.Object,
        page_index: int,
        page_ref: pikepdf.Object,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        """Append another marked-content reference to an existing StructElem."""
        elem = self._replacement_spans.get(elem.objgen, elem)
        if (actual_text := self._pending_actual_text.pop(elem.objgen, None)) is not None:
            elem = self._wrap_in_actual_text_span(elem, actual_text)
        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)
        mcr = self._make_mcr(mcid, page_ref, stream_owner=stream_owner)
        kids = elem.get("/K")
        if isinstance(kids, pikepdf.Array):
            kids.append(mcr)
        elif kids is not None:
            elem["/K"] = pikepdf.Array([kids, mcr])
        else:
            elem["/K"] = mcr
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=elem)
        return mcid

    def move_fragment_to_list_label(
        self, body: pikepdf.Object, owner: pikepdf.Object, mcid: int
    ) -> None:
        """Read a recovered hanging marker before the body's fragments.

        Keep the existing LBody (and the Span holding its deliberate
        ActualText) intact; the label is a sibling, so a correction cannot
        swallow the marker.
        """
        item = body["/P"]
        label = next((kid for kid in item.K if kid.get("/S") == "/Lbl"), None)
        if label is None:
            label = self.pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.StructElem, S=pikepdf.Name.Lbl, P=item, K=pikepdf.Array([])
                )
            )
            item.K = pikepdf.Array([label, *list(item.K)])
            self._struct_elems_created += 1
        holder = self._replacement_spans.get(body.objgen, body)
        kids = holder.get("/K")
        kids = list(kids) if isinstance(kids, pikepdf.Array) else [kids]
        # The allocated fragment is always last, even when it is the first
        # fragment and the body held a single MCR rather than an array.
        label.K.append(kids.pop())
        holder.K = pikepdf.Array(kids)
        entry = self._content_owner_entries[self._content_owner_key(owner)]
        entry["mcids"] = [(key, label if key == mcid else elem) for key, elem in entry["mcids"]]

    def _wrap_in_actual_text_span(self, parent: pikepdf.Object, text: str) -> pikepdf.Object:
        """Move an element's content into a Span child that carries ``text``
        as its /ActualText; the element's later content goes to the Span too.

        The Tagged PDF Best Practice Guide (5.5.3) puts /ActualText only on
        Span elements (or Span marked content): on a paragraph, a heading or a
        table cell it replaces the element itself for some readers, and the
        semantics it should keep (5.5.3.2). The element keeps its role, and an
        annotation of a later Link stays outside the replaced text."""
        kids = parent.get("/K")
        kids = list(kids) if isinstance(kids, pikepdf.Array) else ([] if kids is None else [kids])
        span = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name.Span,
            "/P": parent, "/K": pikepdf.Array(kids), "/ActualText": pikepdf.String(text),
        }))
        for kid in kids:
            if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/StructElem":
                kid["/P"] = span
        for entry in self._content_owner_entries.values():
            entry["mcids"] = [(mcid, span if elem is not None and elem.objgen == parent.objgen else elem)
                              for mcid, elem in entry["mcids"]]
        if "/ActualText" in parent:
            del parent["/ActualText"]
        parent["/K"] = pikepdf.Array([span])
        self._replacement_spans[parent.objgen] = span
        self._struct_elems_created += 1
        return span

    def set_actual_text(self, elem: pikepdf.Object, text: str) -> None:
        """Give an element's whole content the replacement text ``text``, on
        a Span holding that content (see _wrap_in_actual_text_span)."""
        if elem.get("/S") == "/Span":
            elem["/ActualText"] = pikepdf.String(text)
        elif (span := self._replacement_spans.get(elem.objgen)) is not None:
            span["/ActualText"] = pikepdf.String(text)
        else:
            self._wrap_in_actual_text_span(elem, text)

    def set_pending_actual_text(self, elem: pikepdf.Object, text: str) -> None:
        """Like set_actual_text, for an element with no content yet: its Span
        is made with its first content, so an element left empty reads
        nothing."""
        if elem.get("/S") == "/Span":
            elem["/ActualText"] = pikepdf.String(text)
        else:
            self._pending_actual_text[elem.objgen] = text

    def table_struct(self, table_data: dict) -> pikepdf.Object | None:
        """The Table element of a data table (not of a layout table)."""
        return self._table_structs.get(id(table_data))

    def note_content_box(
        self, owner: pikepdf.Object, mcid: int, page_index: int, box: dict[str, float] | None,
    ) -> None:
        """Record that marked content ``mcid`` of a content stream paints
        inside ``box`` (page user space); finalize gives a Figure, Formula or
        Table the union of its content's boxes as its Layout /BBox."""
        if not box or not all(math.isfinite(box[side]) for side in "lbrt"):
            return
        key = (_obj_key(owner), mcid)
        known = self._content_boxes.get(key)
        self._content_boxes[key] = (page_index, _union_box(known[1] if known else None, box))

    def _add_struct_elem(
        self,
        struct_type: str,
        page_index: int,
        page_ref: pikepdf.Object,
        parent: pikepdf.Object | None = None,
        alt_text: str | None = None,
        lang: str | None = None,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        """Create a StructElem and return its MCID."""
        if parent is None:
            parent = self.doc_elem

        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)

        elem_dict = {
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name(f"/{struct_type}"),
            "/P": parent,
            "/K": self._make_mcr(mcid, page_ref, stream_owner=stream_owner),
        }
        if alt_text:
            elem_dict["/Alt"] = pikepdf.String(alt_text)
        if lang and lang.lower().strip() != self.doc_lang:
            elem_dict["/Lang"] = pikepdf.String(lang)

        elem = self.pdf.make_indirect(pikepdf.Dictionary(elem_dict))
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=elem)
        self._append_child(parent, elem)
        self._struct_elems_created += 1
        return mcid

    def add_heading(
        self, level: int, page_index: int, page_ref: pikepdf.Object,
        text: str, lang: str | None = None, stream_owner: pikepdf.Object | None = None,
        *, is_title: bool = False,
    ) -> int:
        """Add a heading. ``is_title`` marks the structure step's title block;
        a heading whose text is the document's title is one too."""
        level = max(1, min(6, level))
        mcid = self._add_struct_elem(
            f"H{level}",
            page_index,
            page_ref,
            lang=lang,
            stream_owner=stream_owner,
        )
        entry = {"level": level, "text": text, "page_index": page_index}
        self._headings.append(entry)
        heading = self.doc_elem.K[-1]
        self._heading_entries[heading.objgen] = entry
        if is_title or (self._document_title_key and _text_key(text) == self._document_title_key):
            self._title_headings.add(heading.objgen)
        return mcid

    def add_paragraph(
        self, page_index: int, page_ref: pikepdf.Object,
        lang: str | None = None,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem("P", page_index, page_ref, lang=lang, stream_owner=stream_owner)

    def add_figure(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        alt_text: str | None = None,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem(
            "Figure",
            page_index,
            page_ref,
            alt_text=alt_text,
            stream_owner=stream_owner,
        )

    def add_code(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        lang: str | None = None,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem("Code", page_index, page_ref, lang=lang, stream_owner=stream_owner)

    def add_formula(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        alt_text: str | None = None,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem(
            "Formula",
            page_index,
            page_ref,
            alt_text=alt_text,
            stream_owner=stream_owner,
        )

    def add_note(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)
        self._note_counter += 1
        note_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Note"),
            "/P": self.doc_elem,
            "/ID": pikepdf.String(f"note-{self._note_counter}"),
            "/K": self._make_mcr(mcid, page_ref, stream_owner=stream_owner),
        }))
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=note_elem)
        self._append_child(self.doc_elem, note_elem)
        self._struct_elems_created += 1
        return mcid

    def add_caption(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem(
            "Caption",
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )

    def add_reference(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem(
            "Reference",
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )

    def add_bib_entry(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        return self._add_struct_elem(
            "BibEntry",
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )

    def _get_or_create_toc(self, toc_group_ref: str | None) -> pikepdf.Object:
        if toc_group_ref and toc_group_ref in self._toc_cache:
            return self._toc_cache[toc_group_ref]

        toc_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/TOC"),
            "/P": self.doc_elem,
            "/K": pikepdf.Array([]),
        }))
        self._append_child(self.doc_elem, toc_elem)
        self._struct_elems_created += 1
        if toc_group_ref:
            self._toc_cache[toc_group_ref] = toc_elem
        return toc_elem

    def add_toc_caption(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        toc_group_ref: str | None,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        toc_elem = self._get_or_create_toc(toc_group_ref)
        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)
        caption_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Caption"),
            "/P": toc_elem,
            "/K": self._make_mcr(mcid, page_ref, stream_owner=stream_owner),
        }))
        toc_k = toc_elem.get("/K")
        if isinstance(toc_k, pikepdf.Array):
            toc_elem["/K"] = pikepdf.Array([caption_elem, *list(toc_k)])
        else:
            toc_elem["/K"] = pikepdf.Array([caption_elem])
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=caption_elem)
        self._struct_elems_created += 1
        return mcid

    def add_toc_item(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        toc_group_ref: str | None,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        toc_elem = self._get_or_create_toc(toc_group_ref)
        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)
        toci_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/TOCI"),
            "/P": toc_elem,
            "/K": self._make_mcr(mcid, page_ref, stream_owner=stream_owner),
        }))
        self._append_child(toc_elem, toci_elem)
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=toci_elem)
        self._struct_elems_created += 1
        return mcid

    def _ensure_fragmented_table(
        self,
        table_data: dict,
    ) -> dict[tuple[int, int], pikepdf.Object]:
        """Create a Table/TR/TH/TD skeleton for fragmented OCR cell MCRs."""
        table_key = id(table_data)
        cached = self._fragmented_table_cache.get(table_key)
        if cached is not None:
            return cached

        num_rows = _as_positive_int(table_data.get("num_rows", 0), default=0)
        num_cols = _as_positive_int(table_data.get("num_cols", 0), default=0)
        raw_cells = table_data.get("cells", [])
        cells = _complete_table_grid_cells(raw_cells, num_rows=num_rows, num_cols=num_cols)
        if not cells:
            self._fragmented_table_cache[table_key] = {}
            return {}

        if layout := table_data.get("_layout_table"):
            cell_structs = self._add_layout_table(cells, layout)
            self._fragmented_table_cache[table_key] = cell_structs
            return cell_structs

        self._table_counter += 1
        table_n = self._table_counter
        table_elem_dict: dict = {
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Table"),
            "/P": self.doc_elem,
            "/K": pikepdf.Array([]),
        }
        if table_data.get("lang"):
            table_elem_dict["/Lang"] = pikepdf.String(table_data["lang"])
        table_summary = _table_summary_text(table_data)
        if table_summary:
            table_elem_dict["/A"] = pikepdf.Dictionary({
                "/O": pikepdf.Name("/Table"),
                "/Summary": pikepdf.String(table_summary),
            })
        table_elem = self.pdf.make_indirect(pikepdf.Dictionary(table_elem_dict))
        self._append_child(self.doc_elem, table_elem)
        self._struct_elems_created += 1
        self._table_structs[table_key] = table_elem

        rows: dict[int, list[dict]] = {}
        for cell in cells:
            row_idx = _as_positive_int(cell.get("row", 0), default=0)
            rows.setdefault(row_idx, []).append(cell)

        cell_structs: dict[tuple[int, int], pikepdf.Object] = {}
        th_info: list[tuple[int, int, int, int, str, str, bool]] = []
        td_info: list[tuple[int, int, pikepdf.Object]] = []

        # A row fully covered by RowSpan still occupies a row in the grid.
        for row_idx in range(num_rows):
            row_elem = self.pdf.make_indirect(pikepdf.Dictionary({
                "/Type": pikepdf.Name("/StructElem"),
                "/S": pikepdf.Name("/TR"),
                "/P": table_elem,
                "/K": pikepdf.Array([]),
            }))
            table_elem["/K"].append(row_elem)
            self._struct_elems_created += 1

            for cell in sorted(rows.get(row_idx, []), key=lambda c: c.get("col", 0)):
                col_idx = _as_positive_int(cell.get("col", 0), default=0)
                cell_type = "TH" if any(cell.get(flag) for flag in ("is_header", "column_header", "row_header")) else "TD"
                cell_elem_dict: dict = {
                    "/Type": pikepdf.Name("/StructElem"),
                    "/S": pikepdf.Name(f"/{cell_type}"),
                    "/P": row_elem,
                    "/K": pikepdf.Array([]),
                }
                attrs = pikepdf.Dictionary({"/O": pikepdf.Name("/Table")})
                row_span = _as_positive_int(cell.get("row_span", 1), default=1)
                col_span = _as_positive_int(cell.get("col_span", 1), default=1)
                if row_span > 1:
                    attrs["/RowSpan"] = row_span
                if col_span > 1:
                    attrs["/ColSpan"] = col_span

                if cell_type == "TH":
                    scope = "/Column"
                    if bool(cell.get("row_header", False)):
                        scope = "/Row"
                    elif bool(cell.get("column_header", False)):
                        scope = "/Column"
                    elif col_idx == 0:
                        scope = "/Row"
                    if cell.get("author_scope") in {"Row", "Column", "Both"}:
                        scope = "/" + cell["author_scope"]
                    attrs["/Scope"] = pikepdf.Name(scope)
                    cell_id = f"t{table_n}-r{row_idx}-c{col_idx}"
                    cell_elem_dict["/ID"] = pikepdf.String(cell_id)
                    th_info.append((row_idx, col_idx, row_span, col_span, cell_id, scope,
                                    bool(cell.get("_projected_row_header"))))

                if len(attrs) > 1:
                    cell_elem_dict["/A"] = attrs

                cell_elem = self.pdf.make_indirect(pikepdf.Dictionary(cell_elem_dict))
                # A deliberate correction of the cell's text (the table
                # model's reading of a known OCR confusion, see table_model),
                # on a Span inside the cell (BPG 5.5.3.1, Example B).
                if actual_text := str(cell.get("actual_text") or "").strip():
                    self.set_pending_actual_text(cell_elem, actual_text)
                row_elem["/K"].append(cell_elem)
                cell_structs[(row_idx, col_idx)] = cell_elem
                self._struct_elems_created += 1

                if cell_type == "TD":
                    td_info.append((row_idx, col_idx, cell_elem))

        if th_info and td_info:
            for td_row, td_col, td_elem in td_info:
                header_ids: list[str] = []
                for th_row, th_col, th_rspan, th_cspan, th_id, scope, projected in th_info:
                    if projected:
                        next_group = min((r for r, _, _, _, _, _, p in th_info if p and r > th_row), default=num_rows)
                        if th_row < td_row < next_group:
                            header_ids.append(th_id)
                    elif scope in {"/Column", "/Both"} and th_col <= td_col < th_col + th_cspan and th_row + th_rspan <= td_row:
                        header_ids.append(th_id)
                    elif scope in {"/Row", "/Both"} and th_row <= td_row < th_row + th_rspan and th_col + th_cspan <= td_col:
                        # A repeated stub/value pair ends at the next stub
                        # on this row, rather than labelling every later pair.
                        next_stub = min(
                            (col for row, col, span, _, _, other_scope, _ in th_info
                             if other_scope in {"/Row", "/Both"}
                             and row <= td_row < row + span and col > th_col),
                            default=num_cols,
                        )
                        if td_col < next_stub:
                            header_ids.append(th_id)
                if header_ids:
                    td_attrs = td_elem.get("/A")
                    if td_attrs is None:
                        td_attrs = pikepdf.Dictionary({"/O": pikepdf.Name("/Table")})
                        td_elem["/A"] = td_attrs
                    td_attrs["/Headers"] = pikepdf.Array(
                        [pikepdf.String(h) for h in header_ids],
                    )

        self._fragmented_table_cache[table_key] = cell_structs
        return cell_structs

    def _add_layout_table(self, cells: list[dict], layout: dict) -> dict:
        """Keep cell ownership and MCID allocation, changing only the tags.

        Each original cell remains a content owner. Adjacent cells belonging
        to one list entry become spans in one paragraph, so label/title/page
        fragments are heard together. ParentTree points at those same owners.
        """
        def node(role, parent):
            elem = self.pdf.make_indirect(pikepdf.Dictionary({
                "/Type": pikepdf.Name("/StructElem"), "/S": pikepdf.Name(f"/{role}"),
                "/P": parent, "/K": pikepdf.Array([]),
            }))
            self._append_child(parent, elem)
            self._struct_elems_created += 1
            return elem

        container = node("Div", self.doc_elem)
        lookup = {(c["row"], c["col"]): c for c in cells}
        owners = {}
        for block in layout["blocks"]:
            parent = node("L", container) if block["role"] == "L" else container
            for group in block["groups"]:
                paragraph_parent = parent
                body_group = group
                if block["role"] == "L":
                    item = node("LI", parent)
                    first = lookup[tuple(group[0])]
                    text = str(first.get("text") or "").strip()
                    marker = MARKER.match(text)
                    _set_list_numbering_attr(parent, marker[1] if marker else text)
                    if len(group) > 1 and re.fullmatch(rf"{BULLET}|\d+(?:\.\d+)*|[A-Za-z]", text):
                        label = node("Lbl", item)
                        if actual_text := str(first.get("actual_text") or "").strip():
                            self.set_pending_actual_text(label, actual_text)
                        owners[tuple(group[0])] = label
                        body_group = group[1:]
                    paragraph_parent = node("LBody", item)
                paragraph = node("P", paragraph_parent)
                for key in body_group:
                    cell = lookup[tuple(key)]
                    owner = node("Span", paragraph) if len(body_group) > 1 else paragraph
                    if actual_text := str(cell.get("actual_text") or "").strip():
                        self.set_pending_actual_text(owner, actual_text)
                    owners[tuple(key)] = owner
        return owners

    def add_table_cell_fragment(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        table_data: dict,
        cell: dict,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> tuple[str, int] | None:
        """Append one fragmented OCR marked-content run to a table cell."""
        cell_structs = self._ensure_fragmented_table(table_data)
        row_idx = _as_positive_int(cell.get("row", 0), default=0)
        col_idx = _as_positive_int(cell.get("col", 0), default=0)
        cell_elem = cell_structs.get((row_idx, col_idx))
        if cell_elem is None:
            return None

        mcid = self.add_mcr_to_struct_elem(
            cell_elem,
            page_index,
            page_ref,
            stream_owner=stream_owner,
        )
        tag = str(cell_elem["/S"]).lstrip("/")
        return tag, mcid

    def add_list_item(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        list_group_ref: str | None,
        parent_list_group_ref: str | None = None,
        marker: Any = None,
        enumerated: bool = False,
        *,
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        """Add a single list item to a list group, creating the list on first use.

        List items sharing the same list_group_ref are grouped under a single
        /L StructElem. The list is created lazily on the first item and reused
        for subsequent items in the same group.

        For nested lists, parent_list_group_ref identifies the enclosing list
        group. The nested /L is attached as a child of the parent list's most
        recent /LI element, producing the PDF structure::

            /L (outer)
              /LI
                /LBody …
                /L (nested)      ← attached here
                  /LI
                    /LBody …
        """
        if list_group_ref and list_group_ref in self._list_cache:
            list_elem, _ = self._list_cache[list_group_ref]
        else:
            list_elem = self.pdf.make_indirect(pikepdf.Dictionary({
                "/Type": pikepdf.Name("/StructElem"),
                "/S": pikepdf.Name("/L"),
                "/K": pikepdf.Array([]),
            }))

            # Determine where to attach this /L element.
            # If it belongs to a nested list, place it inside the parent
            # list's most recent /LI; otherwise attach to the document root.
            attach_parent = self.doc_elem
            if parent_list_group_ref and parent_list_group_ref in self._list_cache:
                _, parent_last_li = self._list_cache[parent_list_group_ref]
                if parent_last_li is not None:
                    attach_parent = parent_last_li

            list_elem["/P"] = attach_parent
            self._append_child(attach_parent, list_elem)
            self._struct_elems_created += 1
            if list_group_ref:
                self._list_cache[list_group_ref] = (list_elem, None)
        _set_list_numbering_attr(list_elem, marker, enumerated=enumerated)

        li_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/LI"),
            "/P": list_elem,
            "/K": pikepdf.Array([]),
        }))
        self._append_child(list_elem, li_elem)
        self._struct_elems_created += 1

        # Track the most recent LI so nested lists can attach to it.
        if list_group_ref and list_group_ref in self._list_cache:
            self._list_cache[list_group_ref] = (
                self._list_cache[list_group_ref][0],
                li_elem,
            )

        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)
        lbody_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/LBody"),
            "/P": li_elem,
            "/K": self._make_mcr(mcid, page_ref, stream_owner=stream_owner),
        }))
        li_elem["/K"].append(lbody_elem)
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=lbody_elem)
        self._struct_elems_created += 1

        return mcid

    def add_link_annotation(
        self,
        page_ref: pikepdf.Object,
        annotation: pikepdf.Object,
        parent: pikepdf.Object | None = None,
    ) -> bool:
        """Attach a /Link StructElem to an existing link annotation via OBJR."""
        try:
            if annotation.get("/Subtype") != pikepdf.Name("/Link"):
                return False
            if not getattr(annotation, "is_indirect", False):
                return False
        except Exception:
            return False

        if annotation.objgen in self._link_structs:
            return True
        if parent is None:
            parent = self.doc_elem
        # ActualText replaces an element's whole subtree for a screen reader,
        # so give the replacement text and the interactive annotation separate children.
        if "/ActualText" in parent:
            self._wrap_in_actual_text_span(parent, str(parent.ActualText))
        annotation["/P"] = page_ref
        if not pdf_text(annotation.get("/Contents")).strip():
            annotation["/Contents"] = pikepdf.String(_infer_link_contents(annotation))

        link_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Link"),
            "/P": parent,
            "/Pg": page_ref,
            "/K": pikepdf.Dictionary({
                "/Type": pikepdf.Name("/OBJR"),
                "/Obj": annotation,
                "/Pg": page_ref,
            }),
        }))
        self._append_child(parent, link_elem)
        self._link_structs[annotation.objgen] = link_elem
        self._object_parent_entries.append((annotation, link_elem))
        self._struct_elems_created += 1
        return True

    def put_mcid_in_link(
        self, owner: pikepdf.Object, mcid: int,
        page_ref: pikepdf.Object, annotation: pikepdf.Object,
    ) -> None:
        """Move a just-allocated text fragment into its inline Link, keeping
        the Link at that fragment's position among the paragraph's children."""
        parent = self._struct_elem_for_mcid(owner, mcid)
        if parent is None:
            return
        if "/ActualText" in parent:
            if parent.get("/P") is not None and parent.get("/P").objgen in self._replacement_spans:
                parent = parent.P
            self.add_link_annotation(page_ref, annotation, parent=parent)
            return
        kids = parent.get("/K")
        kids = list(kids) if isinstance(kids, pikepdf.Array) else [kids]
        # The allocator just appended this MCR; earlier fragments stay put.
        mcr = kids.pop()
        parent["/K"] = pikepdf.Array(kids)
        self.add_link_annotation(page_ref, annotation, parent=parent)
        link = self._link_structs[annotation.objgen]
        link_kids = link.get("/K")
        link_kids = list(link_kids) if isinstance(link_kids, pikepdf.Array) else [link_kids]
        # Keep the OBJR once, after the Link's marked content.
        link["/K"] = pikepdf.Array([*link_kids[:-1], mcr, link_kids[-1]])
        entries = self._content_owner_entries[self._content_owner_key(owner)]["mcids"]
        for index, (registered_mcid, _elem) in enumerate(entries):
            if registered_mcid == mcid:
                entries[index] = (mcid, link)
                break

    def add_widget_annotation(self, page_ref: pikepdf.Object, annotation: pikepdf.Object, *, parent=None) -> bool:
        """Attach a /Form StructElem to a widget annotation via OBJR."""
        try:
            if annotation.get("/Subtype") != pikepdf.Name("/Widget"):
                return False
            if not getattr(annotation, "is_indirect", False):
                return False
        except Exception:
            return False

        annotation["/P"] = page_ref

        parent = self.doc_elem if parent is None else parent
        form_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Form"),
            "/P": parent,
            "/Pg": page_ref,
            "/K": pikepdf.Dictionary({
                "/Type": pikepdf.Name("/OBJR"),
                "/Obj": annotation,
                "/Pg": page_ref,
            }),
        }))
        self._append_child(parent, form_elem)
        self._object_parent_entries.append((annotation, form_elem))
        self._struct_elems_created += 1
        return True

    def add_generic_annotation(self, page_ref: pikepdf.Object, annotation: pikepdf.Object) -> bool:
        """Attach a generic /Annot StructElem to a non-link, non-widget annotation."""
        try:
            subtype = annotation.get("/Subtype")
            if subtype in (pikepdf.Name("/Link"), pikepdf.Name("/Widget"), pikepdf.Name("/PrinterMark")):
                return False
            if not getattr(annotation, "is_indirect", False):
                return False
        except Exception:
            return False

        annotation["/P"] = page_ref

        annot_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/Annot"),
            "/P": self.doc_elem,
            "/Pg": page_ref,
            "/K": pikepdf.Dictionary({
                "/Type": pikepdf.Name("/OBJR"),
                "/Obj": annotation,
                "/Pg": page_ref,
            }),
        }))
        self._append_child(self.doc_elem, annot_elem)
        self._object_parent_entries.append((annotation, annot_elem))
        self._struct_elems_created += 1
        return True

    def _tables(self) -> list[pikepdf.Object]:
        """The data tables in the tree; a table joined to the one it
        continues is left empty (see _finish_table_structure)."""
        return [
            table for table in self._table_structs.values()
            if table.get("/S") == "/Table" and isinstance(table.get("/K"), pikepdf.Array) and len(table.K)
        ]

    def _finish_table_cells(self) -> None:
        """An empty cell is a TD, never a TH (BPG 4.2.6.2). A header cell
        that got no content becomes a data cell, and no cell names it in
        /Headers any more."""
        for table in self._tables():
            cells = [cell for row in table.K if row.get("/S") == "/TR" for cell in row.K]
            dropped: set[str] = set()
            for cell in cells:
                if cell.get("/S") != "/TH" or _has_content(cell.get("/K")):
                    continue
                cell["/S"] = pikepdf.Name.TD
                if "/ID" in cell:
                    dropped.add(str(cell.ID))
                    del cell["/ID"]
                for attributes in _attribute_objects(cell):
                    if "/Scope" in attributes:
                        del attributes["/Scope"]
            for cell in cells:
                for attributes in _attribute_objects(cell):
                    headers = attributes.get("/Headers")
                    if dropped and isinstance(headers, pikepdf.Array):
                        kept = [header for header in headers if str(header) not in dropped]
                        if kept:
                            attributes["/Headers"] = pikepdf.Array(kept)
                        else:
                            del attributes["/Headers"]
                if isinstance(cell.get("/A"), pikepdf.Dictionary) and set(cell.A.keys()) <= {"/O"}:
                    del cell["/A"]

    def _finish_headings(self) -> None:
        """Number the headings that reached the tree, in final structure
        order, and decide the document title's tag.

        Layout headings with no owned content never reach the tree, so a
        discarded heading cannot leave a gap. The title stays an H1 only when
        it is the only H1 (BPG 4.2.2.4, Example D; 4.2.2.5); otherwise it
        becomes a Title role-mapped to P (Example C), and the other headings
        are numbered again without it, so the first is an H1 and none is
        skipped (PDF/UA-1, 7.4.2). Of a title shown several times, only one
        instance stays an H1 (4.2.2.2). The title is a heading that the
        structure step marked as the title block, or whose words are the
        document's title, and that is numbered H1."""
        emitted = []

        def visit(node):
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    visit(kid)
            elif isinstance(node, pikepdf.Dictionary):
                if match := HEADING_ROLE.fullmatch(str(node.get("/S"))):
                    emitted.append({"type": "heading", "level": int(match[1]), "node": node,
                                    "author_heading_level": self._author_heading_levels.get(node.objgen)})
                visit(node.get("/K"))

        visit(self.doc_elem)
        given = [heading["level"] for heading in emitted]
        _normalize_heading_hierarchy(emitted)
        # A heading below H1 that shows the title's words is a section
        # heading, whatever the metadata title is.
        titles = [
            heading for heading in emitted
            if heading["node"].objgen in self._title_headings and heading["level"] == 1
        ]
        first_levels = [heading for heading in emitted if heading["level"] == 1]
        headings = emitted
        title_ids = {id(heading) for heading in titles}
        # Of a title shown more than once, one instance may be the only H1.
        retagged = titles if any(id(h) not in title_ids for h in first_levels) else titles[1:]
        if retagged:
            retagged_ids = {id(heading) for heading in retagged}
            for heading, level in zip(emitted, given, strict=True):
                heading["level"] = level
            headings = [heading for heading in emitted if id(heading) not in retagged_ids]
            _normalize_heading_hierarchy(headings)
            for heading in retagged:
                heading["node"]["/S"] = pikepdf.Name("/Title")
                heading["level"] = 1
            role_map = self.struct_tree_root.get("/RoleMap")
            if not isinstance(role_map, pikepdf.Dictionary):
                role_map = pikepdf.Dictionary()
            role_map["/Title"] = pikepdf.Name.P
            self.struct_tree_root["/RoleMap"] = role_map
        for heading in headings:
            heading["node"]["/S"] = pikepdf.Name(f"/H{heading['level']}")
        # Bookmarks keep every heading, the title too, in tree order.
        self._headings = []
        for heading in emitted:
            entry = self._heading_entries.get(heading["node"].objgen)
            if entry is not None:
                entry["level"] = heading["level"]
                self._headings.append(entry)

    def _group_table_rows(self) -> None:
        """Put a data table's leading header rows in a THead and the other
        rows in a TBody (BPG 4.2.6, Example B). A header row
        has header cells only (or empty cells) and at least one heading its
        column. A header cell spanning into a later row ends the THead
        above its own row, so no cell crosses from one group to the other.
        No extractor or model step marks footer rows, so there is no TFoot."""
        def scope(cell) -> str | None:
            return next((str(a.Scope) for a in _attribute_objects(cell) if "/Scope" in a), None)

        def row_span(cell) -> int:
            return max(
                (int(a.RowSpan) for a in _attribute_objects(cell) if "/RowSpan" in a), default=1,
            )

        for table in self._tables():
            rows = list(table.K)
            if any(row.get("/S") != "/TR" for row in rows):
                continue
            header = 0
            for row in rows:
                cells = list(row.K)
                if any(c.get("/S") != "/TH" and _has_content(c.get("/K")) for c in cells) or not any(
                    c.get("/S") == "/TH" and scope(c) in {"/Column", "/Both"} for c in cells
                ):
                    break
                header += 1
            while header and any(
                index + row_span(cell) > header
                for index, row in enumerate(rows[:header])
                for cell in row.K
            ):
                header -= 1
            if not 0 < header < len(rows):
                continue
            groups = []
            for role, members in (("THead", rows[:header]), ("TBody", rows[header:])):
                group = self.pdf.make_indirect(pikepdf.Dictionary({
                    "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name(f"/{role}"),
                    "/P": table, "/K": pikepdf.Array(members),
                }))
                for row in members:
                    row["/P"] = group
                groups.append(group)
                self._struct_elems_created += 1
            table["/K"] = pikepdf.Array(groups)

    def _write_layout_attributes(self) -> None:
        """Give each Figure, Formula and Table a Layout attribute object:
        /Placement /Block, and the /BBox of its visible content (BPG 5.1.1,
        Table 1, where BBox is required for these types). A BBox is one
        rectangle in one page's user space, so an element whose content is
        on more than one page gets none. Other attribute objects, such as a
        Table's, are kept."""
        found = []

        def visit(node):
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    visit(kid)
            elif isinstance(node, pikepdf.Dictionary):
                if node.get("/S") in LAYOUT_BOX_ROLES and node.get("/Type") == "/StructElem":
                    found.append(node)
                visit(node.get("/K"))

        visit(self.doc_elem)

        def content_boxes(node, out: list[tuple[int, dict[str, float]]]) -> None:
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    content_boxes(kid, out)
            elif isinstance(node, pikepdf.Dictionary):
                if node.get("/Type") == "/MCR":
                    owner = node.get("/Stm") if node.get("/Stm") is not None else node.get("/Pg")
                    if (box := self._content_boxes.get((_obj_key(owner), int(node.MCID)))) is not None:
                        out.append(box)
                elif node.get("/Type") != "/OBJR":
                    content_boxes(node.get("/K"), out)

        for node in found:
            attributes = pikepdf.Dictionary({
                "/O": pikepdf.Name.Layout, "/Placement": pikepdf.Name.Block,
            })
            boxes: list[tuple[int, dict[str, float]]] = []
            content_boxes(node.get("/K"), boxes)
            if boxes and len({page for page, _ in boxes}) == 1:
                union = None
                for _, box in boxes:
                    union = _union_box(union, box)
                assert union is not None
                if union["r"] > union["l"] and union["t"] > union["b"]:
                    attributes["/BBox"] = pikepdf.Array([round(union[side], 2) for side in "lbrt"])
            _add_attribute_object(node, attributes)

    def _group_sections(self) -> None:
        """Group each heading and what follows it, up to the next heading of
        the same or a higher level, in a Sect, nested by level (WTPDF 1.0,
        8.2.5.5; BPG 4.1.1.3). What precedes the first heading stays in the
        Document. The order of the tree, read depth first, is unchanged."""
        kids = list(self.doc_elem.K)

        def heading_level(kid) -> int | None:
            if isinstance(kid, pikepdf.Dictionary) and (
                match := HEADING_ROLE.fullmatch(str(kid.get("/S")))
            ):
                return int(match[1])
            return None

        if not any(heading_level(kid) for kid in kids):
            return
        top: list[pikepdf.Object] = []
        open_sections: list[tuple[int, pikepdf.Object]] = []
        for kid in kids:
            if level := heading_level(kid):
                while open_sections and open_sections[-1][0] >= level:
                    open_sections.pop()
                parent = open_sections[-1][1] if open_sections else self.doc_elem
                section = self.pdf.make_indirect(pikepdf.Dictionary({
                    "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name.Sect,
                    "/P": parent, "/K": pikepdf.Array([]),
                }))
                if open_sections:
                    parent.K.append(section)
                else:
                    top.append(section)
                open_sections.append((level, section))
                self._struct_elems_created += 1
            if open_sections:
                section = open_sections[-1][1]
                if isinstance(kid, pikepdf.Dictionary) and "/P" in kid:
                    kid["/P"] = section
                section.K.append(kid)
            else:
                top.append(kid)
        self.doc_elem["/K"] = pikepdf.Array(top)

    def finalize(self):
        """Finish the tree (see the module docstring), then build the IDTree,
        the ParentTree NumberTree and set StructParents on content owners.
        Every step below only regroups or retypes elements: each marked
        content reference and each annotation keeps the element it belongs
        to, so the ParentTree and the IDTree stay as the content was tagged."""
        self._finish_table_cells()
        self._finish_headings()
        self._group_table_rows()
        self._write_layout_attributes()
        self._group_sections()

        id_tree = pikepdf.NameTree.new(self.pdf)

        def visit(node):
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    visit(kid)
            elif isinstance(node, pikepdf.Dictionary):
                if node.get("/S") is not None and "/ID" in node and node.get("/Type") == "/StructElem":
                    id_tree[str(node.ID)] = node
                visit(node.get("/K"))

        visit(self.doc_elem)
        if len(id_tree):
            self.struct_tree_root["/IDTree"] = id_tree.obj
        parent_tree_nums = pikepdf.Array([])

        owner_entries = sorted(
            self._content_owner_entries.values(),
            key=lambda entry: (int(entry["page_index"]), int(entry["order"])),
        )
        for entry in owner_entries:
            owner = entry["owner"]
            struct_parents_idx = self._alloc_struct_parent_key()
            owner["/StructParents"] = struct_parents_idx

            mcid_entries = entry["mcids"]
            elem_array = pikepdf.Array([])
            for _mcid, elem in sorted(mcid_entries, key=lambda x: x[0]):
                elem_array.append(elem)

            parent_tree_nums.append(struct_parents_idx)
            parent_tree_nums.append(self.pdf.make_indirect(elem_array))

        for annotation, elem in self._object_parent_entries:
            struct_parent_key = self._alloc_struct_parent_key()
            annotation["/StructParent"] = struct_parent_key
            parent_tree_nums.append(struct_parent_key)
            parent_tree_nums.append(elem)

        parent_tree = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Nums": parent_tree_nums,
        }))
        self.struct_tree_root["/ParentTree"] = parent_tree
        self.struct_tree_root["/ParentTreeNextKey"] = self._struct_parents_counter
