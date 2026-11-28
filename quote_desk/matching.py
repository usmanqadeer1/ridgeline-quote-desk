"""Match extracted lines to Ridgeline part numbers, with a confidence score on every match.

Order, first hit wins:
  1. ridgeline_part_number  the line carries a Ridgeline number that is in the catalog  -> 1.0
  2. cross_reference        the line's competitor number is in the cross-reference sheet -> 0.95 minus
                            penalties for the sheet's own warnings (notes, stale or missing
                            verification, duplicate rows) and for sizes that disagree with the line
  3. description            code-only search of the catalog: every size on the line must appear
                            exactly in the candidate, then word coverage picks a unique winner
  4. llm                    Claude picks from the top 10 catalog candidates, or says ambiguous /
                            not carried; it can only answer with a part number from that list

After a match: a discontinued part is swapped for its replacement (flag discontinued_replaced) and
the quantity is converted to the catalog unit. Prices are never loaded.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Literal, Optional

from pydantic import BaseModel, Field, create_model
from rapidfuzz import fuzz

from .catalog import (CrossRef, Product, catalog_vocabulary, is_size_token, load_cross_reference, load_products,
                      pack_size, resolve_replacement, searchable_products, tokens)
from .config import get_settings
from .llm import LLMError, structured_call
from .review import finalize, parse_keyed
from .schemas import ExtractedLine, ExtractedRFQ, QuoteDraft, QuoteLine

log = logging.getLogger(__name__)

RL_PART_RE = re.compile(r"^RL\d{6}$")

# Extraction issues that mean the item itself is unknown: matching would be a guess, so it is skipped.
# Quantity/unit issues do not change what the item is, so those lines are still matched (and stay in review).
ITEM_UNKNOWN_FLAGS = {"depends_on_external_info", "illegible_or_unclear", "as_written_missing", "stub"}
# The RFQ leaves a spec open: a match is only a suggestion, capped below the review threshold.
ITEM_VAGUE_FLAGS = {"item_ambiguous"}
ITEM_VAGUE_CAP = 0.6

XREF_BASE = 0.95
LLM_CONFIDENCE = {"high": 0.8, "medium": 0.65, "low": 0.5}
MIN_COVERAGE = 0.75     # share of the line's words a description match must find in the candidate
MIN_MARGIN = 0.1        # lead over the runner-up a description match needs to be unique
MAX_UNKNOWN_WORDS = 0.34  # above this share of words no catalog item uses, the item is probably not ours
TOP_K = 10


@dataclass
class Match:
    part_number: str | None = None
    method: str | None = None
    confidence: float | None = None
    flags: list[str] = field(default_factory=list)
    details: dict[str, str] = field(default_factory=dict)   # flag -> one-sentence explanation
    info: list[str] = field(default_factory=list)           # facts for the note that need no action
    conf_reasons: list[str] = field(default_factory=list)   # why confidence is below 1.0
    trace: list[str] = field(default_factory=list)          # how the line was matched, step by step

    def flag(self, name: str, detail: str | None = None) -> None:
        if name not in self.flags:
            self.flags.append(name)
        if detail and name not in self.details:
            self.details[name] = detail


# --------------------------------------------------------------------------
# Description search (plain code)
# --------------------------------------------------------------------------

@lru_cache(maxsize=None)
def _product_tokens(part_number: str) -> tuple[frozenset[str], frozenset[str]]:
    """(tokens, adjacent-token joins) of a catalog description. The joins let "6206zz" on a line match
    "6206-ZZ" in the catalog, and only as whole neighbouring tokens ("5hp" never matches "1.5 hp")."""
    toks = tokens(load_products()[part_number].description)
    return frozenset(toks), frozenset(a + b for a, b in zip(toks, toks[1:]))


def _has_size(tok: str, cand_tokens: frozenset[str], cand_joined: frozenset[str]) -> bool:
    return tok in cand_tokens or tok in cand_joined


@dataclass
class Scored:
    product: Product
    sizes_ok: bool
    coverage: float
    fuzzy: float


def _line_query(line: ExtractedLine) -> tuple[list[str], list[str]]:
    """(size tokens, word tokens) of the line's description, part number removed, words kept only when the
    catalog uses them (a word no product uses cannot tell products apart)."""
    text = line.description
    if line.part_number:
        text = re.sub(re.escape(line.part_number), " ", text, flags=re.IGNORECASE)
    toks = list(dict.fromkeys(tokens(text)))
    vocab = catalog_vocabulary()
    sizes = [t for t in toks if is_size_token(t)]
    words = [t for t in toks if not is_size_token(t) and t in vocab]
    return sizes, words


def _content_words(line: ExtractedLine) -> list[str]:
    text = line.description
    if line.part_number:
        text = re.sub(re.escape(line.part_number), " ", text, flags=re.IGNORECASE)
    return [t for t in tokens(text) if not is_size_token(t)]


def score_catalog(line: ExtractedLine) -> list[Scored]:
    sizes, words = _line_query(line)
    query = sizes + words
    out = []
    for p in searchable_products():
        cand_tokens, cand_sq = _product_tokens(p.part_number)
        sizes_ok = all(_has_size(s, cand_tokens, cand_sq) for s in sizes)
        hits = sum(1 for w in words if w in cand_tokens) + sum(1 for s in sizes if _has_size(s, cand_tokens, cand_sq))
        coverage = hits / len(query) if query else 0.0
        fuzzy = fuzz.token_set_ratio(" ".join(query), " ".join(sorted(cand_tokens))) / 100 if query else 0.0
        out.append(Scored(p, sizes_ok, coverage, fuzzy))
    out.sort(key=lambda s: (s.sizes_ok, s.coverage, s.fuzzy), reverse=True)
    return out


def match_by_description(line: ExtractedLine, ranked: list[Scored], m: Match) -> bool:
    sizes, words = _line_query(line)
    if not words and not sizes:
        m.trace.append("description: no words the catalog uses")
        return False
    content = _content_words(line)
    unknown = [w for w in content if w not in catalog_vocabulary()]
    if content and len(unknown) / len(content) > MAX_UNKNOWN_WORDS:
        m.trace.append(f"description: most words are ones no catalog item uses {unknown}")
        return False
    passing = [s for s in ranked if s.sizes_ok and s.coverage >= MIN_COVERAGE]
    if not passing:
        best = ranked[0]
        m.trace.append(f"description: no candidate has every size {sizes} and >= {MIN_COVERAGE:.0%} of the words "
                       f"(best {best.product.part_number} coverage {best.coverage:.2f}, sizes_ok={best.sizes_ok})")
        return False
    top = passing[0]
    runner = next((s for s in ranked[1:] if s.sizes_ok and s.product is not top.product), None)
    margin = top.coverage - (runner.coverage if runner else 0.0)
    if runner and margin < MIN_MARGIN:
        m.trace.append(f"description: tie between {top.product.part_number} ({top.coverage:.2f}) and "
                       f"{runner.product.part_number} ({runner.coverage:.2f})")
        return False
    if sizes:
        conf = min(0.9, 0.65 + 0.25 * top.coverage) - (0.05 if margin < 0.25 else 0.0)
        if top.coverage < 1:
            m.conf_reasons.append(f"description matches {top.coverage:.0%} of the words")
        if margin < 0.25:
            m.conf_reasons.append(f"close runner-up {runner.product.part_number}")
    else:  # no size on the line: weaker evidence, always below the review threshold
        conf = min(0.75, 0.5 + 0.25 * top.coverage)
        m.conf_reasons.append("matched on words only, the line states no size")
    m.part_number, m.method, m.confidence = top.product.part_number, "description", round(conf, 2)
    m.trace.append(f"description: {top.product.part_number} sizes {sizes} all present, coverage {top.coverage:.2f}, "
                   f"lead {margin:.2f} -> {m.confidence}")
    return True


# --------------------------------------------------------------------------
# Cross-reference
# --------------------------------------------------------------------------

def _xref_confidence(ref: CrossRef, line: ExtractedLine, target: Product, m: Match) -> float:
    conf = XREF_BASE
    note = ref.notes.lower()
    if note:
        detail = f"Cross-reference sheet says \"{ref.notes}\" for {ref.competitor_part_number} -> {target.part_number}."
        if "close sub" in note:
            conf -= 0.2
            m.flag("xref_close_substitute", detail + " It is a substitute, not an equivalent; tell the customer.")
        elif "pkg qty" in note or "package" in note:
            conf -= 0.2
            m.flag("xref_pkg_qty_differs", detail + " Check the quantity per package.")
        else:
            conf -= 0.1
            m.flag("xref_note", detail)
        m.conf_reasons.append(f"cross-reference note \"{ref.notes}\"")
    if ref.last_verified is None:
        conf -= 0.05
        m.conf_reasons.append("cross-reference row never verified")
    elif (date.today() - ref.last_verified).days > 3 * 365:
        conf -= 0.05
        m.conf_reasons.append(f"cross-reference last verified {ref.last_verified.isoformat()}")
    # The line's own sizes must agree with the catalog item the sheet points to.
    sizes, _ = _line_query(line)
    cand_tokens, cand_joined = _product_tokens(target.part_number)
    missing = [s for s in sizes if not _has_size(s, cand_tokens, cand_joined)]
    if missing:
        conf -= 0.3
        m.flag("xref_size_mismatch", f"Cross-reference points to {target.part_number} ({target.description}), "
                                     f"which does not match the RFQ's size {', '.join(missing)}.")
        m.conf_reasons.append("sizes disagree with the cross-reference target")
    return round(max(conf, 0.1), 2)


def match_by_cross_reference(line: ExtractedLine, m: Match) -> bool:
    if not line.part_number:
        return False
    refs = load_cross_reference().get(re.sub(r"\s+", "", line.part_number).upper())
    if not refs:
        m.trace.append(f"cross-reference: {line.part_number} not in the sheet")
        return False
    products = load_products()
    targets = [r for r in refs if r.ridgeline_part_number in products]
    if len(targets) < len(refs):
        m.flag("xref_target_missing", f"Cross-reference for {line.part_number} points to a part number "
                                      "that is not in the catalog.")
    if not targets:
        m.trace.append("cross-reference: every target is missing from the catalog")
        return False

    if len({r.ridgeline_part_number for r in targets}) > 1:
        # Duplicate rows that disagree: let the line's sizes decide, if they can.
        options = ", ".join(r.ridgeline_part_number for r in targets)
        sizes, _ = _line_query(line)
        fits = [r for r in targets
                if sizes and all(_has_size(s, *_product_tokens(r.ridgeline_part_number)) for s in sizes)]
        if len(fits) != 1:
            m.flag("xref_conflict", f"Cross-reference has conflicting rows for {line.part_number} ({options}).")
            m.trace.append(f"cross-reference: conflicting rows {options}, description cannot decide")
            return False
        m.flag("xref_conflict", f"Cross-reference has conflicting rows for {line.part_number} ({options}); "
                                f"the RFQ's sizes fit {fits[0].ridgeline_part_number}.")
        m.conf_reasons.append("conflicting cross-reference rows")
        ref, conf_cap = fits[0], 0.7
    else:
        ref, conf_cap = targets[0], 1.0

    target = products[ref.ridgeline_part_number]
    conf = min(conf_cap, _xref_confidence(ref, line, target, m))
    m.part_number, m.method, m.confidence = target.part_number, "cross_reference", conf
    m.trace.append(f"cross-reference: {ref.competitor} {ref.competitor_part_number} -> {target.part_number} "
                   f"(notes={ref.notes or '-'}, verified={ref.last_verified or 'never'}) -> {conf}")
    return True


# --------------------------------------------------------------------------
# LLM fallback
# --------------------------------------------------------------------------

LLM_SYSTEM = """\
You match one line of a customer's request for quote to Ridgeline Industrial Supply's catalog. A search \
found up to 10 candidate catalog items. Decide:
- match: exactly one candidate is the same product the customer asked for: same item type, and every \
size, rating, material, grade and spec the customer stated agrees with it.
- ambiguous: two or more candidates fit and the request does not say which (for example a spec that \
tells them apart is missing). Do not pick one.
- not_carried: no candidate is the same product. A similar item with a different size, rating, material \
or type is not a match; say not_carried.
Answer only with a part number from the candidate list, or null. certainty is high only when the request \
states enough to rule out every other candidate.
reason: one short sentence (under 25 words) a quote specialist can act on, about the requested item: for \
match, what identifies it; for ambiguous, which spec is missing and which items it is between; for \
not_carried, that Ridgeline does not stock this kind of item. Never describe or count the candidate list."""


def match_by_llm(line: ExtractedLine, ranked: list[Scored], m: Match) -> bool:
    candidates = [s.product for s in ranked[:TOP_K]]
    if not candidates:
        return False
    numbers = tuple(p.part_number for p in candidates)
    pick_model = create_model(
        "CatalogPick",
        decision=(Literal["match", "ambiguous", "not_carried"], ...),
        part_number=(Optional[Literal[numbers]],
                     Field(description="A candidate's part number when decision is match, else null.")),
        certainty=(Literal["high", "medium", "low"], ...),
        reason=(str, ...),
    )
    listing = "\n".join(f"- {p.part_number} | {p.description} | sold per {p.unit}" for p in candidates)
    user = (f"Requested line (as written): {line.as_written}\n"
            f"Description: {line.description}\n"
            f"Customer's part number: {line.part_number or 'none'}\n"
            f"Customer's unit: {line.unit or 'not stated'}\n\n"
            f"Candidates:\n{listing}")
    try:
        pick, _ = structured_call(system=LLM_SYSTEM, user=user, schema=pick_model, max_tokens=4000)
    except LLMError as exc:
        m.flag("llm_error", f"Automatic matching failed ({exc}); identify the item.")
        m.trace.append(f"llm: error {exc}")
        return False

    m.trace.append(f"llm: {pick.decision} {pick.part_number or ''} ({pick.certainty}) - {pick.reason}")
    if pick.decision == "match":
        if pick.part_number not in numbers:   # the schema already forbids this; checked again in code
            m.flag("llm_invalid_choice", "The model answered with a part outside the candidate list; ignored.")
            return False
        m.part_number, m.method = pick.part_number, "llm"
        m.confidence = LLM_CONFIDENCE[pick.certainty]
        if pick.certainty != "high":
            m.conf_reasons.append(f"picked by the LLM with {pick.certainty} certainty")
        m.info.append(f"Matched by LLM: {pick.reason}")
        return True
    if pick.decision == "not_carried":
        # Keep only the claim about the item; anything after ";" tends to talk about the search results.
        m.flag("not_carried", pick.reason.split(";")[0].strip().rstrip(".") + ".")
    else:
        m.flag("ambiguous_match", pick.reason)
    return False


# --------------------------------------------------------------------------
# After a match: replacement and unit
# --------------------------------------------------------------------------

def apply_replacement(m: Match) -> Product | None:
    product, chain = resolve_replacement(m.part_number)
    if len(chain) > 1 and product is not None and product.is_active:
        m.flag("discontinued_replaced", f"{chain[0]} is discontinued; quoted its replacement {product.part_number}. "
                                        "Tell the customer about the substitution.")
        m.trace.append(f"replacement: {' -> '.join(chain)}")
        m.part_number = product.part_number
        return product
    if product is not None and not product.is_active:
        m.flag("discontinued_no_replacement", f"{product.part_number} is discontinued with no replacement.")
    return product


_UNIT_ALIASES = {
    "EA": "EA", "EACH": "EA", "PC": "EA", "PCS": "EA", "PIECE": "EA", "PIECES": "EA", "UNIT": "EA",
    "BX": "BX", "BOX": "BX", "BOXES": "BX", "CS": "CS", "CASE": "CS", "CASES": "CS",
    "PK": "PK", "PACK": "PK", "PACKS": "PK", "PKG": "PK", "PR": "PR", "PAIR": "PR", "PAIRS": "PR", "PRS": "PR",
    "FT": "FT", "FEET": "FT", "FOOT": "FT", "RL": "RL", "ROLL": "RL", "ROLLS": "RL",
}
# A container the customer names that we sell as one each (one pail = one EA).
_CONTAINER_UNITS = {"PAIL", "DRUM", "CAN", "BOTTLE", "TUBE", "CARTRIDGE", "JUG", "KIT", "SET", "BAG"}


def convert_unit(line: ExtractedLine, product: Product, m: Match) -> tuple[float | int | None, str | None]:
    qty, cust = line.quantity, (line.unit or "").upper() or None
    cat = product.unit
    if "unit_ambiguous" in line.flags:
        m.info.append(f"Catalog sells {product.part_number} per {cat}.")
        return qty, cust
    if cust is None:
        m.trace.append(f"unit: none stated -> catalog unit {cat}")
        return qty, cat
    canon = _UNIT_ALIASES.get(cust)
    if canon == cat:
        return qty, cat
    if canon is None and cust in _CONTAINER_UNITS and cat == "EA":
        m.info.append(f"Customer unit {cust} quoted as EA (one {cust.lower()} each).")
        m.trace.append(f"unit: {cust} -> EA")
        return qty, "EA"
    n = pack_size(product)
    if canon == "EA" and cat in {"BX", "PK", "CS"} and n:
        if qty is not None and qty % n == 0:
            new_qty = int(qty // n)
            m.flag("unit_converted", f"Converted {qty:g} EA to {new_qty} {cat} ({cat} of {n}).")
            m.trace.append(f"unit: {qty:g} EA -> {new_qty} {cat}")
            return new_qty, cat
        m.flag("unit_conversion_not_exact", f"{qty if qty is not None else '?'} EA is not a whole number of "
                                            f"{cat} of {n}; quantity kept as written.")
        return qty, cust
    m.flag("unit_mismatch", f"Customer unit {cust} does not match catalog unit {cat}; quantity kept as written.")
    return qty, cust


# --------------------------------------------------------------------------
# One line, one RFQ
# --------------------------------------------------------------------------

def match_line(line: ExtractedLine, use_llm: bool = True) -> tuple[QuoteLine, Match]:
    m = Match()
    products = load_products()
    item_unknown = bool(ITEM_UNKNOWN_FLAGS & set(line.flags))

    pn = re.sub(r"\s+", "", line.part_number or "").upper()
    done = False
    # 1. Ridgeline part number written on the line
    if pn and RL_PART_RE.match(pn):
        if pn in products:
            m.part_number, m.method, m.confidence = pn, "ridgeline_part_number", 1.0
            m.trace.append(f"ridgeline part number: {pn} is in the catalog -> 1.0")
            done = True
        else:
            m.flag("unknown_ridgeline_part", f"{pn} looks like a Ridgeline part number but is not in the catalog.")
            m.trace.append(f"ridgeline part number: {pn} not in the catalog")
    # 2. Cross-reference (a written part number is evidence even when the description is vague)
    if not done:
        done = match_by_cross_reference(line, m)

    if not done:
        if item_unknown:
            m.trace.append("skipped description/LLM matching: the RFQ does not identify the item "
                           f"({', '.join(sorted(ITEM_UNKNOWN_FLAGS & set(line.flags)))})")
        elif not _content_words(line) and not _line_query(line)[0]:
            m.flag("no_usable_description")
            m.trace.append("skipped: no usable description")
        else:
            ranked = score_catalog(line)
            done = match_by_description(line, ranked, m)
            if not done and use_llm:
                done = match_by_llm(line, ranked, m)
            if not done and not ({"not_carried", "ambiguous_match", "llm_error"} & set(m.flags)):
                m.flag("no_match")

    quantity, unit = line.quantity, line.unit
    if done and ITEM_VAGUE_FLAGS & set(line.flags) and m.method != "ridgeline_part_number" \
            and m.confidence > ITEM_VAGUE_CAP:
        m.confidence = ITEM_VAGUE_CAP
        m.conf_reasons.append("the RFQ leaves a spec open")
        m.trace.append(f"capped at {ITEM_VAGUE_CAP}: RFQ flagged item_ambiguous")
    if done:
        product = apply_replacement(m)
        if product is not None:
            if "discontinued_replaced" in m.flags:
                m.confidence = round(min(m.confidence, 0.9), 2)
            quantity, unit = convert_unit(line, product, m)

    extraction_details = parse_keyed(line.notes)
    flags, needs_review, note = finalize(
        flags=list(line.flags) + m.flags,
        details={**extraction_details, **m.details},
        info=m.info,
        part_number=m.part_number,
        confidence=m.confidence,
        threshold=get_settings().match_confidence_threshold,
        conf_reasons=m.conf_reasons,
    )
    return QuoteLine(
        line=line.line, as_written=line.as_written, quantity=quantity, unit=unit,
        ridgeline_part_number=m.part_number, match_method=m.method, confidence=m.confidence,
        needs_review=needs_review, flags=flags, note=note,
    ), m


def stub_line(line: ExtractedLine) -> QuoteLine:
    """A line extraction could not produce (photo, failed call): passed through for manual entry."""
    reason = line.notes[0] if line.notes else None   # the reader's / extractor's reason, e.g. "Photo RFQ: ..."
    flags, _, note = finalize(flags=list(line.flags), details={"stub": reason} if reason else {}, info=[],
                              part_number=None, confidence=None, threshold=1.0, conf_reasons=[])
    return QuoteLine(line=line.line, as_written=line.as_written, quantity=None, unit=None,
                     ridgeline_part_number=None, match_method=None, confidence=None, needs_review=True,
                     flags=flags, note=note)


def match_rfq(extracted: ExtractedRFQ, use_llm: bool = True) -> tuple[QuoteDraft, list[Match]]:
    lines, traces = [], []
    for line in extracted.lines:
        if "stub" in line.flags:
            lines.append(stub_line(line))
            traces.append(Match(trace=["stub: not extracted, nothing to match"]))
            continue
        quote_line, m = match_line(line, use_llm=use_llm)
        lines.append(quote_line)
        traces.append(m)
    draft = QuoteDraft(
        rfq_id=extracted.rfq_id, customer_id=extracted.customer.customer_id,
        customer_name=extracted.customer.customer_name, lines=lines, non_item_rows=extracted.non_item_rows,
    )
    return draft, traces
