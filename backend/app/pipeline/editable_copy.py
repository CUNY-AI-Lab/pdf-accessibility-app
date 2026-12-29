"""Make an uploaded file one that can be changed, and say what that took away.

A signature vouches for a file's exact bytes and a restricted file forbids
changes, so neither can last through remediation. Left in, a signature would
still show as one, on a file it no longer matches.
"""

from __future__ import annotations

import os
from pathlib import Path

import pikepdf

from app.services.pdf_objects import pdf_dictionary

SIGNATURE = "signature"
RESTRICTIONS = "restrictions"
# /SigFlags bits (ISO 32000-1, table 219).
SIGNATURE_FIELDS_EXIST = 1


def _signature_fields(pdf: pikepdf.Pdf) -> list[pikepdf.Dictionary]:
    if not pdf.acroform.exists:
        return []
    return [field.obj for field in pdf.acroform.fields if field.field_type == "/Sig"]


def _is_signed(field: pikepdf.Dictionary) -> bool:
    return pdf_dictionary(field.get("/V")) is not None


def is_signed(pdf_path: Path) -> bool:
    with pikepdf.open(pdf_path) as pdf:
        return any(map(_is_signed, _signature_fields(pdf)))


def make_editable(pdf_path: Path, copy_path: Path) -> list[str] | None:
    """Write a copy without what stands in the way of changing the file: its
    signatures, its restrictions, and entries for annotations that are gone,
    which every step would have to look out for.

    Returns which protections the copy lost, for the person to be told, or
    None when the file needs no copy."""
    with pikepdf.open(pdf_path) as pdf:
        signed = list(filter(_is_signed, _signature_fields(pdf)))
        lost = [SIGNATURE] if signed else []
        if pdf.is_encrypted and not all(pdf.allow):
            lost.append(RESTRICTIONS)
        # Reader-extension rights (/UR3) are a signature of Adobe's on the
        # whole file: Acrobat warns about them once the file has changed.
        changed = pdf.is_encrypted or bool(signed) or "/Perms" in pdf.Root
        changed |= _remove_dead_annotations(pdf)
        if not changed:
            return None
        if signed:
            _remove_signatures(pdf, signed)
        for key in ("/Perms", "/DSS"):
            if key in pdf.Root:
                del pdf.Root[key]
        written = copy_path.with_name(f"{copy_path.name}.editable")
        pdf.save(written, encryption=False)
    os.replace(written, copy_path)
    return lost


def _remove_dead_annotations(pdf: pikepdf.Pdf) -> bool:
    """Drop annotation entries that refer to a deleted object, which reads as null."""
    changed = False
    for page in pdf.pages:
        annotations = page.obj.get("/Annots")
        if isinstance(annotations, pikepdf.Array) and any(one is None for one in annotations):
            page.obj["/Annots"] = pikepdf.Array([one for one in annotations if one is not None])
            changed = True
    return changed


def _remove_signatures(pdf: pikepdf.Pdf, signed: list[pikepdf.Dictionary]) -> None:
    """Take signed fields out of the form, leaving what they show on the page.
    Signature fields still to be signed stay."""
    form = pdf.Root.AcroForm
    gone = {field.objgen for field in signed}
    for field in signed:
        parent = pdf_dictionary(field.get("/Parent"))
        holder, key = (parent, "/Kids") if parent is not None else (form, "/Fields")
        if isinstance(siblings := holder.get(key), pikepdf.Array):
            holder[key] = pikepdf.Array([one for one in siblings if one.objgen not in gone])
    for page in pdf.pages:
        annotations = page.obj.get("/Annots")
        if not isinstance(annotations, pikepdf.Array):
            continue
        kept, shown = [], []
        for annotation in annotations:
            parent = pdf_dictionary(annotation.get("/Parent"))
            of_signed = annotation.objgen in gone or (parent is not None and parent.objgen in gone)
            (shown if of_signed else kept).append(annotation)
        if shown:
            page.obj["/Annots"] = pikepdf.Array(kept)
            _draw_on_page(page, shown)
    if _signature_fields(pdf):
        form["/SigFlags"] = SIGNATURE_FIELDS_EXIST
    elif "/SigFlags" in form:
        del form["/SigFlags"]


def _draw_on_page(page: pikepdf.Page, annotations: list[pikepdf.Dictionary]) -> None:
    """Make what annotations show part of the page's own content."""
    drawn = b""
    turn = int(page.obj.get("/Rotate", 0))
    for annotation in map(pikepdf.Annotation, annotations):
        appearance = annotation.get_appearance_stream(pikepdf.Name.N)
        if isinstance(appearance, pikepdf.Stream):
            name = page.add_resource(appearance, pikepdf.Name.XObject)
            drawn += annotation.get_page_content_for_appearance(name, turn)
    if drawn:
        page.contents_add(b"q\n", prepend=True)
        page.contents_add(b"\nQ\n" + drawn)
