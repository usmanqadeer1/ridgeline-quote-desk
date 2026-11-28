"""RFQ text -> structured line items (Claude), then deterministic checks in code.

The model proposes; the code verifies. Anything the model returns that cannot be
found in the document is dropped and the line is flagged for review, so a
specialist never sees an invented part number or quantity presented as fact.
"""

from __future__ import annotations

import logging
import re

from rapidfuzz import fuzz, utils

from .customers import match_customer
from .llm import LLMError, structured_call
from .readers import EMPTY_CELL, RFQDocument
from .schemas import CustomerMatch, ExtractedLine, ExtractedRFQ, LLMExtraction, LLMLine

log = logging.getLogger(__name__)

SYSTEM_PROMPT = f"""\
You extract requested items from a request for quote (RFQ) sent to Ridgeline Industrial Supply, \
a US distributor of industrial parts (bearings, belts, fasteners, fittings, valves, motors, safety and \
maintenance supplies). A quote specialist reviews everything you return. An empty field with a clear \
issue costs them seconds; a confident guess that is wrong costs a wrong quote. So never guess: when \
something is not stated in the document, leave it null and record an issue saying why.

The document is plain text converted from an email, a PDF or a spreadsheet:
- Email: the message as received, possibly with forwarded or quoted earlier messages.
- PDF: the page text, then the same tables again as rows separated by " | ". Each item appears in both \
places; extract it once.
- Spreadsheet: "Row N:" lines with cells separated by " | "; {EMPTY_CELL} marks an empty cell. Never \
copy {EMPTY_CELL} into any field.

How to fill each line:
1. One line per requested item, in document order. Do not merge, split or skip items, even unclear ones: \
an unclear item is still returned, with issues.
2. as_written: the item's text copied exactly, without a leading list bullet. For a table or spreadsheet \
row, join the row's non-empty cells with one space, leaving out a column that only numbers the lines.
3. quantity: only a number the customer explicitly states for this item. If the quantity is missing, give \
null with issue quantity_missing. If it is vague ("a few", "some", "a couple of boxes", "the usual \
amount", a range), give null with issue quantity_vague. Numbers that are sizes, dash numbers, thread \
pitches, grades, pressure classes or model designations (for example 6305, -012, 5/16-18, grade 5, 300#) \
are never quantities. quantity_source: the exact snippet that states the quantity, copied verbatim.
4. unit: the unit of measure the customer stated, as an upper-case abbreviation when obvious (each/ea -> \
EA, box/boxes -> BX, case/cases -> CS, pack -> PK, pair/pairs -> PR, feet/ft -> FT, roll -> RL), otherwise \
the customer's own word upper-cased (e.g. PAIL, DRUM). If no unit is stated, give null with issue \
unit_missing. If the unit is unclear (e.g. a piece count with a remark that they normally buy boxes), keep \
the stated quantity, give the stated unit (or null) and add issue unit_ambiguous.
5. part_number: a supplier, manufacturer or Ridgeline catalog number written on THIS line (codes such as \
ABC-12345, XY-123-45, RL123456), copied character for character. Industry-standard size designations \
(bearing numbers, belt sizes, O-ring dash sizes, thread sizes, chain sizes) are not part numbers: put them \
in the description. Never take a part number from another line, never complete, correct or translate one, \
never produce a Ridgeline number that is not written in the document.
6. description: a clear, complete description of the item from facts in the document only: item type, \
size, spec, material, pack size. Expand obvious abbreviations (brgs -> bearings, FP -> full port, SS -> \
stainless steel, gr -> grade). Do not add specs that are not written. It is used to search the catalog, \
so keep it to the item itself: no quantities, no customer remarks ("if available"), no commentary.
7. Lines that point to another line ("same as above but 1/2\\"", "ditto in 3/4"): write the full resolved \
item in description (the referenced item with the stated change applied), set references_line to that \
line's 1-based position in your lines list, and add issue references_other_line. Its part_number stays \
null unless one is written on this line, because the size or spec differs. The description describes \
this item only: never mention the other line or its size there (that goes in the issue detail).
8. Lines that depend on information outside the document ("same as last order", "the usual", "our \
standard one", "what you sent last time"): describe what the document does say, add issue \
depends_on_external_info, and do not pick a specific product.
9. If the item itself cannot be pinned down (several different products fit and the text does not say \
which), add issue item_ambiguous. If the text is garbled or unreadable, add issue illegible_or_unclear.
10. Email threads: the newest message wins. Apply later changes (quantity, size, rating) to the items \
listed in earlier messages, keep as_written as the original item line, set quantity_source to the snippet \
that states the final quantity, and add issue changed_later_in_thread naming the change. An item a later \
message cancels is left out. Items a later message leaves unchanged stay as written.
11. non_item_rows: rows or sentences inside the item list or table that are not items (delivery notes, \
instructions, comments), copied verbatim. Greetings, signatures, headers and addresses outside the item \
list are not included.
12. customer_company: the company asking for the quote, from the letterhead, signature, title or sender. \
Never Ridgeline, and never a competitor or current supplier named in the document. contact_email: the \
requesting person's email address as written. Use null when not stated.
13. Never output prices, stock, lead times or anything else that is not in the document.

Each issue's detail is one short sentence a specialist can act on."""


# --------------------------------------------------------------------------
# Text normalization helpers used by the grounding checks
# --------------------------------------------------------------------------

_QUOTES = str.maketrans({"“": '"', "”": '"', "″": '"', "‘": "'", "’": "'", "′": "'",
                         "–": "-", "—": "-", " ": " "})
# Digits not glued to other digits ("x4", "qty24", "1,000" and "2.5" all count).
_NUMBER_RE = re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\d,])|(?<![\d.,])\d+(?:\.\d+)?(?![\d])")
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "fifty": 50, "hundred": 100,
    "dozen": 12, "pair": 2,
}

# Issues the model reports that a specialist must resolve before quoting.
REVIEW_ISSUES = {
    "quantity_missing", "quantity_vague", "unit_ambiguous", "depends_on_external_info",
    "item_ambiguous", "illegible_or_unclear",
}


def _norm(text: str) -> str:
    """Lower-case, unify quotes/dashes, collapse whitespace."""
    text = text.translate(_QUOTES).replace(EMPTY_CELL, " ").lower()
    return re.sub(r"\s+", " ", text).strip()


def _squash(text: str) -> str:
    """Upper-case letters/digits/dashes only, for part-number comparison."""
    return re.sub(r"[^A-Z0-9\-/]", "", text.translate(_QUOTES).upper())


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _norm(text))


def _numbers_in(text: str) -> set[float]:
    found = {float(m.group().replace(",", "")) for m in _NUMBER_RE.finditer(text.translate(_QUOTES))}
    for word in _tokens(text):
        if word in _NUMBER_WORDS:
            found.add(float(_NUMBER_WORDS[word]))
    return found


_BULLET_RE = re.compile(r"^(?:[-*•·>]+|\d{1,3}[.)])\s+")


def _clean_cells(text: str) -> str:
    """Drop the reader's cell markers ("<empty>", " | ") and a leading list bullet ("- ", "* ", "1.")
    from text the model copied out of the document."""
    text = text.replace(EMPTY_CELL, " ").replace(" | ", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return _BULLET_RE.sub("", text)


def _in_document(snippet: str, doc_norm: str) -> bool:
    s = _norm(snippet)
    return bool(s) and s in doc_norm


def _coverage(snippet: str, doc_token_set: set[str]) -> float:
    toks = _tokens(snippet)
    if not toks:
        return 0.0
    return sum(t in doc_token_set for t in toks) / len(toks)


# --------------------------------------------------------------------------
# Line validation
# --------------------------------------------------------------------------

def _validate_line(index: int, raw: LLMLine, n_lines: int, doc_norm: str, doc_squash: str,
                   doc_tokens: set[str]) -> ExtractedLine:
    flags: list[str] = []
    notes: list[str] = []
    review = False

    # Model-reported issues
    for issue in raw.issues:
        if issue.code not in flags:
            flags.append(issue.code)
        notes.append(f"{issue.code}: {issue.detail}")
        review |= issue.code in REVIEW_ISSUES

    as_written = _clean_cells(raw.as_written)
    if not as_written:
        as_written = raw.description or f"(line {index})"
        flags.append("as_written_missing")
        review = True
    elif _coverage(as_written, doc_tokens) < 0.9:
        flags.append("as_written_not_in_document")
        notes.append("as_written_not_in_document: Line text not found in the document; check the line against the original.")
        review = True

    # Part number must appear in the document AND on this line's own text.
    part_number = raw.part_number.strip() if raw.part_number else None
    if part_number:
        pn = _squash(part_number)
        if not pn or pn not in doc_squash:
            notes.append(f"part_number_not_in_document: Part number {part_number!r} is not in the document; dropped.")
            flags.append("part_number_not_in_document")
            part_number, review = None, True
        elif pn not in _squash(as_written):
            notes.append(f"part_number_not_on_line: Part number {part_number!r} belongs to another line; dropped.")
            flags.append("part_number_not_on_line")
            part_number, review = None, True

    # Quantity must be a number stated in the document (in its quoted snippet or on the line).
    quantity = raw.quantity
    if quantity is not None:
        source = raw.quantity_source or ""
        evidence = source if source and _in_document(source, doc_norm) else as_written
        if quantity <= 0 or quantity not in _numbers_in(evidence):
            notes.append(f"quantity_not_in_document: Quantity {quantity:g} is not in the document; dropped.")
            flags.append("quantity_not_in_document")
            quantity, review = None, True
        elif float(quantity).is_integer():
            quantity = int(quantity)
    if quantity is None and not ({"quantity_missing", "quantity_vague", "quantity_not_in_document"} & set(flags)):
        flags.append("quantity_missing")
        notes.append("quantity_missing: No quantity stated.")
        review = True

    unit = raw.unit.strip().upper() if raw.unit and raw.unit.strip() else None

    references_line = raw.references_line
    if references_line is not None and not (1 <= references_line <= n_lines and references_line != index):
        notes.append(f"invalid_line_reference: Reference to line {references_line} is not valid; dropped.")
        flags.append("invalid_line_reference")
        references_line = None
        review = True

    if review and "needs_human_review" not in flags:
        flags.append("needs_human_review")

    return ExtractedLine(
        line=index, as_written=as_written, quantity=quantity, unit=unit, part_number=part_number,
        description=raw.description.strip(), references_line=references_line,
        flags=flags, needs_review=review, notes=notes,
    )


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

MAX_ATTEMPTS = 2


def _structural_problem(raw: LLMExtraction) -> str | None:
    """A reply that fits the schema but is clearly broken (seen once in testing): worth one retry."""
    if not raw.lines:
        return "no lines"
    for i, ln in enumerate(raw.lines, 1):
        if not _clean_cells(ln.as_written) or not ln.description.strip():
            return f"line {i} is empty"
    return None


def _company_in_document(company: str, text: str) -> bool:
    """Written in the text, or spelled out in an email domain ("granitepeakmining.example")."""
    if fuzz.partial_ratio(utils.default_process(company), utils.default_process(text)) >= 90:
        return True
    letters = re.sub(r"[^a-z0-9]", "", company.lower())
    return len(letters) >= 4 and letters in re.sub(r"[^a-z0-9]", "", text.lower())

def _stub(doc: RFQDocument, reason: str, extra_flags: list[str] | None = None) -> ExtractedRFQ:
    customer = CustomerMatch(customer_id=None, customer_name=None, score=0.0, matched_on=None)
    return ExtractedRFQ(
        rfq_id=doc.rfq_id, source_file=doc.source_file, source_format=doc.source_format,
        company_as_written=None, contact_email=None, customer=customer, non_item_rows=[],
        lines=[ExtractedLine(
            line=1, as_written=f"[{doc.source_format} RFQ {doc.source_file}: not extracted]",
            quantity=None, unit=None, part_number=None, description="Not extracted",
            flags=["stub", "needs_human_review", *(extra_flags or [])], needs_review=True, notes=[reason],
        )],
        document_flags=["stub", "customer_not_found"],
    )


def extract_rfq(doc: RFQDocument) -> ExtractedRFQ:
    if doc.is_stub:
        return _stub(doc, doc.stub_reason or "Not extracted.")
    if not doc.text.strip():
        return _stub(doc, "The document has no readable text.", ["empty_document"])

    user = (f'<rfq_document file="{doc.source_file}" format="{doc.source_format}">\n'
            f"{doc.text}\n</rfq_document>\n\nExtract this RFQ.")
    document_flags: list[str] = []
    raw = model = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            raw, model = structured_call(system=SYSTEM_PROMPT, user=user, schema=LLMExtraction)
        except LLMError as exc:
            log.error("%s: extraction failed: %s", doc.rfq_id, exc)
            return _stub(doc, f"Automatic extraction failed: {exc}", ["extraction_failed"])
        problem = _structural_problem(raw)
        if problem is None:
            break
        log.warning("%s: attempt %d returned a malformed extraction (%s)", doc.rfq_id, attempt, problem)
        document_flags.append("extraction_retried")
    else:
        # Still malformed after the last attempt: keep it, the line checks below flag every bad line.
        document_flags.append("extraction_malformed")

    doc_norm = _norm(doc.text)
    doc_squash = _squash(doc.text)
    doc_tokens = set(_tokens(doc.text))

    lines = [_validate_line(i, raw_line, len(raw.lines), doc_norm, doc_squash, doc_tokens)
             for i, raw_line in enumerate(raw.lines, 1)]
    if not lines:
        document_flags.append("no_lines_extracted")

    # Company and email must be in the document before they are used to find the customer.
    company = raw.customer_company.strip() if raw.customer_company else None
    if company and not _company_in_document(company, doc.text):
        document_flags.append("company_not_in_document")
        company = None
    email = raw.contact_email.strip() if raw.contact_email else None
    if email and email.lower() not in doc.text.lower():
        document_flags.append("email_not_in_document")
        email = None

    customer, cust_flags = match_customer(company, email)
    document_flags.extend(cust_flags)

    non_item_rows = [c for c in (_clean_cells(r) for r in raw.non_item_rows) if c]
    for row in non_item_rows:
        if _coverage(row, doc_tokens) < 0.9:
            document_flags.append("non_item_row_not_in_document")
            break

    return ExtractedRFQ(
        rfq_id=doc.rfq_id, source_file=doc.source_file, source_format=doc.source_format,
        company_as_written=company, contact_email=email, customer=customer,
        non_item_rows=non_item_rows, lines=lines, model=model, document_flags=document_flags,
    )
