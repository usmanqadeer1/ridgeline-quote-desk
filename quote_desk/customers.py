"""Find the customer in customers.csv with RapidFuzz (deterministic, no LLM)."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache

from rapidfuzz import fuzz, process, utils

from .config import CUSTOMERS_CSV, get_settings
from .schemas import CustomerMatch

# Email domains that are never the customer (our own inbox, free mail).
_IGNORED_DOMAINS = {"ridgelinesupply", "gmail", "yahoo", "outlook", "hotmail", "aol", "icloud"}


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@lru_cache(maxsize=1)
def load_customers() -> tuple[Customer, ...]:
    with open(CUSTOMERS_CSV, newline="", encoding="utf-8") as fh:
        return tuple(
            Customer(r["customer_id"].strip(), r["name"].strip(), r["region"].strip(), r["pricing_tier"].strip())
            for r in csv.DictReader(fh)
        )


def _squash(text: str) -> str:
    """Lower-case letters and digits only: 'Mesa Fabrication' -> 'mesafabrication'."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _domain_stem(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    labels = email.rsplit("@", 1)[1].lower().split(".")
    # "mail.mesafab.example" -> "mesafab": the label before the TLD
    stem = labels[-2] if len(labels) >= 2 else labels[0]
    if len(stem) < 4 or stem in _IGNORED_DOMAINS:
        return None
    return stem


def match_customer(company: str | None, email: str | None) -> tuple[CustomerMatch, list[str]]:
    """Return the best customers.csv match and any flags about it."""
    customers = load_customers()
    threshold = get_settings().customer_match_threshold
    names = {c.customer_id: c.name for c in customers}
    flags: list[str] = []

    by_company = None
    if company:
        hit = process.extractOne(company, names, scorer=fuzz.WRatio, processor=utils.default_process)
        if hit:
            _, score, cid = hit
            by_company = (cid, float(score))

    by_domain = None
    stem = _domain_stem(email)
    if stem:
        squashed = {cid: _squash(n) for cid, n in names.items()}
        hit = process.extractOne(stem, squashed, scorer=fuzz.partial_ratio)
        if hit:
            _, score, cid = hit
            by_domain = (cid, float(score))

    good = [(cid, s, how) for how, m in (("company", by_company), ("email_domain", by_domain))
            if m for cid, s in [m] if s >= threshold]

    if not good:
        flags.append("customer_not_found")
        best = max((m for m in (by_company, by_domain) if m), key=lambda m: m[1], default=None)
        return CustomerMatch(customer_id=None, customer_name=None,
                             score=round(best[1] / 100, 3) if best else 0.0, matched_on=None), flags

    if len({cid for cid, _, _ in good}) > 1:
        flags.append("customer_conflict")  # company name and email domain point to different customers

    cid, score, how = max(good, key=lambda g: (g[2] == "company", g[1]))
    return CustomerMatch(customer_id=cid, customer_name=names[cid], score=round(score / 100, 3), matched_on=how), flags
