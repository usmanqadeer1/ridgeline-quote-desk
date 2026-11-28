"""Run extraction on RFQ files and show what it produced.

    python -m quote_desk.run_extraction                  # every file in rfqs/
    python -m quote_desk.run_extraction rfqs/rfq_01_email.txt --show-text
    python -m quote_desk.run_extraction --text-only      # readers only, no API call

Results are written to outputs/extraction/<rfq_id>.json (intermediate files;
the final matched deliverables go to outputs/<rfq_id>.json in a later step).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import OUTPUT_DIR, RFQ_DIR, get_settings, setup_logging
from .extraction import extract_rfq
from .readers import read_rfq
from .schemas import ExtractedRFQ

EXTRACTION_DIR = OUTPUT_DIR / "extraction"


def _fmt_qty(q: float | None) -> str:
    return "-" if q is None else f"{q:g}"


def print_result(result: ExtractedRFQ) -> None:
    c = result.customer
    print(f"\n{'=' * 100}\n{result.rfq_id}  ({result.source_format}, {result.source_file})  model={result.model}")
    print(f"customer: {c.customer_id or '-'} {c.customer_name or ''}  score={c.score:.2f} via {c.matched_on}"
          f"  | as written: {result.company_as_written!r}  email: {result.contact_email!r}")
    if result.document_flags:
        print(f"document flags: {', '.join(result.document_flags)}")
    print(f"{'#':>2}  {'qty':>6} {'unit':<5} {'part number':<16} {'review':<6} description")
    for ln in result.lines:
        print(f"{ln.line:>2}  {_fmt_qty(ln.quantity):>6} {ln.unit or '-':<5} {ln.part_number or '-':<16} "
              f"{'YES' if ln.needs_review else '':<6} {ln.description}")
        print(f"    as written: {ln.as_written}"
              + (f"   (refers to line {ln.references_line})" if ln.references_line else ""))
        if ln.flags:
            print(f"    flags: {', '.join(ln.flags)}")
        for note in ln.notes:
            print(f"    - {note}")
    for row in result.non_item_rows:
        print(f"    non-item row: {row}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, help="RFQ files (default: everything in rfqs/)")
    parser.add_argument("--show-text", action="store_true", help="print the plain text sent to the model")
    parser.add_argument("--text-only", action="store_true", help="only convert to text; no API call")
    parser.add_argument("--out", type=Path, default=EXTRACTION_DIR, help="where to write the JSON results")
    args = parser.parse_args(argv)

    setup_logging()
    files = args.files or sorted(p for p in RFQ_DIR.iterdir() if p.is_file())
    if not args.text_only:
        s = get_settings()
        print(f"provider={s.provider} model={s.model} inference_geo={s.inference_geo} effort={s.effort}")
        args.out.mkdir(parents=True, exist_ok=True)

    failures = 0
    for path in files:
        doc = read_rfq(path)
        if args.show_text or args.text_only:
            print(f"\n----- {doc.source_file} ({doc.source_format}) -----")
            print(doc.text if not doc.is_stub else f"[stub] {doc.stub_reason}")
        if args.text_only:
            continue
        result = extract_rfq(doc)
        print_result(result)
        failures += "extraction_failed" in result.lines[0].flags
        (args.out / f"{result.rfq_id}.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")

    if not args.text_only:
        print(f"\nWrote {len(files)} file(s) to {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
