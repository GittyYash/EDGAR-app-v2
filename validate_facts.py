"""Check the fact extractor against the SEC's own XBRL instance (the *_htm.xml download_xbrl.py fetches).

EDGAR converts every Inline XBRL filing into a plain XBRL instance. Comparing our facts with it tests
the whole deterministic ingestion: transforms, scale, sign, contexts, units, continuations.
Facts are compared as (concept, context id, unit id) -> value:
  numeric      values must be exactly equal (as decimals)
  non-numeric  text is compared after collapsing whitespace (text blocks: HTML tags removed)

Usage:
    python validate_facts.py --tickers AAPL MSFT      # filings with a downloaded instance
    python validate_facts.py --benchmark              # the benchmark's gold filings
    python validate_facts.py --show 5                 # print up to 5 mismatches per filing

Needs: download_xbrl.py (instance files) and extract_facts.py for the same filings.
Results go to results/validate_facts_<timestamp>.json.
"""

import argparse
import json
import re
from collections import Counter
from decimal import Decimal, InvalidOperation

from lxml import etree, html

from edgar_rag import fact_store
from edgar_rag.config import ANSWER_EVAL_PATH, XBRL_DIR
from edgar_rag.manifest import load_manifest, normalize_accession
from edgar_rag.metrics import save_results

XBRLI = "http://www.xbrl.org/2003/instance"
SKIP_NAMESPACES = {XBRLI, "http://www.xbrl.org/2003/linkbase", "http://www.w3.org/1999/xlink"}


def normalize_text(text):
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def instance_facts(path):
    """{(concept, context, unit): [value, ...]} from an XBRL instance."""
    root = etree.parse(str(path), etree.XMLParser(huge_tree=True)).getroot()
    facts = {}
    for el in root:
        if not isinstance(el.tag, str) or el.get("contextRef") is None:
            continue
        qname = etree.QName(el)
        if qname.namespace in SKIP_NAMESPACES:
            continue
        prefix = next((p for p, uri in el.nsmap.items() if uri == qname.namespace and p), None)
        concept = f"{prefix}:{qname.localname}"
        value = el.text or ""
        if el.get("unitRef") is None and "<" in value:
            value = html.fromstring(f"<div>{value}</div>").text_content()   # escaped text block
        facts.setdefault((concept, el.get("contextRef"), el.get("unitRef")), []).append(value)
    return facts


def same_value(ours, theirs, numeric):
    if numeric:
        try:
            return Decimal(ours) == Decimal(theirs.strip())
        except (InvalidOperation, TypeError):
            return False
    return normalize_text(ours) == normalize_text(theirs)


def compare(conn, accession, instance_path, show):
    theirs = instance_facts(instance_path)
    ours = {}
    for row in conn.execute("SELECT * FROM facts WHERE accession = ? AND parse_status = 'ok'", (accession,)):
        value = fact_store.full_text(row) if row["kind"] == "nonnumeric" else row["value"]
        ours.setdefault((row["concept"], row["context_id"], row["unit_id"]), []).append((value, row["kind"]))
    counts, examples = Counter(), []
    for key, values in theirs.items():
        mine = ours.get(key)
        numeric = key[2] is not None
        kind = "numeric" if numeric else "nonnumeric"
        if not mine:
            counts[f"{kind}_missing"] += 1
            examples.append(("missing", key, values[0][:80]))
            continue
        if any(same_value(v, values[0], numeric) for v, _ in mine):
            counts[f"{kind}_equal"] += 1
        else:
            counts[f"{kind}_different"] += 1
            examples.append(("different", key, f"SEC {values[0][:60]!r} vs ours {mine[0][0][:60]!r}"))
    for key in ours.keys() - theirs.keys():
        counts["extra"] += 1
        examples.append(("extra", key, ""))
    for kind, key, detail in examples[:show]:
        print(f"    {kind:<9} {key} {detail}")
    return counts


def main():
    parser = argparse.ArgumentParser(description="Compare extracted facts with the SEC's XBRL instance.")
    parser.add_argument("--tickers", nargs="+", help="only these tickers")
    parser.add_argument("--forms", nargs="+", help="only these forms")
    parser.add_argument("--benchmark", action="store_true", help="only the benchmark's gold filings")
    parser.add_argument("--show", type=int, default=3, help="mismatches to print per filing (default 3)")
    args = parser.parse_args()

    conn = fact_store.connect()
    rows = load_manifest(args.tickers, args.forms)
    if args.benchmark:
        gold = {i["accession_number"] for i in json.loads(ANSWER_EVAL_PATH.read_text(encoding="utf-8"))["issuers"]}
        rows = [r for r in rows if normalize_accession(r["accession"]) in gold]

    totals, per_filing = Counter(), {}
    for row in rows:
        accession = normalize_accession(row["accession"])
        folder = XBRL_DIR / row["ticker"].upper() / row["form"].upper() / accession
        instances = sorted(folder.glob("*_htm.xml"))
        if not instances or fact_store.filing_row(conn, accession) is None:
            continue
        print(f"{row['ticker']} {row['form']} {accession}")
        counts = compare(conn, accession, instances[0], args.show)
        per_filing[accession] = dict(counts)
        totals.update(counts)
        print(f"  {dict(counts)}")

    if not per_filing:
        print("No filing has both a downloaded instance (download_xbrl.py) and extracted facts (extract_facts.py).")
        return
    numeric = totals["numeric_equal"] + totals["numeric_different"] + totals["numeric_missing"]
    text = totals["nonnumeric_equal"] + totals["nonnumeric_different"] + totals["nonnumeric_missing"]
    summary = {"filings": len(per_filing), **dict(totals),
               "numeric_equal_rate": round(totals["numeric_equal"] / numeric, 4) if numeric else None,
               "nonnumeric_equal_rate": round(totals["nonnumeric_equal"] / text, 4) if text else None}
    print(f"\nTotal: {summary}")
    print(f"Saved to {save_results('validate_facts', {'tickers': args.tickers, 'benchmark': args.benchmark}, summary, per_filing)}")


if __name__ == "__main__":
    main()
