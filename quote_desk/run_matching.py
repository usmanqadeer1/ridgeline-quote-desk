"""Match extracted RFQ lines to Ridgeline part numbers and show how each line was matched.

    python -m quote_desk.run_matching                    # every RFQ, reusing outputs/extraction/*.json
    python -m quote_desk.run_matching --extract          # re-run extraction first
    python -m quote_desk.run_matching --no-llm           # code-only matching (no LLM fallback)
    python -m quote_desk.run_matching rfqs/rfq_02_clearwater.pdf

Writes the draft quotes to outputs/<rfq_id>.json (the format check_submission.py checks).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import OUTPUT_DIR, RFQ_DIR, get_settings, setup_logging
from .extraction import extract_rfq
from .matching import Match, match_rfq
from .readers import read_rfq
from .run_extraction import EXTRACTION_DIR
from .schemas import ExtractedRFQ, QuoteDraft


def load_or_extract(path: Path, force: bool) -> ExtractedRFQ:
    cached = EXTRACTION_DIR / f"{path.stem}.json"
    if cached.exists() and not force:
        return ExtractedRFQ.model_validate_json(cached.read_text(encoding="utf-8"))
    result = extract_rfq(read_rfq(path))
    EXTRACTION_DIR.mkdir(parents=True, exist_ok=True)
    cached.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return result


def print_draft(draft: QuoteDraft, traces: list[Match]) -> None:
    print(f"\n{'=' * 100}\n{draft.rfq_id}   customer: {draft.customer_id or '-'} {draft.customer_name or ''}")
    for ln, m in zip(draft.lines, traces):
        conf = "-" if ln.confidence is None else f"{ln.confidence:.2f}"
        qty = "-" if ln.quantity is None else f"{ln.quantity:g}"
        print(f"\n{ln.line:>2}. {ln.as_written}")
        print(f"    -> {ln.ridgeline_part_number or 'NO MATCH':<9} method={ln.match_method or '-':<21} conf={conf:<5} "
              f"qty={qty} {ln.unit or '-'}   {'REVIEW' if ln.needs_review else 'ok'}")
        for step in m.trace:
            print(f"       . {step}")
        if ln.flags:
            print(f"       flags: {', '.join(ln.flags)}")
    for row in draft.non_item_rows:
        print(f"\n    non-item row: {row}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, help="RFQ files (default: everything in rfqs/)")
    parser.add_argument("--extract", action="store_true", help="re-run extraction instead of reusing saved results")
    parser.add_argument("--no-llm", action="store_true", help="skip the LLM fallback")
    parser.add_argument("--out", type=Path, default=OUTPUT_DIR, help="where to write the draft quotes")
    args = parser.parse_args(argv)

    setup_logging()
    s = get_settings()
    print(f"model={s.model} inference_geo={s.inference_geo} threshold={s.match_confidence_threshold} "
          f"llm_fallback={'off' if args.no_llm else 'on'}")
    files = args.files or sorted(p for p in RFQ_DIR.iterdir() if p.is_file())
    args.out.mkdir(parents=True, exist_ok=True)

    totals = {"lines": 0, "matched": 0, "review": 0}
    for path in files:
        draft, traces = match_rfq(load_or_extract(path, args.extract), use_llm=not args.no_llm)
        print_draft(draft, traces)
        (args.out / f"{draft.rfq_id}.json").write_text(draft.model_dump_json(indent=2), encoding="utf-8")
        totals["lines"] += len(draft.lines)
        totals["matched"] += sum(ln.ridgeline_part_number is not None for ln in draft.lines)
        totals["review"] += sum(ln.needs_review for ln in draft.lines)

    print(f"\n{totals['lines']} lines, {totals['matched']} matched, {totals['review']} flagged for review. "
          f"Drafts written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
