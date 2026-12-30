"""Select and execute font remediation lanes without changing release policy."""

from pathlib import Path

from app.config import Settings
from app.models import Job
from app.pipeline.corrected_text import finish_corrections
from app.pipeline.fonts.diagnostics import _inspect_font_diagnostics
from app.pipeline.fonts.embedding import _embed_system_fonts, _rewrite_pdf_with_ghostscript_embed
from app.pipeline.fonts.ocr_unicode import _recover_tounicode_by_ocr
from app.pipeline.fonts.repair import _repair_pdf_font_dicts
from app.pipeline.fonts.rules import (
    FONT_DICT_REPAIR_RULE_MARKERS,
    FONT_EMBED_RULE_MARKERS,
    FONT_LANE_EMBED,
    FONT_LANE_OCR_TOUNICODE,
    FONT_LANE_REPAIR_DICTS,
    FONT_LANE_REPAIR_TOUNICODE,
    FONT_RULE_FRAGMENT,
    FONT_UNICODE_RULE_MARKERS,
)
from app.pipeline.fonts.tounicode import _repair_pdf_tounicode
from app.pipeline.tagger import tag_pdf
from app.pipeline.validator import validate_pdf
from app.services.file_storage import create_job_dir, get_output_path


def _join_messages(a: str | None, b: str | None) -> str | None:
    """Join two optional message strings with ' | ', dropping None/empty values."""
    if a and b:
        return f"{a} | {b}"
    return a or b


def _has_font_errors(violations) -> bool:
    return any(v.severity == "error" and FONT_RULE_FRAGMENT in str(v.rule_id) for v in violations)


def _font_remediation_lanes(
    violations,
    pdf_features: dict[str, int | bool],
    unicode_gate: dict[str, object] | None = None,
) -> tuple[list[str], list[str]]:
    """Choose remediation lanes based on rule family and document risk profile.

    The document's words have been checked against its pages, so no lane reads
    them again."""
    error_rule_ids = [str(v.rule_id) for v in violations if v.severity == "error"]
    has_embed_rules = any(
        any(marker in rule_id for marker in FONT_EMBED_RULE_MARKERS) for rule_id in error_rule_ids
    )
    has_unicode_rules = any(
        any(marker in rule_id for marker in FONT_UNICODE_RULE_MARKERS) for rule_id in error_rule_ids
    )
    has_dict_repair_rules = any(
        any(marker in rule_id for marker in FONT_DICT_REPAIR_RULE_MARKERS)
        for rule_id in error_rule_ids
    )
    has_unembedded_fonts = int(pdf_features.get("unembedded_fonts", 0)) > 0
    allow_unicode_lane = has_unicode_rules
    skipped: list[str] = []
    if has_unicode_rules and unicode_gate is not None:
        safe_candidates = int(unicode_gate.get("safe_candidate_count", 0) or 0)
        if safe_candidates <= 0:
            allow_unicode_lane = False
            reason = (
                str(unicode_gate.get("reason", "")).strip() or "no deterministic font candidates"
            )
            skipped.append("ToUnicode repair skipped: " + reason)

    lanes: list[str] = []
    if has_dict_repair_rules:
        lanes.append(FONT_LANE_REPAIR_DICTS)
    if allow_unicode_lane and not has_unembedded_fonts:
        lanes.append(FONT_LANE_REPAIR_TOUNICODE)
    lanes.append(FONT_LANE_EMBED)
    if allow_unicode_lane and has_unembedded_fonts:
        lanes.append(FONT_LANE_REPAIR_TOUNICODE)
    # Glyphs no font data explains get Unicode from OCR of their pages. The
    # page is unchanged.
    if any("-7.21.7-" in rule_id for rule_id in error_rule_ids):
        lanes.append(FONT_LANE_OCR_TOUNICODE)

    # If we only saw Unicode rules and embed_fonts was not considered useful, keep it anyway
    # as a low-risk first attempt.
    if not has_embed_rules and not has_unicode_rules:
        skipped.append("No known font remediation rule family matched")

    # De-duplicate while preserving order.
    unique_lanes: list[str] = []
    for lane in lanes:
        if lane not in unique_lanes:
            unique_lanes.append(lane)

    return unique_lanes, skipped


def _embed_lane_should_skip_local(font_diagnostics: dict[str, object] | None) -> bool:
    if not isinstance(font_diagnostics, dict):
        return False
    summary = font_diagnostics.get("summary")
    if not isinstance(summary, dict):
        return False
    return (
        int(summary.get("unembedded_fonts", 0) or 0) > 0
        and int(summary.get("local_embed_candidate_count", 0) or 0) <= 0
    )


async def _embed_unseen_only(tagged_pdf: Path, output: Path):
    """Local embedding, kept only when it leaves no font unembedded.

    With no local program for any unembedded font, the pass can still give
    fonts whose text no reader can see an empty-glyph program. When those
    were all of them, the result needs no retagging, and no Ghostscript
    substitute (whose re-encoded fonts lose their ToUnicode).
    """
    ok, message, stats = await _embed_system_fonts(tagged_pdf, output)
    if not ok:
        return None
    diagnostics = _inspect_font_diagnostics(output, include_used_code_analysis=False)
    summary = diagnostics.get("summary") if isinstance(diagnostics, dict) else None
    if not isinstance(summary, dict) or int(summary.get("unembedded_fonts", 1) or 0) != 0:
        return None
    return output, message, stats


async def _attempt_font_lane(
    job_id: str,
    job: Job,
    settings: Settings,
    working_pdf: Path,
    tagged_pdf: Path,
    structure_json: dict,
    reviewed_alts: list[dict],
    lane: str,
    current_tagging_result=None,
):
    """Run one targeted font remediation lane and return tagged+validated output."""
    job_dir = create_job_dir(job_id)
    remediation_input: Path = working_pdf
    preprocess_message = ""
    preprocess_details: dict[str, object] = {}
    requires_retag = True

    if lane == FONT_LANE_REPAIR_DICTS:
        repaired = job_dir / "fontfix_repair_dicts.pdf"
        ok, message, stats = await _repair_pdf_font_dicts(tagged_pdf, repaired)
        preprocess_message = message
        preprocess_details = stats
        if not ok:
            return {
                "lane": lane,
                "attempted": True,
                "success": False,
                "error": message,
                "details": preprocess_details,
            }
        remediation_input = repaired
        requires_retag = False
    elif lane == FONT_LANE_REPAIR_TOUNICODE:
        repaired = job_dir / "fontfix_repair_tounicode.pdf"
        ok, message, stats = await _repair_pdf_tounicode(tagged_pdf, repaired)
        preprocess_message = message
        preprocess_details = stats
        if not ok:
            return {
                "lane": lane,
                "attempted": True,
                "success": False,
                "error": message,
                "details": preprocess_details,
            }
        remediation_input = repaired
        requires_retag = False
    elif lane == FONT_LANE_OCR_TOUNICODE:
        repaired = job_dir / "fontfix_ocr_tounicode.pdf"
        ok, message, stats = await _recover_tounicode_by_ocr(
            tagged_pdf,
            repaired,
            languages=job.ocr_language or settings.ocr_language,
            max_pages=settings.font_remediation_ocr_tounicode_max_pages,
        )
        preprocess_message = message
        preprocess_details = stats
        if not ok:
            return {
                "lane": lane,
                "attempted": True,
                "success": False,
                "error": message,
                "details": preprocess_details,
            }
        remediation_input = repaired
        requires_retag = False
    elif lane == FONT_LANE_EMBED:
        embed_diagnostics = _inspect_font_diagnostics(
            tagged_pdf,
            include_used_code_analysis=False,
        )
        skip_local = _embed_lane_should_skip_local(embed_diagnostics)
        unseen_only = (
            await _embed_unseen_only(tagged_pdf, job_dir / "fontfix_embedded_unseen.pdf")
            if skip_local
            else None
        )
        if unseen_only is not None:
            remediation_input, preprocess_message, preprocess_details = unseen_only
            requires_retag = False
        elif skip_local:
            preprocess_message = "Local font embedding skipped: no supported local candidates for unresolved unembedded fonts"
            preprocess_details = {
                "local_embed_skipped": True,
                "diagnostics_summary": embed_diagnostics.get("summary", {}),
            }
            rewritten = job_dir / "fontfix_embedded_gs.pdf"
            ok, message = await _rewrite_pdf_with_ghostscript_embed(
                working_pdf, rewritten, timeout_seconds=settings.subprocess_timeout_ghostscript
            )
            preprocess_message = _join_messages(preprocess_message, message)
            if not ok:
                return {
                    "lane": lane,
                    "attempted": True,
                    "success": False,
                    "error": message,
                    "details": preprocess_details,
                }
            remediation_input = rewritten
        else:
            rewritten = job_dir / "fontfix_embedded_local.pdf"
            ok, message, stats = await _embed_system_fonts(tagged_pdf, rewritten)
            preprocess_message = message
            preprocess_details = stats
            if ok:
                remediation_input = rewritten
                requires_retag = False
            else:
                rewritten = job_dir / "fontfix_embedded_gs.pdf"
                ok, message = await _rewrite_pdf_with_ghostscript_embed(
                    working_pdf, rewritten, timeout_seconds=settings.subprocess_timeout_ghostscript
                )
                preprocess_message = message
                if not ok:
                    return {
                        "lane": lane,
                        "attempted": True,
                        "success": False,
                        "error": message,
                        "details": preprocess_details,
                    }
                remediation_input = rewritten
    else:
        return {
            "lane": lane,
            "attempted": True,
            "success": False,
            "error": f"Unsupported font remediation lane: {lane}",
        }

    if requires_retag:
        remediation_output = get_output_path(job_id, f"accessible_{lane}_{job.original_filename}")
        tagging_result = await tag_pdf(
            input_path=remediation_input,
            output_path=remediation_output,
            structure_json=structure_json,
            alt_texts=reviewed_alts,
            original_filename=job.original_filename or "",
        )
        await finish_corrections(tagging_result, structure_json)
        validation_target = tagging_result.output_path
    else:
        remediation_output = remediation_input
        tagging_result = current_tagging_result
        validation_target = remediation_input

    validation = await validate_pdf(
        pdf_path=validation_target,
        verapdf_path=settings.verapdf_path,
        flavour=settings.verapdf_flavour,
        timeout_seconds=settings.subprocess_timeout_validation,
    )

    return {
        "lane": lane,
        "attempted": True,
        "success": True,
        "message": preprocess_message,
        "details": preprocess_details,
        "requires_retag": requires_retag,
        "preprocessed_path": str(remediation_input),
        "output_path": remediation_output,
        "tagging_result": tagging_result,
        "validation": validation,
    }
