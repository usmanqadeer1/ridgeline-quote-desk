"""End-to-end pipeline: RFQ file -> text -> extracted lines -> matched draft quote in outputs/.

    python -m quote_desk                          # every file in rfqs/
    python quote_desk/pipeline.py                 # same thing, running this file directly
    python -m quote_desk rfqs/rfq_01_email.txt    # selected files
    python -m quote_desk --no-llm                 # code-only matching (extraction still uses Claude)

For each RFQ it writes:
  outputs/<rfq_id>.json             the draft quote a specialist reviews (check_submission.py format)
  outputs/extraction/<rfq_id>.json  the validated extraction, kept for debugging and evaluation

A line needs review when it has any flag, has no part number, or its confidence is below
MATCH_CONFIDENCE_THRESHOLD (0.8). Nothing is sent to a customer: every draft is approved by a person.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

if __name__ == "__main__" and not __package__:
    # Run as a file (python quote_desk/pipeline.py, or the editor's Run button): make the
    # package importable so the relative imports below work.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "quote_desk"

from .config import OUTPUT_DIR, RFQ_DIR, get_settings, setup_logging
from .extraction import extract_rfq
from .matching import match_rfq
from .readers import read_rfq
from .schemas import QuoteDraft, QuoteLine

log = logging.getLogger(__name__)

EXTRACTION_SUBDIR = "extraction"


def process_rfq(path: Path, out_dir: Path = OUTPUT_DIR, use_llm: bool = True) -> QuoteDraft:
    """Run one RFQ through the pipeline and write its files. Never raises: a failure becomes a
    single-line draft flagged for manual entry, so one bad file never stops the batch."""
    try:
        extracted = extract_rfq(read_rfq(path))
        (out_dir / EXTRACTION_SUBDIR).mkdir(parents=True, exist_ok=True)
        (out_dir / EXTRACTION_SUBDIR / f"{extracted.rfq_id}.json").write_text(
            extracted.model_dump_json(indent=2), encoding="utf-8")
        draft, _ = match_rfq(extracted, use_llm=use_llm)
    except Exception as exc:  # noqa: BLE001 - keep the batch going, surface the error on the draft
        log.exception("%s: pipeline failed", path.name)
        draft = QuoteDraft(rfq_id=path.stem, customer_id=None, customer_name=None, lines=[QuoteLine(
            line=1, as_written=f"[{path.name}: not processed]", quantity=None, unit=None,
            ridgeline_part_number=None, match_method=None, confidence=None, needs_review=True,
            flags=["pipeline_error"], note=f"Automatic processing failed ({type(exc).__name__}); key this RFQ in by hand.",
        )])
    (out_dir / f"{draft.rfq_id}.json").write_text(draft.model_dump_json(indent=2), encoding="utf-8")
    return draft


def print_draft(draft: QuoteDraft) -> None:
    review = sum(ln.needs_review for ln in draft.lines)
    print(f"\n{draft.rfq_id}  customer={draft.customer_id or '-'} {draft.customer_name or ''}  "
          f"lines={len(draft.lines)}  review={review}")
    for ln in draft.lines:
        conf = "-" if ln.confidence is None else f"{ln.confidence:.2f}"
        qty = "-" if ln.quantity is None else f"{ln.quantity:g}"
        print(f"  {ln.line:>2} {'REVIEW' if ln.needs_review else 'ok':<6} {ln.ridgeline_part_number or '-':<9} "
              f"{ln.match_method or '-':<21} {conf:<4} {qty:>5} {ln.unit or '-':<4} | {ln.as_written[:45]}")
        if ln.flags:
            print(f"{'':10}flags: {', '.join(ln.flags)}")
        if ln.note:
            print(f"{'':10}note:  {ln.note}")
    for row in draft.non_item_rows:
        print(f"{'':10}non-item row: {row}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, help="RFQ files (default: everything in rfqs/)")
    parser.add_argument("--no-llm", action="store_true", help="skip the LLM matching fallback")
    parser.add_argument("--out", type=Path, default=OUTPUT_DIR, help="output folder (default: outputs/)")
    args = parser.parse_args(argv)

    setup_logging()
    s = get_settings()
    print(f"model={s.model} inference_geo={s.inference_geo} review threshold={s.match_confidence_threshold} "
          f"llm matching fallback={'off' if args.no_llm else 'on'}")
    files = args.files or sorted(p for p in RFQ_DIR.iterdir() if p.is_file() and not p.name.startswith("."))
    args.out.mkdir(parents=True, exist_ok=True)

    n_lines = n_matched = n_review = n_failed = 0
    for path in files:
        draft = process_rfq(path, args.out, use_llm=not args.no_llm)
        print_draft(draft)
        n_lines += len(draft.lines)
        n_matched += sum(ln.ridgeline_part_number is not None for ln in draft.lines)
        n_review += sum(ln.needs_review for ln in draft.lines)
        n_failed += any("pipeline_error" in ln.flags for ln in draft.lines)

    print(f"\n{len(files)} RFQs, {n_lines} lines: {n_matched} matched, {n_review} need review, "
          f"{n_lines - n_review} ready as drafted. Written to {args.out}")
    return 1 if n_failed else 0


if __name__ == "__main__":
    sys.exit(main())
