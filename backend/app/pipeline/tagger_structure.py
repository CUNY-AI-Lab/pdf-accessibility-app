"""Build structure elements, MCIDs, annotations and the ParentTree."""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from itertools import takewhile
from typing import Any

import pikepdf

from app.pipeline.tagger_geometry import _as_positive_int, _obj_key
from app.pipeline.tagger_layout_tables import BULLET, MARKER
from app.pipeline.tagger_link_labels import _infer_link_contents
from app.pipeline.tagger_normalization import _normalize_heading_hierarchy
from app.pipeline.tagger_table_structure import (
    GO_IN_LIST_ITEMS,
    associate_columns,
    join_cut_row,
    say_how_many_rows,
)
from app.pipeline.tagger_tables import (
    _complete_table_grid_cells,
    _set_list_numbering_attr,
    _table_summary_text,
)
from app.services.pdf_objects import link_destination, pdf_text

# What a link can be in, inside an element or a table cell.
INSIDE_TEXT = frozenset({"/Span", "/P", "/L", "/LI", "/LBody", "/Lbl"})


def _passage_attributes(passage: tuple[int, str, str | None]) -> dict[str, str]:
    """A passage's Span attributes: its language, and the words spoken for it
    (ISO 32000-1, 14.9.2 and 14.9.4)."""
    _, lang, spoken = passage
    return {**({"/Lang": lang} if lang else {}), **({"/ActualText": spoken} if spoken else {})}


def _source_key(source_element: dict[str, Any]) -> Any:
    """The structure element an element's content goes to: its own, or, for
    text Docling continues on a later page, the one it continues
    (continued_ref, see structure)."""
    return source_element.get("continued_ref") or id(source_element)


def _tag_name(node: pikepdf.Object) -> str | None:
    return str(node.get("/S")) if isinstance(node, pikepdf.Dictionary) and "/S" in node else None


def _last_open(node: pikepdf.Object) -> pikepdf.Object:
    """The list item or paragraph that ends a list, inside any lists in it."""
    while len(node.K) and _tag_name(node.K[-1]) in {"/L", "/LI", "/LBody", "/P"}:
        node = node.K[-1]
    return node


def _is_list(node: pikepdf.Object) -> bool:
    return _tag_name(node) == "/L"


def _goes_on_as_table(above: pikepdf.Object, below: pikepdf.Object, said: bool) -> bool:
    """Whether the tables that end and begin the two halves of a cell cut by a
    page break are one: they have the same columns, and the second none of its
    own column headers, unless it was ``said`` to go on."""
    if not all(isinstance(node, pikepdf.Dictionary) and node.get("/S") == "/Table" for node in (above, below)):
        return False

    def first_row(table: pikepdf.Object) -> list[pikepdf.Dictionary]:
        return [cell.get("/A") or pikepdf.Dictionary() for cell in table.K[0].K] if len(table.K) else []

    columns, more = (sum(int(cell.get("/ColSpan", 1)) for cell in first_row(table)) for table in (above, below))
    return columns == more and (said or not any(cell.get("/Scope") == "/Column" for cell in first_row(below)))


def group_lists_in_order(elements: list[dict], decorative_figures: set[int]) -> None:
    """Make each list, and each table of contents, the entries that follow one
    another in ``elements``, which are in the order decided for them. The
    layout step's groups were made before that: one holding entries from both
    sides of a heading would be read whole, before or after it.

    An entry's ``list_level`` says how deep its list is, 1 being outermost. A
    list deeper than the entry before it is inside that entry's list. Its
    ``begins_list`` says whether a new list begins with it rather than going on,
    and is set here to what was done. Without one, two of the layout step's
    groups on a page are two lists; over a page break they are one, because the
    layout step takes each page by itself. Entries without a level go by those
    groups alone. A paragraph, picture or formula
    with a ``list_level`` goes on the last item of the open list that deep,
    which stays open, and is marked ``in_list_item_of`` that list.

    The entries of a table of contents have levels too: ``toc_inside`` names
    the contents inside the whole one that an entry is in, outermost first."""
    count = 0
    # The lists open at this point, outermost first: how deep it is, the layout
    # step's groups that are in it, and the one it is given here. A group whose
    # first entry goes on in a list is in that list whole.
    lists: list[tuple[int, set[Any], str]] = []
    # The contents open at this point: the layout step's group, and ours.
    contents: tuple[Any, str] | None = None
    # How deep the contents open at this point are, and what the inner ones are called.
    inside: list[tuple[int, str]] = []
    # The page each list's layout group is on.
    pages: dict[str, Any] = {}
    for elem in elements:
        kind = elem.get("type")
        if kind == "artifact" or (
            kind == "figure" and elem.get("figure_index") in decorative_figures
        ):
            continue
        if kind in {"toc_caption", "toc_item", "toc_item_table"}:
            lists, group = [], elem.get("toc_group_ref")
            if contents is None or kind == "toc_caption" or (
                group is not None and contents[0] is not None and group != contents[0]
            ):
                count += 1
                contents, inside = (group, f"contents-{count}"), []
            elem["toc_group_ref"] = contents[1]
            if kind == "toc_item":
                level = elem.get("list_level") or 1
                while len(inside) > 1 and inside[-1][0] > level:
                    inside.pop()
                if not inside or inside[-1][0] > level:
                    inside = [(level, contents[1])]
                elif inside[-1][0] < level:
                    count += 1
                    inside.append((level, f"contents-{count}"))
                elem["toc_inside"] = [name for _, name in inside[1:]]
            continue
        contents = None
        elem.pop("in_list_item_of", None)
        if kind != "list_item":
            level = elem.get("list_level")
            if kind in GO_IN_LIST_ITEMS and any(depth == level for depth, _, _ in lists):
                while lists[-1][0] > level:
                    lists.pop()
                elem["in_list_item_of"] = lists[-1][2]
                continue
            lists = []
            continue
        group, around = elem.get("list_group_ref"), elem.get("parent_list_group_ref")
        if (level := elem.get("list_level")) is not None:
            open_before, page = len(lists), elem.get("page")
            while lists and lists[-1][0] > level:
                lists.pop()
            if lists and lists[-1][0] == level:
                _, held, name = lists[-1]
                other = group is not None and group not in held
                begins = False if elem.get("continuation") else elem.get("begins_list")
                if begins is None:
                    begins = other and bool(held) and page == pages[name] and (
                        len(lists) == open_before == 1
                    )
                if begins:
                    lists.pop()
                elif other:
                    held.add(group)
                    pages[name] = page
            elem["begins_list"] = not lists or lists[-1][0] < level
            if elem["begins_list"]:
                count += 1
                lists.append((level, {group} - {None}, f"list-{count}"))
                pages[lists[-1][2]] = page
            elem["list_group_ref"] = lists[-1][2]
            elem["parent_list_group_ref"] = lists[-2][2] if len(lists) > 1 else None
            continue
        holding = {ref: depth for depth, (_, held, _) in enumerate(lists) for ref in held}
        if group in holding:
            del lists[holding[group] + 1:]
        elif not lists or (group is not None and lists[-1][1]):
            # A new list: inside an open one, or after the last.
            del lists[holding[around] + 1 if around in holding else 0:]
            count += 1
            lists.append((len(lists) + 1, {group} - {None}, f"list-{count}"))
        elif group is not None:
            # Begun by an entry the layout step had in no list.
            lists[-1][1].add(group)
        elem["list_group_ref"] = lists[-1][2]
        elem["parent_list_group_ref"] = lists[-2][2] if len(lists) > 1 else None


class StructTreeBuilder:
    """Manages MCID allocation, StructElem creation, and ParentTree construction."""

    def __init__(self, pdf: pikepdf.Pdf, doc_lang: str = "en"):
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
        # The bodies of each list's items, by where each is read: those of this
        # page, after the last one of the pages before it.
        self._bodies: dict[str, list[tuple[float, pikepdf.Object]]] = {}
        # What the block being added now goes in, if not the document: a table
        # cell, or the item it goes on in a list (see group_lists_in_order).
        # That is found once the page's items are all made.
        self.within: pikepdf.Object | None = None
        self.in_item_of: str | None = None
        self._blocks_of_items: list[tuple[pikepdf.Object, str]] = []
        self._struct_parents_counter = 0
        self._object_parent_entries: list[tuple[pikepdf.Object, pikepdf.Object]] = []
        self._replacement_spans = {}
        # The element each of those spans speaks for.
        self._replaced_by_span: dict[tuple[int, int], pikepdf.Object] = {}
        # Spans inside an element, by the element and what each is for.
        self._inside: dict[tuple[Any, ...], pikepdf.Object] = {}
        # The tables inside a cell whose first row is the rest of a cut one.
        self._begin_with_cut_row: set[tuple[int, int]] = set()
        # The parts of an element that its file draws in another order than it
        # is read, by where each comes (see _number_parts), and of the fields
        # that come among them.
        self._parts: dict[tuple[int, int], tuple[pikepdf.Object, dict[tuple, tuple[int, ...]]]] = {}
        self._field_parts: dict[tuple[int, int], tuple[int, ...]] = {}
        # Links that are the rest of another, by which.
        self.rest_of_link: dict[tuple[int, int], tuple[int, int]] = {}
        # Links that cover the whole element they are in.
        self.whole_links: set[tuple[int, int]] = set()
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
        self._list_cache: dict[str, pikepdf.Object] = {}
        self._note_counter = 0
        self._table_counter = 0
        self._fragmented_table_cache: dict[int, dict[tuple[int, int], pikepdf.Object]] = {}
        self._toc_cache: dict[str, pikepdf.Object] = {}
        # Lists and contents that this page added entries to, and how many
        # they had before; and the lists it began inside another, by that one.
        self._added_to: dict[tuple[int, int], tuple[pikepdf.Object, int]] = {}
        self._begun_inside: list[tuple[pikepdf.Object, str]] = []

    @property
    def headings(self) -> list[dict]:
        """The heading entries recorded for bookmark planning."""
        return list(self._headings)

    def name_headings(self, owners: dict[tuple[int, int], str]) -> None:
        """Give each heading a key that stays its own when its words change:
        what it is, or is in, among the ``owners``, and which one of that's
        headings it is."""
        nodes = {id(entry): objgen for objgen, entry in self._heading_entries.items()}
        found: Counter[str] = Counter()
        for entry in self._headings:
            node = self.pdf.get_object(nodes[id(entry)])
            while isinstance(node, pikepdf.Dictionary) and node.objgen not in owners:
                node = node.get("/P")
            if isinstance(node, pikepdf.Dictionary):
                owner = owners[node.objgen]
                entry["heading"] = f"{owner}.{found[owner]}"
                found[owner] += 1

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
        if child.get("/S") in ("/LI", "/TOCI") or child.get("/S") == parent.get("/S") in ("/L", "/TOC"):
            before = len(parent_k) if isinstance(parent_k, pikepdf.Array) else 0
            self._added_to.setdefault(parent.objgen, (parent, before))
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
        A list or contents keeps the entries it had from earlier pages first.
        """
        self._put_parts_in_order()
        self._put_lists_inside()

        def position(kid):
            if (added := self._added_to.get(kid.objgen)) is None:
                return self._reading_order_of.get(kid.objgen)
            positions = [position(entry) for entry in list(added[0].K)[added[1]:]]
            return min((value for value in positions if value is not None), default=None)

        for parent, before in self._added_to.values():
            entries = list(parent.K)
            places = [-1 if (place := position(kid)) is None else place for kid in entries[before:]]
            parent.K = pikepdf.Array(entries[:before] + [
                kid for _, _, kid in sorted(zip(places, range(len(places)), entries[before:], strict=True))
            ])
        self._put_blocks_in_items(position)
        kids = self.doc_elem.get("/K")
        if not isinstance(kids, pikepdf.Array):
            return
        page_kids = [kids[i] for i in range(start, len(kids))]
        keys: list[float] = []
        for kid in page_kids:
            order = position(kid)
            keys.append(order if order is not None else (keys[-1] if keys else -1))
        ordered = [kid for _key, _i, kid in sorted(zip(keys, range(len(keys)), page_kids))]
        self.doc_elem["/K"] = pikepdf.Array([kids[i] for i in range(start)] + ordered)
        self._added_to = {}
        # Each page counts from the start.
        self._reading_order_of = {}

    def note_part(
        self, owner: pikepdf.Object, mcid: int, part: tuple[int, ...], elem: pikepdf.Object | None = None
    ) -> None:
        """Note where an element's just-allocated text fragment comes in it.
        Without ``elem``, that is the tag the fragment is in now."""
        elem = elem if elem is not None else self._struct_elem_for_mcid(owner, mcid)
        if elem is not None:
            self._parts.setdefault(elem.objgen, (elem, {}))[1][_obj_key(owner), mcid] = part

    def _put_parts_in_order(self) -> None:
        """Sort the noted parts of each element, and of the links, passages and
        items inside it. Whatever has no place of its own stays after what it
        followed, and what an earlier page has stays first."""

        def sort(node: pikepdf.Object, parts: dict[tuple, tuple[int, ...]]) -> tuple[int, ...] | None:
            kids = node.get("/K")
            last: tuple[int, ...] = (-1, -1)
            places: list[tuple[tuple[int, ...] | None, tuple[int, ...], pikepdf.Object]] = []
            for kid in kids if isinstance(kids, pikepdf.Array) else [kids]:
                at = None
                if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/MCR":
                    at = parts.get((_obj_key(kid.get("/Stm") or kid.Pg), int(kid.MCID)))
                elif isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/StructElem":
                    at = self._field_parts.get(kid.objgen) or sort(kid, parts)
                places.append((at, last := at or last, kid))
            known = [at for at, _, _ in places if at is not None]
            if known and isinstance(kids, pikepdf.Array):
                node["/K"] = pikepdf.Array([kid for _, _, kid in sorted(places, key=lambda place: place[1])])
            return min(known, default=None)

        for elem, parts in self._parts.values():
            sort(elem, parts)
        self._parts = {}
        self._field_parts = {}

    def _put_lists_inside(self) -> None:
        """Move each list that the page drew before the one around it."""
        for inner, outer in self._begun_inside:
            around = self._list_cache.get(outer)
            if around is None or inner.P.objgen == around.objgen:
                continue
            inner.P.K = pikepdf.Array([kid for kid in inner.P.K if kid.objgen != inner.objgen])
            self._append_child(around, inner)
            inner.P = around
        self._begun_inside = []

    def _put_blocks_in_items(self, position: Callable[[pikepdf.Object], float | None]) -> None:
        """Move each block that goes on an item of a list into the last item
        read before it, whatever order the page draws them in, after the item's
        own words and any list inside it that is read first."""

        def place(node: pikepdf.Object) -> float:
            return -1 if (at := position(node)) is None else at

        def move(node: pikepdf.Object, into: pikepdf.Object) -> None:
            node.P.K = pikepdf.Array([kid for kid in node.P.K if kid.objgen != node.objgen])
            kids = into.K if isinstance(into.K, pikepdf.Array) else [into.K]
            into.K = pikepdf.Array([*kids, node])
            node.P = into

        for block, name in sorted(self._blocks_of_items, key=lambda held: place(held[0])):
            before = [held for held in self._bodies.get(name, []) if held[0] < place(block)]
            if not before:
                continue
            _, body = max(before, key=lambda held: held[0])
            # Words given for the item are only its own.
            self._set_replacement_apart(body)
            entries = list(body.P.P.K)
            after = entries[[entry.objgen for entry in entries].index(body.P.objgen) + 1:]
            for inner in takewhile(lambda entry: _is_list(entry) and place(entry) < place(block), after):
                move(inner, body)
            move(block, body)
        self._blocks_of_items = []
        self._bodies = {
            name: [(-1, max(bodies, key=lambda held: held[0])[1])] for name, bodies in self._bodies.items()
        }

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

        Keep the existing LBody (and its deliberate ActualText) intact; the
        label is a sibling, so a correction cannot swallow the marker.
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
        kids = body.get("/K")
        kids = list(kids) if isinstance(kids, pikepdf.Array) else [kids]
        # The allocated fragment is always last, even when it is the first
        # fragment and the body held a single MCR rather than an array.
        label.K.append(kids.pop())
        body.K = pikepdf.Array(kids)
        entry = self._content_owner_entries[self._content_owner_key(owner)]
        entry["mcids"] = [(key, label if key == mcid else elem) for key, elem in entry["mcids"]]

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
            parent = self.doc_elem if self.within is None else self.within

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
        if self.in_item_of and parent.objgen == self.doc_elem.objgen:
            self._blocks_of_items.append((elem, self.in_item_of))
        self._struct_elems_created += 1
        return mcid

    def add_heading(
        self, level: int, page_index: int, page_ref: pikepdf.Object,
        text: str, lang: str | None = None, stream_owner: pikepdf.Object | None = None,
    ) -> int:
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
        self._heading_entries[self.doc_elem.K[-1].objgen] = entry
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

    def _get_or_create_toc(
        self, toc_group_ref: str | None, parent: pikepdf.Object | None = None
    ) -> pikepdf.Object:
        """The contents of that name, begun in the document or in ``parent``."""
        if toc_group_ref and toc_group_ref in self._toc_cache:
            return self._toc_cache[toc_group_ref]

        parent = self.doc_elem if parent is None else parent
        toc_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/TOC"),
            "/P": parent,
            "/K": pikepdf.Array([]),
        }))
        self._append_child(parent, toc_elem)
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
        if (added := self._added_to.get(toc_elem.objgen)) is not None:
            self._added_to[toc_elem.objgen] = (toc_elem, added[1] + 1)
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=caption_elem)
        self._struct_elems_created += 1
        return mcid

    def add_toc_item(
        self,
        page_index: int,
        page_ref: pikepdf.Object,
        toc_group_ref: str | None,
        *,
        inside: Iterable[str] = (),
        stream_owner: pikepdf.Object | None = None,
    ) -> int:
        toc_elem = self._get_or_create_toc(toc_group_ref)
        for name in inside:
            toc_elem = self._get_or_create_toc(name, toc_elem)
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
        parent: pikepdf.Object | None = None,
    ) -> dict[tuple[int, int], pikepdf.Object]:
        """Create a Table/TR/TH/TD skeleton for fragmented OCR cell MCRs, in
        the document or, for a table printed inside a cell, in ``parent``."""
        parent = self.doc_elem if parent is None else parent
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
            "/P": parent,
            "/K": pikepdf.Array([]),
        }
        if table_data.get("lang"):
            table_elem_dict["/Lang"] = pikepdf.String(table_data["lang"])
        table_summary = _table_summary_text(table_data, num_rows=num_rows, num_cols=num_cols)
        if table_summary:
            table_elem_dict["/A"] = pikepdf.Dictionary({
                "/O": pikepdf.Name("/Table"),
                "/Summary": pikepdf.String(table_summary),
            })
        table_elem = self.pdf.make_indirect(pikepdf.Dictionary(table_elem_dict))
        self._append_child(parent, table_elem)
        self._struct_elems_created += 1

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
            if isinstance(table_data.get("page"), int) and not any(
                str(cell.get("text") or "").strip() for cell in rows.get(row_idx, [])
            ):
                # A blank row, such as one to fill in, has no content to say which page it is on.
                row_elem["/Pg"] = self.pdf.pages[table_data["page"]].obj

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
                # A deliberate correction of the cell's text (the table
                # model's reading of a known OCR confusion, see table_model).
                if actual_text := str(cell.get("actual_text") or "").strip():
                    cell_elem_dict["/ActualText"] = pikepdf.String(actual_text)
                if cell.get("lang"):
                    cell_elem_dict["/Lang"] = pikepdf.String(cell["lang"])

                cell_elem = self.pdf.make_indirect(pikepdf.Dictionary(cell_elem_dict))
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
                            label["/ActualText"] = pikepdf.String(actual_text)
                        owners[tuple(group[0])] = label
                        body_group = group[1:]
                    paragraph_parent = node("LBody", item)
                paragraph = node("P", paragraph_parent)
                for key in body_group:
                    cell = lookup[tuple(key)]
                    owner = node("Span", paragraph) if len(body_group) > 1 else paragraph
                    if actual_text := str(cell.get("actual_text") or "").strip():
                        owner["/ActualText"] = pikepdf.String(actual_text)
                    if cell.get("lang"):
                        owner["/Lang"] = pikepdf.String(cell["lang"])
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

    def table_cell(self, table: dict, cell: dict) -> pikepdf.Object | None:
        """The tag of a table's cell, made with its table if there is none yet."""
        with self.at_reading_order(table.get("reading_order")):
            cells = self._ensure_fragmented_table(table)
        return cells.get(tuple(_as_positive_int(cell.get(key, 0), default=0) for key in ("row", "col")))

    def move_cell_content(self, cell: pikepdf.Object, into: pikepdf.Object, goes_on: bool = False) -> None:
        """Put what a table cell holds at the end of another. The language and
        the words spoken for either stay with its own part. ``goes_on`` is
        whether the page break cut an item or a paragraph as it did the cell."""
        if not len(cell.K):
            return
        if "/ActualText" in into:
            into.K = pikepdf.Array([self._cell_content(into, into, ("/ActualText",))])
            del into["/ActualText"]
        if "/ActualText" in cell or "/Lang" in cell:
            into.K.append(self._cell_content(cell, into, ("/ActualText", "/Lang")))
            return
        self._join_content(cell, into, goes_on)

    def _join_content(self, part: pikepdf.Object, into: pikepdf.Object, goes_on: bool) -> None:
        """Put what a tag holds at the end of another. A list or table that
        ends the one and begins the other is one, and so, with ``goes_on``, is
        an item or a paragraph, and a table with column headers. What was
        called a paragraph after the break goes on in the last item, if a list
        ends the page before."""
        self._give_content(part, into)
        rest = list(part.K)
        if goes_on and rest and len(into.K) and _is_list(into.K[-1]) and _tag_name(rest[0]) == "/P":
            self._join_content(rest.pop(0), _last_open(into.K[-1]), False)
            goes_on = False
        if len(into.K) and rest:
            above, below = into.K[-1], rest[0]
            if _goes_on_as_table(above, below, goes_on):
                if below.objgen in self._begin_with_cut_row:
                    join_cut_row(self, above, below)
                self._join_content(rest.pop(0), above, False)
                associate_columns(above)
                say_how_many_rows(above)
            elif (
                (_is_list(above) and _is_list(below))
                or (goes_on and _tag_name(above) == _tag_name(below) and _tag_name(above) in {"/LI", "/LBody", "/P"})
            ):
                self._join_content(rest.pop(0), above, goes_on)
        into.K.extend(rest)

    def _cell_content(
        self, cell: pikepdf.Object, parent: pikepdf.Object, attributes: tuple[str, ...]
    ) -> pikepdf.Object:
        """A Span with a cell's content and these of its attributes."""
        span = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name.Span, "/P": parent, "/K": cell.K,
            **{name: cell[name] for name in attributes if name in cell},
        }))
        self._struct_elems_created += 1
        self._give_content(cell, span)
        return span

    def _give_content(self, before: pikepdf.Object, after: pikepdf.Object) -> None:
        """Name another tag as the parent of what one directly holds."""
        for kid in before.K:
            if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/StructElem":
                kid["/P"] = after
        for entry in self._content_owner_entries.values():
            entry["mcids"] = [
                (mcid, after if elem is not None and elem.objgen == before.objgen else elem)
                for mcid, elem in entry["mcids"]
            ]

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
        group. The nested /L follows the /LI it belongs to, the canonical form
        in the Tagged PDF Best Practice Guide (4.2.5.1, example B); an /L
        directly in an /LI breaks PDF/UA::

            /L (outer)
              /LI
                /LBody …
              /L (nested)
                /LI
                  /LBody …
              /LI
        """
        if list_group_ref and list_group_ref in self._list_cache:
            list_elem = self._list_cache[list_group_ref]
        else:
            list_elem = self.pdf.make_indirect(pikepdf.Dictionary({
                "/Type": pikepdf.Name("/StructElem"),
                "/S": pikepdf.Name("/L"),
                "/K": pikepdf.Array([]),
            }))

            attach_parent = self._list_cache.get(parent_list_group_ref or "", self.doc_elem)
            if parent_list_group_ref:
                self._begun_inside.append((list_elem, parent_list_group_ref))

            list_elem["/P"] = attach_parent
            self._append_child(attach_parent, list_elem)
            self._struct_elems_created += 1
            if list_group_ref:
                self._list_cache[list_group_ref] = list_elem
        _set_list_numbering_attr(list_elem, marker, enumerated=enumerated)

        li_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/LI"),
            "/P": list_elem,
            "/K": pikepdf.Array([]),
        }))
        self._append_child(list_elem, li_elem)
        self._struct_elems_created += 1

        owner = stream_owner or page_ref
        mcid = self._alloc_mcid(owner)
        lbody_elem = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name("/StructElem"),
            "/S": pikepdf.Name("/LBody"),
            "/P": li_elem,
            "/K": self._make_mcr(mcid, page_ref, stream_owner=stream_owner),
        }))
        li_elem["/K"].append(lbody_elem)
        if list_group_ref:
            at = -1 if self.reading_order is None else self.reading_order
            self._bodies.setdefault(list_group_ref, []).append((at, lbody_elem))
        self._register_mcid(owner=owner, page_index=page_index, mcid=mcid, elem=lbody_elem)
        self._struct_elems_created += 1

        return mcid

    def _set_replacement_apart(self, parent: pikepdf.Object) -> pikepdf.Object | None:
        """ActualText replaces an element's whole subtree for a screen reader.
        Before a link or a form field goes in the element, put the text it
        replaces in a child of its own."""
        if "/ActualText" not in parent:
            return None
        span = self.pdf.make_indirect(pikepdf.Dictionary({
            "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name.Span,
            "/P": parent, "/K": parent.K, "/ActualText": parent.ActualText,
        }))
        kids = list(span.K) if isinstance(span.K, pikepdf.Array) else [span.K]
        for kid in kids:
            if isinstance(kid, pikepdf.Dictionary) and kid.get("/Type") == "/StructElem":
                kid["/P"] = span
        for entry in self._content_owner_entries.values():
            entry["mcids"] = [(mcid, span if elem is not None and elem.objgen == parent.objgen else elem)
                              for mcid, elem in entry["mcids"]]
        del parent["/ActualText"]
        parent["/K"] = pikepdf.Array([span])
        self._replacement_spans[parent.objgen] = span
        self._replaced_by_span[span.objgen] = parent
        self._struct_elems_created += 1
        return span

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
        if (link := self._link_structs.get(self.rest_of_link.get(annotation.objgen))) is not None:
            self._add_to_link(link, page_ref, annotation)
            return True
        if parent is None:
            parent = self.doc_elem
        span = self._set_replacement_apart(parent)
        whole = span if annotation.objgen in self.whole_links else None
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
        if whole is not None:
            # The replacement text is the link's own words, so it is spoken as
            # the link instead of once as text and again as a link.
            link_elem["/K"] = pikepdf.Array([whole, link_elem.K])
            whole["/P"] = link_elem
            parent["/K"] = pikepdf.Array([link_elem])
        else:
            self._append_child(parent, link_elem)
        self._link_structs[annotation.objgen] = link_elem
        self._object_parent_entries.append((annotation, link_elem))
        self._struct_elems_created += 1
        return True

    def _add_to_link(
        self, link: pikepdf.Object, page_ref: pikepdf.Object, annotation: pikepdf.Object
    ) -> None:
        """Put one more annotation in a Link, which can hold several to one place."""
        annotation["/P"] = page_ref
        kids = link.get("/K")
        link["/K"] = pikepdf.Array([
            *(kids if isinstance(kids, pikepdf.Array) else [kids]),
            pikepdf.Dictionary({"/Type": pikepdf.Name("/OBJR"), "/Obj": annotation, "/Pg": page_ref}),
        ])
        self._link_structs[annotation.objgen] = link
        self._object_parent_entries.append((annotation, link))

    def speaking_link_like(
        self, annotation: pikepdf.Object, parent: pikepdf.Object | None
    ) -> tuple[int, int] | None:
        """A link in the same element that goes to the same place and has words."""
        goes_to = link_destination(annotation)
        if parent is None or goes_to is None:
            return None
        for other, link in self._object_parent_entries:
            kids = link.get("/K") if link.get("/S") == "/Link" else None
            if not isinstance(kids, pikepdf.Array) or link_destination(other) != goes_to:
                continue
            around = link.get("/P")
            while around is not None and around.objgen != parent.objgen and around.get("/S") in INSIDE_TEXT:
                around = around.get("/P")
            if around is not None and around.objgen == parent.objgen:
                return other.objgen
        return None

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
            parent = self._replaced_by_span.get(parent.objgen, parent)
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

    def put_mcid_in_passage(
        self, owner: pikepdf.Object, mcid: int, passage: tuple[int, str, str | None]
    ) -> None:
        """Move a just-allocated text fragment into a Span that names its
        language, or speaks other words for it, or both."""
        self._put_mcid_in_span(owner, mcid, passage, _passage_attributes(passage))

    def put_link_mcid_in_passage(
        self, owner: pikepdf.Object, mcid: int, passage: tuple[int, str, str | None]
    ) -> None:
        """Move a text fragment just put in its Link (put_mcid_in_link) into a
        Span inside that Link, so the words stay the Link's own. The Link's
        OBJR stays last."""
        link = self._struct_elem_for_mcid(owner, mcid)
        if link is None or link.get("/S") != "/Link":
            self.put_mcid_in_passage(owner, mcid, passage)
            return
        kids = list(link.K) if isinstance(link.get("/K"), pikepdf.Array) else [link.K]
        objr, mcr = kids.pop(), kids.pop()
        key = (link.objgen, passage)
        self._leave_what_was_followed(key, link, _passage_attributes(passage))
        if key not in self._inside:
            span = self.pdf.make_indirect(pikepdf.Dictionary({
                "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name("/Span"),
                "/P": link, "/K": pikepdf.Array([]),
                **{name: pikepdf.String(value) for name, value in _passage_attributes(passage).items()},
            }))
            if isinstance(mcr, pikepdf.Dictionary) and "/Pg" in mcr:
                span["/Pg"] = mcr.Pg
            kids.append(span)
            self._inside[key] = span
            self._struct_elems_created += 1
        span = self._inside[key]
        span.K.append(mcr)
        link["/K"] = pikepdf.Array([*kids, objr])
        entries = self._content_owner_entries[self._content_owner_key(owner)]["mcids"]
        for index, (registered_mcid, _elem) in enumerate(entries):
            if registered_mcid == mcid:
                entries[index] = (mcid, span)
                break

    def put_mcid_in_replaced_part(
        self, owner: pikepdf.Object, mcid: int, part: dict[str, Any], text: str
    ) -> None:
        """Move a just-allocated text fragment into a Span that speaks `text`
        for this part of an element, and leaves its other parts as they are."""
        whole = self._struct_elem_for_mcid(owner, mcid)
        self._put_mcid_in_span(owner, mcid, id(part), {"/ActualText": text})
        span = self._struct_elem_for_mcid(owner, mcid)
        if whole is not None and span is not None and span.objgen != whole.objgen:
            # A link in this part goes beside the Span, where it can be heard.
            self._replaced_by_span[span.objgen] = whole

    def put_mcid_in_cell_item(
        self, owner: pikepdf.Object, mcid: int, path: Sequence[tuple[str, int]], piece: dict[str, Any],
        tables: Sequence[dict[str, Any]] = (),
    ) -> None:
        """Move a just-allocated text fragment of a table cell into the lists,
        items, headings and paragraphs that its piece of the cell is in, and
        the cells of the ``tables`` inside it."""
        cell = self._struct_elem_for_mcid(owner, mcid)
        if cell is None or not path:
            return
        inside = []
        for role, number in path:
            inside.append((role, (cell.objgen, role, number), {}))
            if role == "LI":
                inside.append(("LBody", (cell.objgen, "LBody", number), {}))
        self._put_mcid_inside(owner, mcid, inside, {(cell.objgen, "Table", t["number"]): t for t in tables})
        for number, mark in piece.get("list_marks") or []:
            if (made := self._inside.get((cell.objgen, "L", number))) is not None:
                _set_list_numbering_attr(made, mark)
        heading = self._inside.get((cell.objgen, *path[-1]))
        if piece.get("type") == "heading" and heading is not None:
            self._heading_entries[heading.objgen] = {
                "level": piece["level"], "text": piece["text"], "page_index": piece["page"],
            }

    def _put_mcid_in_span(
        self, owner: pikepdf.Object, mcid: int, key: Any, attributes: dict[str, str]
    ) -> None:
        """Move a just-allocated text fragment into its parent's Span for `key`."""
        parent = self._struct_elem_for_mcid(owner, mcid)
        if parent is not None:
            self._leave_what_was_followed((parent.objgen, key), parent, attributes)
            self._put_mcid_inside(owner, mcid, [("Span", (parent.objgen, key), attributes)])

    def _leave_what_was_followed(
        self, key: Any, parent: pikepdf.Object, attributes: dict[str, str]
    ) -> None:
        """Have text go on in a new Span where something else stands between
        it and its Span, such as a link or words spoken as others. Words
        spoken in place of a passage are said once, so that one stays whole."""
        kids = list(parent.K)[:-1] if isinstance(parent.get("/K"), pikepdf.Array) else []
        if parent.get("/S") == "/Link":
            kids = kids[:-1]
        if key in self._inside and "/ActualText" not in attributes and (
            not kids or getattr(kids[-1], "objgen", None) != self._inside[key].objgen
        ):
            del self._inside[key]

    def _put_mcid_inside(
        self, owner: pikepdf.Object, mcid: int, path: list[tuple[str, Any, dict[str, str]]],
        tables: Mapping[Any, dict[str, Any]] | None = None,
    ) -> None:
        """Move a just-allocated text fragment into elements inside its parent,
        each in the one before, made at that fragment's position among the
        parent's children when there is none yet for the key. One of the
        ``tables`` is made with all its cells, those with no words among them."""
        parent = self._struct_elem_for_mcid(owner, mcid)
        if parent is None or "/ActualText" in parent:
            return
        kids = parent.get("/K")
        kids = list(kids) if isinstance(kids, pikepdf.Array) else [kids]
        # The allocator just appended this MCR; earlier fragments stay put.
        mcr = kids.pop()
        parent["/K"] = pikepdf.Array(kids)
        for role, key, attributes in path:
            if key not in self._inside and tables and key in tables:
                cells = self._ensure_fragmented_table(tables[key], parent)
                for cell in tables[key]["cells"]:
                    self._inside[key[0], "TD", cell["number"]] = cells[cell["row"], cell["col"]]
                self._inside[key] = next(iter(cells.values())).P.P
                if tables[key].get("row_continues"):
                    self._begin_with_cut_row.add(self._inside[key].objgen)
            if key not in self._inside:
                made = self.pdf.make_indirect(pikepdf.Dictionary({
                    "/Type": pikepdf.Name.StructElem, "/S": pikepdf.Name(f"/{role}"),
                    "/P": parent, "/K": pikepdf.Array([]),
                    **{name: pikepdf.String(value) for name, value in attributes.items()},
                }))
                if isinstance(mcr, pikepdf.Dictionary) and "/Pg" in mcr:
                    made["/Pg"] = mcr.Pg
                self._append_child(parent, made)
                self._inside[key] = made
                self._struct_elems_created += 1
            parent = self._inside[key]
        parent.K.append(mcr)
        entries = self._content_owner_entries[self._content_owner_key(owner)]["mcids"]
        for index, (registered_mcid, _elem) in enumerate(entries):
            if registered_mcid == mcid:
                entries[index] = (mcid, parent)
                break

    def add_widget_annotation(
        self, page_ref: pikepdf.Object, annotation: pikepdf.Object, *, parent=None, part: tuple[int, ...] | None = None
    ) -> bool:
        """Attach a /Form StructElem to a widget annotation via OBJR, at its
        place among the parts of ``parent``."""
        try:
            if annotation.get("/Subtype") != pikepdf.Name("/Widget"):
                return False
            if not getattr(annotation, "is_indirect", False):
                return False
        except Exception:
            return False

        annotation["/P"] = page_ref

        parent = self.doc_elem if parent is None else parent
        self._set_replacement_apart(parent)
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
        if part is not None:
            self._field_parts[form_elem.objgen] = part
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

    def finalize(self, headings_elsewhere: Sequence[dict] = ()):
        """Build the ParentTree NumberTree and set StructParents on content owners.

        ``headings_elsewhere`` are the headings, in page order, of pages this
        file leaves untagged: the levels here follow from them too."""
        # Layout headings with no owned content never reach the tree. Normalize
        # the headings that actually survived, in final structure order, so a
        # discarded heading cannot leave a gap. Keep bookmarks in that order too.
        emitted = []

        id_tree = pikepdf.NameTree.new(self.pdf)

        def visit(node):
            if isinstance(node, pikepdf.Array):
                for kid in node:
                    visit(kid)
            elif isinstance(node, pikepdf.Dictionary):
                role = str(node.get("/S"))
                if re.fullmatch(r"/H[1-6]", role):
                    emitted.append({"type": "heading", "level": int(role[2:]), "node": node,
                                    "author_heading_level": self._author_heading_levels.get(node.objgen)})
                if role and "/ID" in node and node.get("/Type") == "/StructElem":
                    id_tree[str(node.ID)] = node
                visit(node.get("/K"))

        visit(self.doc_elem)
        if len(id_tree):
            self.struct_tree_root["/IDTree"] = id_tree.obj
        outline, elsewhere = [], list(headings_elsewhere)
        for heading in emitted:
            entry = self._heading_entries.get(heading["node"].objgen)
            while elsewhere and entry is not None and elsewhere[0]["page"] < entry["page_index"]:
                outline.append(elsewhere.pop(0))
            outline.append(heading)
        _normalize_heading_hierarchy(outline)
        self._headings = []
        for heading in emitted:
            node, level = heading["node"], heading["level"]
            node["/S"] = pikepdf.Name(f"/H{level}")
            entry = self._heading_entries.get(node.objgen)
            if entry is not None:
                entry["level"] = level
                self._headings.append(entry)
        parent_tree_nums = pikepdf.Array([])

        # What has no tag now keeps no number from the original file, which
        # would point it at the tag of something else.
        for page in self.pdf.pages:
            annotations = page.obj.get("/Annots")
            for numbered, key in [
                (page.obj, "/StructParents"),
                *((kid, "/StructParent") for kid in (annotations if isinstance(annotations, pikepdf.Array) else [])),
            ]:
                if isinstance(numbered, pikepdf.Dictionary) and key in numbered:
                    del numbered[key]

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
