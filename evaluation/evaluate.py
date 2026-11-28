"""Score the pipeline's drafts against the three answer keys and write evaluation/results.json.

    python evaluation/evaluate.py          # score the drafts already in outputs/
    python evaluation/evaluate.py --run    # run the pipeline on the three RFQs first, then score

This is the only code that reads answer_key/. The pipeline never sees it.

Metrics (over the answer-key lines of rfq_01..rfq_03):
  extraction_accuracy  expected lines found with the right quantity AND unit (unit = catalog unit,
                       e.g. the key expects PAIL quoted as EA)
  match_precision      of the lines we gave a part number, share that are the expected part
  match_recall         of the lines the key expects a part for, share we got right
  review_rate          share of our lines flagged needs_review
  wrong_unreviewed     lines that are wrong (part, quantity or unit) but NOT flagged for review:
                       the errors that would reach a quote unnoticed. This should be 0.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quote_desk.config import get_settings  # noqa: E402

KEYS_DIR = ROOT / "answer_key"
OUTPUTS_DIR = ROOT / "outputs"
RESULTS = ROOT / "evaluation" / "results.json"
RFQ_FILES = {
    "rfq_01_email": "rfq_01_email.txt",
    "rfq_02_clearwater": "rfq_02_clearwater.pdf",
    "rfq_03_tricounty": "rfq_03_tricounty.xlsx",
}
SWEEP = [0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95]


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+(?:[/.-][a-z0-9]+)*", (text or "").lower()))


def align(expected: list[dict], actual: list[dict]) -> list[tuple[dict, dict | None]]:
    """Pair each expected line with our line whose as_written contains the most of its words.
    Our as_written may carry extra text (a table row's other cells), so recall of the key's words is used."""
    scored = []
    for e in expected:
        et = _tokens(e["as_written"])
        for a in actual:
            overlap = len(et & _tokens(a["as_written"])) / max(len(et), 1)
            scored.append((overlap, -abs(e["line"] - a["line"]), id(e), id(a), e, a))
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    used_e, used_a, pairs = set(), set(), {}
    for overlap, _, ie, ia, e, a in scored:
        if overlap < 0.5 or ie in used_e or ia in used_a:
            continue
        used_e.add(ie), used_a.add(ia)
        pairs[ie] = a
    return [(e, pairs.get(id(e))) for e in expected]


def evaluate(threshold: float) -> dict:
    rows = []          # one per expected line
    extra_lines = []   # our lines no expected line maps to
    customers_ok = 0
    for rfq_id in RFQ_FILES:
        key = json.loads((KEYS_DIR / f"{rfq_id}.json").read_text(encoding="utf-8"))
        out = json.loads((OUTPUTS_DIR / f"{rfq_id}.json").read_text(encoding="utf-8"))
        customers_ok += out.get("customer_id") == key["customer_id"]
        pairs = align(key["lines"], out["lines"])
        matched_ids = {id(a) for _, a in pairs if a is not None}
        extra_lines += [(rfq_id, a) for a in out["lines"] if id(a) not in matched_ids]
        for e, a in pairs:
            exp_pn = e["expected_part_number"]
            got_pn = a["ridgeline_part_number"] if a else None
            qty_ok = a is not None and a["quantity"] == e["quantity"]
            unit_ok = a is not None and (a["unit"] or "").upper() == (e["unit"] or "").upper()
            part_ok = a is not None and got_pn == exp_pn
            rows.append({
                "rfq_id": rfq_id, "line": e["line"], "as_written": e["as_written"],
                "found": a is not None, "quantity_ok": qty_ok, "unit_ok": unit_ok,
                "expected_part": exp_pn, "got_part": got_pn, "part_ok": part_ok,
                "method_ok": a is not None and a["match_method"] == e["match_method"],
                "expected_flags": e["flags"], "flags_ok": a is not None and set(e["flags"]) <= set(a["flags"]),
                "confidence": a["confidence"] if a else None,
                "needs_review": a["needs_review"] if a else True,
                "wrong": not (part_ok and qty_ok and unit_ok),
            })

    n = len(rows)
    found = sum(r["found"] for r in rows)
    extraction_ok = sum(r["found"] and r["quantity_ok"] and r["unit_ok"] for r in rows)
    predicted = sum(r["got_part"] is not None for r in rows) + sum(a["ridgeline_part_number"] is not None
                                                                   for _, a in extra_lines)
    expected_pos = sum(r["expected_part"] is not None for r in rows)
    true_pos = sum(r["got_part"] is not None and r["part_ok"] for r in rows)
    expected_null = [r for r in rows if r["expected_part"] is None]
    all_lines = [r for r in rows if r["found"]] + [None] * len(extra_lines)
    reviewed = sum(r["needs_review"] for r in rows if r["found"]) + sum(a["needs_review"] for _, a in extra_lines)
    wrong = [r for r in rows if r["wrong"]]
    slipped = [r for r in wrong if not r["needs_review"]]

    def sweep_point(t: float) -> dict:
        """What the review queue would look like at threshold t (flags and missing parts still force review)."""
        def review_at(r):
            if not r["found"] or r["got_part"] is None or r["confidence"] is None:
                return True
            other_reason = r["needs_review"] and r["confidence"] >= threshold   # flagged for a non-confidence reason
            return other_reason or r["confidence"] < t
        rv = [review_at(r) for r in rows]
        return {"threshold": t, "review_rate": round(sum(rv) / n, 3),
                "wrong_unreviewed": sum(r["wrong"] and not x for r, x in zip(rows, rv))}

    return {
        "threshold": threshold,
        "extraction_accuracy": round(extraction_ok / n, 3),
        "match_precision": round(true_pos / predicted, 3) if predicted else 0.0,
        "match_recall": round(true_pos / expected_pos, 3) if expected_pos else 0.0,
        "additional_metrics": {
            "rfqs_evaluated": len(RFQ_FILES),
            "expected_lines": n,
            "line_detection_recall": round(found / n, 3),
            "extra_lines": len(extra_lines),
            "quantity_accuracy": round(sum(r["quantity_ok"] for r in rows) / n, 3),
            "unit_accuracy": round(sum(r["unit_ok"] for r in rows) / n, 3),
            "customer_id_accuracy": round(customers_ok / len(RFQ_FILES), 3),
            "correct_no_match": f"{sum(r['got_part'] is None for r in expected_null)}/{len(expected_null)}",
            "match_method_accuracy": round(sum(r["method_ok"] for r in rows) / n, 3),
            "expected_flags_present": round(sum(r["flags_ok"] for r in rows) / n, 3),
            "review_rate": round(reviewed / max(len(all_lines), 1), 3),
            "wrong_lines": len(wrong),
            "wrong_caught_by_review": len(wrong) - len(slipped),
            "wrong_unreviewed": len(slipped),
            "wrong_unreviewed_lines": [f"{r['rfq_id']} line {r['line']}: {r['as_written']}" for r in slipped],
            "threshold_sweep": [sweep_point(t) for t in SWEEP],
        },
        "_lines": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="store_true", help="run the pipeline on the three RFQs before scoring")
    args = parser.parse_args(argv)

    threshold = get_settings().match_confidence_threshold
    if args.run:
        from quote_desk.pipeline import process_rfq
        for name in RFQ_FILES.values():
            process_rfq(ROOT / "rfqs" / name)

    results = evaluate(threshold)
    rows = results.pop("_lines")
    m = results["additional_metrics"]

    print(f"{'rfq / line':<22} {'expected':<9} {'got':<9} qty unit part review  as written")
    for r in rows:
        mark = lambda ok: "ok" if ok else "XX"  # noqa: E731
        print(f"{r['rfq_id'][:17]:<17} {r['line']:>3}  {r['expected_part'] or '-':<9} {r['got_part'] or '-':<9} "
              f"{mark(r['quantity_ok']):<3} {mark(r['unit_ok']):<4} {mark(r['part_ok']):<4} "
              f"{'yes' if r['needs_review'] else 'no':<6}  {r['as_written'][:40]}")
    print(f"\nthreshold            {results['threshold']}")
    print(f"extraction_accuracy  {results['extraction_accuracy']:.3f}  (quantity {m['quantity_accuracy']:.3f}, "
          f"unit {m['unit_accuracy']:.3f}, lines found {m['line_detection_recall']:.3f}, extra {m['extra_lines']})")
    print(f"match_precision      {results['match_precision']:.3f}")
    print(f"match_recall         {results['match_recall']:.3f}  (correct no-match {m['correct_no_match']})")
    print(f"review_rate          {m['review_rate']:.3f}")
    print(f"wrong lines          {m['wrong_lines']}  caught by review {m['wrong_caught_by_review']}, "
          f"unreviewed {m['wrong_unreviewed']}")
    for line in m["wrong_unreviewed_lines"]:
        print(f"  UNREVIEWED ERROR: {line}")
    print("threshold sweep      " + "  ".join(f"{p['threshold']}: review {p['review_rate']:.2f} / "
                                              f"slip {p['wrong_unreviewed']}" for p in m["threshold_sweep"]))

    RESULTS.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"\nWrote {RESULTS.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
