"""Decide which lines need a specialist, and write a short note saying why.

Rule: a line needs review when it has any flag, has no Ridgeline part number, or its match
confidence is below MATCH_CONFIDENCE_THRESHOLD (0.8).

So `flags` only holds things a specialist must act on. Facts that need no action (unit taken
from the catalog, a "same as above" line that was resolved, a quantity changed later in an
email thread, an exact unit conversion) go into the note instead of the flags.
"""

from __future__ import annotations

import re

# Facts worth telling the specialist, but nothing to act on: they never trigger review.
INFO_FLAGS = {"unit_missing", "references_other_line", "changed_later_in_thread", "unit_converted", "xref_note"}

# Order in which reasons are shown in the note (most important first). Unlisted flags come last.
NOTE_PRIORITY = [
    "stub", "extraction_failed", "empty_document",
    "depends_on_external_info", "illegible_or_unclear", "as_written_missing", "no_usable_description",
    "not_carried", "ambiguous_match", "no_match", "unknown_ridgeline_part", "llm_error", "llm_invalid_choice",
    "xref_conflict", "xref_size_mismatch", "xref_target_missing", "xref_close_substitute", "xref_pkg_qty_differs",
    "discontinued_replaced", "discontinued_no_replacement",
    "item_ambiguous", "quantity_missing", "quantity_vague", "quantity_not_in_document",
    "unit_ambiguous", "unit_mismatch", "unit_conversion_not_exact",
    "part_number_not_in_document", "part_number_not_on_line", "as_written_not_in_document",
    "invalid_line_reference", "low_confidence",
]
_RANK = {flag: i for i, flag in enumerate(NOTE_PRIORITY)}

# Used when no specific detail was recorded for a flag.
TEMPLATES = {
    "stub": "Not extracted automatically; key this RFQ in by hand.",
    "extraction_failed": "Automatic extraction failed; key this RFQ in by hand.",
    "depends_on_external_info": "Refers to information outside the RFQ (e.g. a past order); confirm the product.",
    "illegible_or_unclear": "Text is unclear; check the original RFQ.",
    "as_written_missing": "Line text could not be read; check the original RFQ.",
    "no_usable_description": "No item description; identify the item with the customer.",
    "not_carried": "Not in the Ridgeline catalog.",
    "ambiguous_match": "Several catalog items fit; confirm which one.",
    "no_match": "No catalog match found; identify the item.",
    "item_ambiguous": "The RFQ leaves a spec open; confirm the exact item.",
    "quantity_missing": "No quantity stated.",
    "quantity_vague": "Quantity is vague; confirm it.",
    "unit_ambiguous": "Unit is unclear; confirm it.",
}
# Generic marker set by extraction; the specific flags next to it carry the reason.
_NO_TEXT = {"needs_human_review"}

MAX_REASONS = 2
MAX_NOTE = 240


def parse_keyed(notes: list[str]) -> dict[str, str]:
    """'flag: detail' strings -> {flag: detail}; the first detail per flag wins."""
    out: dict[str, str] = {}
    for n in notes:
        m = re.match(r"^([a-z_]+):\s*(.+)$", n.strip(), flags=re.DOTALL)
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2).strip()
    return out


def _first_sentence(text: str, limit: int = 150) -> str:
    text = re.sub(r"\s+", " ", text).strip().rstrip("}]{[ ")
    m = re.match(r"^(.+?[.!?])(\s|$)", text)
    text = m.group(1) if m else text
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0] + "…"
    return text if text.endswith((".", "!", "?", "…")) else text + "."


def finalize(*, flags: list[str], details: dict[str, str], info: list[str], part_number: str | None,
             confidence: float | None, threshold: float, conf_reasons: list[str]) -> tuple[list[str], bool, str | None]:
    """Return (flags to show, needs_review, short note)."""
    action = [f for f in dict.fromkeys(flags) if f not in INFO_FLAGS]
    if confidence is not None and confidence < threshold and "low_confidence" not in action:
        action.append("low_confidence")
        why = "; ".join(dict.fromkeys(conf_reasons)) or "weak evidence"
        details = {**details, "low_confidence": f"Match confidence {confidence:.2f} is below {threshold:g} ({why})."}
    if part_number is None and not action:
        action.append("no_match")
    needs_review = bool(action) or part_number is None or (confidence is not None and confidence < threshold)

    reasons: list[str] = []
    for flag in sorted(action, key=lambda f: _RANK.get(f, len(_RANK))):
        if flag in _NO_TEXT:
            continue
        text = details.get(flag) or TEMPLATES.get(flag)
        if text:
            text = _first_sentence(text)
            if text not in reasons:
                reasons.append(text)
        if len(reasons) >= MAX_REASONS:
            break

    facts = [_first_sentence(details[f]) for f in flags if f in INFO_FLAGS and f in details and f != "unit_missing"]
    facts += [_first_sentence(t) for t in info]
    parts = reasons[:]
    for fact in dict.fromkeys(facts):
        if len(" ".join(parts + [fact])) <= MAX_NOTE:
            parts.append(fact)
    note = " ".join(parts) or None
    return action, needs_review, note
