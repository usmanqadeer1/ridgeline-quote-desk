"""Catalog and cross-reference data, plus the text normalization used to compare descriptions.

Prices are never loaded: list_price is skipped when products.csv is read, so no
price can reach a match, a prompt or an output file. Pricing and stock come
from the existing systems after a specialist approves the draft.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

from .config import CROSS_REFERENCE_CSV, PRODUCTS_CSV


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    status: str               # active | discontinued
    replaced_by: str | None

    @property
    def is_active(self) -> bool:
        return self.status == "active"


@dataclass(frozen=True)
class CrossRef:
    competitor: str
    competitor_part_number: str
    ridgeline_part_number: str
    notes: str
    last_verified: date | None


def _clean_pn(text: str) -> str:
    return re.sub(r"\s+", "", text or "").upper()


@lru_cache(maxsize=1)
def load_products() -> dict[str, Product]:
    products: dict[str, Product] = {}
    with open(PRODUCTS_CSV, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            # Only these columns are read; list_price is deliberately ignored.
            pn = _clean_pn(r["part_number"])
            products[pn] = Product(
                part_number=pn,
                description=r["description"].strip(),
                category=r["category"].strip(),
                unit=r["unit"].strip().upper(),
                status=r["status"].strip().lower(),
                replaced_by=_clean_pn(r["replaced_by"]) or None,
            )
    return products


@lru_cache(maxsize=1)
def load_cross_reference() -> dict[str, tuple[CrossRef, ...]]:
    """Competitor part number -> every row for it (duplicates are kept so conflicts can be seen)."""
    rows: dict[str, list[CrossRef]] = {}
    with open(CROSS_REFERENCE_CSV, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            verified = r["last_verified"].strip()
            ref = CrossRef(
                competitor=r["competitor"].strip(),
                competitor_part_number=_clean_pn(r["competitor_part_number"]),
                ridgeline_part_number=_clean_pn(r["ridgeline_part_number"]),
                notes=r["notes"].strip(),
                last_verified=date.fromisoformat(verified) if verified else None,
            )
            rows.setdefault(ref.competitor_part_number, []).append(ref)
    return {k: tuple(v) for k, v in rows.items()}


def resolve_replacement(part_number: str) -> tuple[Product | None, list[str]]:
    """Follow replaced_by until an active part. Returns (final product, chain of part numbers)."""
    products = load_products()
    chain = [part_number]
    product = products.get(part_number)
    while product and not product.is_active and product.replaced_by and product.replaced_by not in chain:
        chain.append(product.replaced_by)
        product = products.get(product.replaced_by)
    return product, chain


def searchable_products() -> list[Product]:
    """Products a description search may return: discontinued items that have a replacement are hidden
    (their replacement is listed instead)."""
    return [p for p in load_products().values() if p.is_active or not p.replaced_by]


# --------------------------------------------------------------------------
# Text normalization shared by the request side and the catalog side
# --------------------------------------------------------------------------

_CHARS = str.maketrans({"“": '"', "”": '"', "″": '"', "‘": "'", "’": "'",
                        "′": "'", "–": "-", "—": "-", "°": " deg ", " ": " "})
_SIZE_WORDS = {"xs": "xs", "s": "s", "small": "s", "m": "m", "medium": "m", "l": "l", "large": "l",
               "xl": "xl", "x-large": "xl", "xlarge": "xl", "extra large": "xl", "extra-large": "xl",
               "xxl": "xxl", "xx-large": "xxl"}
_RULES: list[tuple[re.Pattern[str], str]] = [
    # mixed numbers: "1-1/2", "1 1/2" -> "1_1/2"
    (re.compile(r"(?<![\d/])(\d+)[\s-]+(\d+/\d+)"), r"\1_\2"),
    # inches are implied: 1/2", 1/2 in, 1/2 inch -> 1/2
    (re.compile(r'(\d)\s*(?:"|\binch(?:es)?\b|\bin\b\.?)'), r"\1 "),
    (re.compile(r"(\d)\s*(?:ft|feet|foot)\b"), r"\1ft"),
    (re.compile(r"(\d)\s*(?:gal|gallons?)\b"), r"\1gal"),
    (re.compile(r"(\d)\s*(?:#|lbs?\b|pounds?\b)"), r"\1lb"),
    (re.compile(r"(\d)\s*(?:degrees?|deg)\b"), r"\1deg"),
    (re.compile(r"(\d)\s*-?\s*phase\b"), r"\1phase"),
    (re.compile(r"(\d)\s*(hp|rpm|micron|mil|oz|psi|ml|grit|teeth|ton|vac)\b"), r"\1\2"),
    (re.compile(r"\b(?:gr|grade)\.?\s*(\d+)"), r"grade\1"),
    (re.compile(r"\b(merv|aw|iso|nrr|nlgi|type)\s*#?\s*(\d+)"), r"\1\2"),
    (re.compile(r"\bsize\s+(extra[\s-]large|xx-large|x-large|xlarge|large|medium|small|xxl|xl|xs|l|m|s)\b"),
     lambda m: "size_" + _SIZE_WORDS[re.sub(r"\s+", "-", m.group(1))]),
]
_SYNONYMS = {"bolt": "screw", "brg": "bearing", "hyd": "hydraulic", "ss": "stainless", "fp": "full",
             "elbows": "elbow", "pushin": "push", "nitril": "nitrile", "buna-n": "buna"}
_STOPWORDS = {
    "and", "or", "the", "of", "with", "for", "to", "in", "on", "at", "by", "per", "x", "a", "an", "as",
    "item", "items", "part", "number", "customer", "accepts", "accept", "equivalent", "product", "stated",
    "given", "description", "same", "order", "unknown", "specified", "not", "no", "other", "further",
    "request", "requested", "requests", "available", "if", "inch", "long", "length", "size", "class",
    "pressure", "rating", "spec", "line", "approx", "approximately", "only", "this", "that", "is",
    "type", "unspecified", "unclear", "generic", "whatever", "have",
}


def normalize(text: str) -> str:
    text = (text or "").translate(_CHARS).lower()
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text


def _stem(word: str) -> str:
    word = _SYNONYMS.get(word, word)
    if word.isalpha() and len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return _SYNONYMS.get(word, word)


def tokens(text: str) -> list[str]:
    """Normalized tokens; hyphens split ("6204-2rs" -> "6204", "2rs"), fractions and decimals stay whole."""
    out: list[str] = []
    for raw in re.split(r"[^a-z0-9/._]+", normalize(text)):
        tok = raw.strip("._/")
        if len(tok) < 2 and not tok.isdigit():
            continue
        tok = _stem(tok)
        if tok and tok not in _STOPWORDS:
            out.append(tok)
    return out


def is_size_token(tok: str) -> bool:
    return tok.startswith("size_") or any(ch.isdigit() for ch in tok)


def squashed(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize(text))


@lru_cache(maxsize=1)
def catalog_vocabulary() -> frozenset[str]:
    vocab: set[str] = set()
    for p in load_products().values():
        vocab.update(tokens(p.description))
    return frozenset(vocab)


_PACK_RE = re.compile(r"\b(?:box|pack|case|pkg|bag|carton) of (\d+)\b", re.IGNORECASE)


def pack_size(product: Product) -> int | None:
    """How many pieces one catalog unit holds, when the description says ("box of 100")."""
    m = _PACK_RE.search(product.description)
    return int(m.group(1)) if m else None
