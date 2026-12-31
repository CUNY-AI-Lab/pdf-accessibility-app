"""Give each drawn Form XObject its own stream before inserting MCIDs.

ISO 32000-1, 14.7.2 incorporates form content into the structure tree;
14.7.4.2 identifies it by /Stm and a stream-local MCID. A form containing
MCIDs cannot be invoked more than once (PDF/UA-1, 7.20). Reused forms need
independent streams, including when reused through an enclosing form.
"""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import pikepdf


@contextmanager
def unique_form_instances(source: Path, only_pages: Collection[int] | None = None) -> Iterator[Path]:
    """Copy called forms and resources, giving repeated calls distinct names.

    Measurements and tagging read the same normalized input, so even two
    placements of a shared form have their own glyphs in page coordinates.
    Images, fonts and other resources remain shared; rendering is unchanged.
    With ``only_pages``, the other pages are left as they are.
    """
    with pikepdf.open(source) as pdf:
        changed = False

        def visit(owner, resources, ancestors):
            nonlocal changed
            instructions = list(pikepdf.parse_content_stream(owner))
            resources = pikepdf.Dictionary(resources or {})
            xobjects = pikepdf.Dictionary(resources.get("/XObject") or {})
            resources.XObject = xobjects
            used = set()
            touched = False
            for index, instr in enumerate(instructions):
                if str(instr.operator) != "Do" or not instr.operands:
                    continue
                name = str(instr.operands[0])
                form = xobjects.get(name)
                if not isinstance(form, pikepdf.Stream) or form.get("/Subtype") != "/Form":
                    continue
                # Cyclic forms are malformed. Leave the call as an artifact
                # instead of recursing indefinitely.
                if form.objgen in ancestors:
                    continue
                clone = pdf.make_stream(form.read_bytes())
                for key, value in form.items():
                    if key not in {"/Length", "/Filter", "/DecodeParms", "/StructParents"}:
                        clone[key] = value
                visit(clone, form.get("/Resources", resources), ancestors | {form.objgen})
                if name in used:
                    suffix = 1
                    while (new_name := f"{name}_tag{suffix}") in xobjects:
                        suffix += 1
                    name = new_name
                    instructions[index] = pikepdf.ContentStreamInstruction(
                        [pikepdf.Name(name)], pikepdf.Operator("Do")
                    )
                used.add(name)
                xobjects[name] = clone
                touched = changed = True
            if touched or not isinstance(owner, pikepdf.Page):
                owner.Resources = resources
                data = pikepdf.unparse_content_stream(instructions)
                if isinstance(owner, pikepdf.Page):
                    owner.Contents = pdf.make_stream(data)
                else:
                    owner.write(data)

        for index, page in enumerate(pdf.pages):
            if only_pages is not None and index not in only_pages:
                continue
            visit(page, page.get("/Resources"), set())
        if changed:
            with TemporaryDirectory() as directory:
                path = Path(directory) / "forms.pdf"
                pdf.save(path)
                yield path
        else:
            yield source


def share_equal_forms(pdf: pikepdf.Pdf) -> None:
    """Let the places that draw the same thing draw one form again, once the document is tagged.

    A background that every page draws is one form in the source, and
    ``unique_form_instances`` gave each page its own. Those that hold no
    tagged content came out alike.
    """
    first: dict[tuple[bytes, bytes], pikepdf.Object] = {}
    seen: set[tuple[int, int]] = set()

    def visit(owner: pikepdf.Object) -> None:
        resources = owner.get("/Resources")
        xobjects = resources.get("/XObject") if isinstance(resources, pikepdf.Dictionary) else None
        if not isinstance(xobjects, pikepdf.Dictionary) or (xobjects.is_indirect and xobjects.objgen in seen):
            return
        seen.add(xobjects.objgen)
        for name, form in list(xobjects.items()):
            if not isinstance(form, pikepdf.Stream) or form.get("/Subtype") != "/Form":
                continue
            if form.objgen not in seen:
                seen.add(form.objgen)
                # Those inside it first, so that two that draw them are alike too.
                visit(form)
            if "/StructParents" in form:
                continue
            content = sha256(form.read_raw_bytes()).digest()
            xobjects[name] = first.setdefault((content, form.stream_dict.unparse()), form)

    for page in pdf.pages:
        visit(page.obj)
