"""Settings read from the environment (.env is loaded once, never printed)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
RFQ_DIR = ROOT / "rfqs"
OUTPUT_DIR = ROOT / "outputs"
CUSTOMERS_CSV = ROOT / "customers.csv"
PRODUCTS_CSV = ROOT / "products.csv"
CROSS_REFERENCE_CSV = ROOT / "cross_reference.csv"

load_dotenv(ROOT / ".env")

DEFAULT_MODEL = "claude-sonnet-5-5"


@dataclass(frozen=True)
class Settings:
    provider: str
    model: str
    inference_geo: str
    effort: str
    customer_match_threshold: float
    match_confidence_threshold: float
    log_level: str


def get_settings() -> Settings:
    return Settings(
        provider=(os.getenv("LLM_PROVIDER") or "anthropic").strip().lower(),
        model=(os.getenv("LLM_MODEL") or DEFAULT_MODEL).strip(),
        # Every request is pinned to US inference (data must stay in the US).
        inference_geo="us",
        effort=(os.getenv("LLM_EFFORT") or "medium").strip().lower(),
        customer_match_threshold=float(os.getenv("CUSTOMER_MATCH_THRESHOLD") or 85),
        # A matched line below this confidence is flagged needs_review.
        match_confidence_threshold=float(os.getenv("MATCH_CONFIDENCE_THRESHOLD") or 0.8),
        log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper(),
    )


def setup_logging() -> None:
    logging.basicConfig(
        level=get_settings().log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
