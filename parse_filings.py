"""Step 1 - Parse raw EDGAR HTML filings into clean text files.

Reads data/raw/manifest.jsonl, converts each filing's HTML to plain text
(tables become "label | value | value" lines) and writes one JSON file per filing:

    data/processed/<TICKER>/<FORM>/<ACCESSION>.json
        -> {"metadata": {...}, "text": "...", "ix_fact_count": 1127}

The text carries invisible XBRL fact markers (see edgar_rag/parsing.py) that build_index.py
turns into chunk <-> fact links; ix_fact_count lets it check the markers match extract_facts.py.

Usage:
    python parse_filings.py                          # parse every filing in the manifest
    python parse_filings.py --tickers AAPL MSFT      # only these companies
    python parse_filings.py --forms 10-K             # only 10-K filings (10-K and/or 10-Q)
    python parse_filings.py --limit 5                # stop after 5 filings (quick test)
    python parse_filings.py --overwrite              # re-parse filings that already have output

Already-parsed filings are skipped, so the script can be stopped and restarted safely.
"""

import argparse
import json

from tqdm import tqdm

from edgar_rag.config import PROCESSED_DIR
from edgar_rag.manifest import load_manifest, normalize_accession
from edgar_rag.parsing import parse_filing


def output_path(row):
    return PROCESSED_DIR / row["ticker"] / row["form"] / f"{normalize_accession(row['accession'])}.json"


def build_metadata(row, fiscal_year, fiscal_period):
    return {
        "ticker": row["ticker"].upper(),
        "company_name": row["company_name"],
        "cik": row["cik"],
        "form": row["form"].upper(),
        "accession": normalize_accession(row["accession"]),
        "filing_date": row["filing_date"],
        "report_date": row["report_date"],
        # Fiscal year comes from the filing's XBRL cover data; fall back to the period-end year.
        "fiscal_year": fiscal_year or int(row["report_date"][:4]),
        "fiscal_period": fiscal_period or ("FY" if row["form"].upper() == "10-K" else ""),
        "source_url": row["url"],
    }


def main():
    parser = argparse.ArgumentParser(description="Parse raw EDGAR HTML filings into clean text.")
    parser.add_argument("--tickers", nargs="+", help="only parse these tickers, e.g. AAPL MSFT")
    parser.add_argument("--forms", nargs="+", help="only parse these forms, e.g. 10-K")
    parser.add_argument("--limit", type=int, help="maximum number of filings to parse")
    parser.add_argument("--overwrite", action="store_true", help="re-parse filings that already have output")
    args = parser.parse_args()

    rows = load_manifest(args.tickers, args.forms)
    if not args.overwrite:
        rows = [r for r in rows if not output_path(r).exists()]
    if args.limit:
        rows = rows[: args.limit]
    print(f"Filings to parse: {len(rows)}")

    failures = []
    for row in tqdm(rows, desc="Parsing"):
        try:
            text, fiscal_year, fiscal_period, ix_fact_count = parse_filing(row["local_path"].read_bytes())
        except Exception as error:  # keep going; report failures at the end
            failures.append((row["local_path"], error))
            continue
        path = output_path(row)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"metadata": build_metadata(row, fiscal_year, fiscal_period), "text": text,
                  "ix_fact_count": ix_fact_count}
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    print(f"Done. Parsed {len(rows) - len(failures)}, failed {len(failures)}.")
    for path, error in failures:
        print(f"  FAILED {path}: {error}")


if __name__ == "__main__":
    main()
