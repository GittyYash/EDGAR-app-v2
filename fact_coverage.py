"""Measure how many benchmark answers exist as XBRL facts in their gold filing (no LLM, no index).

This is the ceiling for the deterministic fact path: if the gold number is not a tagged fact,
structured retrieval can't return it and only the chunks can. For each answer question:
  found           some numeric fact in the gold filing equals the gold value (0.1%, widened for rounded gold)
  found_total     ... and one of them has no dimensions (a company total)
  matches         the matching facts: concept, dimensions, period, row label
Calculation questions are checked through the figures stated in the question (each must be a fact).

Usage:
    python fact_coverage.py                          # the answer benchmark
    python fact_coverage.py --dataset path/to/file.json
    python fact_coverage.py --show                   # print every question's matches

Needs extract_facts.py to have processed the gold filings. Results go to results/fact_coverage_<timestamp>.json.
"""

import argparse
from collections import defaultdict
from decimal import Decimal

from edgar_rag import config, fact_store
from edgar_rag.fact_retrieval import matches_value
from edgar_rag.metrics import gold_value, is_close, load_benchmark, rounding_tolerance, save_results
from edgar_rag.planner import stated_amounts


def matching_facts(conn, accession, test):
    rows = conn.execute(
        "SELECT f.concept, f.value, f.row_label, f.n, c.dims_key, c.start_date, c.end_date "
        "FROM facts f JOIN contexts c ON c.accession = f.accession AND c.context_id = f.context_id "
        "WHERE f.accession = ? AND f.kind = 'numeric' AND f.parse_status = 'ok'", (accession,))
    seen, found = set(), []
    for r in rows:
        key = (r["concept"], r["dims_key"], r["start_date"], r["end_date"])
        if key not in seen and test(Decimal(r["value"])):
            seen.add(key)
            found.append({"concept": r["concept"], "dims": r["dims_key"], "period": f"{r['start_date']}..{r['end_date']}",
                          "value": r["value"], "row_label": r["row_label"]})
    return found


def main():
    parser = argparse.ArgumentParser(description="How many benchmark answers are XBRL facts in their gold filing.")
    parser.add_argument("--dataset", default=str(config.ANSWER_EVAL_PATH), help="benchmark JSON file")
    parser.add_argument("--show", action="store_true", help="print each question's matching facts")
    args = parser.parse_args()

    conn = fact_store.connect()
    rows, skipped = [], []
    for record in load_benchmark(args.dataset):
        accession = record["accession_number"]
        if fact_store.filing_row(conn, accession) is None:
            skipped.append(record["id"])
            continue
        if record["question_type"] == "calculation":
            stated = [value for value, _, _ in stated_amounts(record["question"])]
            per_figure = [matching_facts(conn, accession, lambda v, s=s: matches_value(v, s)) for s in stated]
            found = bool(stated) and all(per_figure)
            matches = [m for figure in per_figure for m in figure[:2]]
        else:
            target, tolerance = gold_value(record), max(0.001, rounding_tolerance(record))
            matches = matching_facts(conn, accession, lambda v: is_close(float(v), target, tolerance))
            found = bool(matches)
        rows.append({"id": record["id"], "question_type": record["question_type"], "question": record["question"],
                     "gold_answer": record["gold_answer"], "found": found,
                     "found_total": any(m["dims"] == "" for m in matches), "matches": matches[:10]})
        if args.show:
            print(f"{record['id']} {'FOUND' if found else 'MISSING'} {record['question']}")
            for m in matches[:5]:
                print(f"    {m['concept']} [{m['dims'] or 'no dims'}] {m['period']} {m['value']} | {m['row_label']}")

    groups = defaultdict(list)
    for row in rows:
        groups["all"].append(row)
        groups[f"type={row['question_type']}"].append(row)
    summary = {name: {"n": len(g), "found": round(sum(r["found"] for r in g) / len(g), 3),
                      "found_total": round(sum(r["found_total"] for r in g) / len(g), 3)}
               for name, g in groups.items()}
    print()
    for name, values in summary.items():
        print(f"{name:<22} " + "  ".join(f"{k}={v}" for k, v in values.items()))
    missing = [r["id"] for r in rows if not r["found"]]
    if missing:
        print(f"\nNot found as a fact: {', '.join(missing)}")
    if skipped:
        print(f"Skipped {len(skipped)} questions whose gold filing is not in the fact store: {', '.join(skipped)}")
    print(f"Saved to {save_results('fact_coverage', {'dataset': args.dataset, 'skipped': skipped}, summary, rows)}")


if __name__ == "__main__":
    main()
