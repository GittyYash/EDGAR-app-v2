"""Step 1b - Extract the structured XBRL layer from the raw filings into SQLite.

For every filing in data/raw/manifest.jsonl, parse the Inline XBRL (edgar_rag/ixbrl.py) and store
contexts, units, dimensions, facts (with their document locations), duplicates and footnotes in
data/facts/facts.sqlite. If download_xbrl.py has fetched the filing's taxonomy files, its labels,
roles and relationships are loaded too (edgar_rag/taxonomy.py). No LLM, no network.

Usage:
    python extract_facts.py                          # every filing in the manifest
    python extract_facts.py --tickers AAPL MSFT      # only these companies
    python extract_facts.py --forms 10-K             # only 10-K filings
    python extract_facts.py --limit 5                # stop after 5 filings (quick test)
    python extract_facts.py --overwrite              # re-extract filings that are already stored

Filings already stored are skipped, so the script can be stopped and restarted. A stored filing
whose taxonomy files were downloaded later gets just its taxonomy loaded on the next run.
"""

import argparse

from tqdm import tqdm

from edgar_rag import fact_store
from edgar_rag.config import XBRL_DIR
from edgar_rag.ixbrl import PARSER_VERSION, extract
from edgar_rag.manifest import load_manifest, normalize_accession
from edgar_rag.taxonomy import load_taxonomy, taxonomy_files


def taxonomy_folder(row):
    return XBRL_DIR / row["ticker"].upper() / row["form"].upper() / normalize_accession(row["accession"])


def main():
    parser = argparse.ArgumentParser(description="Extract XBRL facts from raw filings into SQLite.")
    parser.add_argument("--tickers", nargs="+", help="only these tickers, e.g. AAPL MSFT")
    parser.add_argument("--forms", nargs="+", help="only these forms, e.g. 10-K")
    parser.add_argument("--limit", type=int, help="maximum number of filings to process")
    parser.add_argument("--overwrite", action="store_true", help="re-extract filings that are already stored")
    args = parser.parse_args()

    conn = fact_store.connect()
    rows = load_manifest(args.tickers, args.forms)
    todo = []
    for row in rows:
        stored = fact_store.filing_row(conn, normalize_accession(row["accession"]))
        needs_facts = args.overwrite or stored is None or stored["parser_version"] != PARSER_VERSION
        needs_taxonomy = bool(taxonomy_files(taxonomy_folder(row))[0]) and (
            needs_facts or not stored["taxonomy_loaded"])
        if needs_facts or needs_taxonomy:
            todo.append((row, needs_facts))
    if args.limit:
        todo = todo[: args.limit]
    print(f"Filings to process: {len(todo)} of {len(rows)}")

    failures, facts, unresolved, taxonomies = [], 0, 0, 0
    for row, needs_facts in tqdm(todo, desc="Extracting"):
        accession = normalize_accession(row["accession"])
        try:
            if needs_facts:
                extraction = extract(row["local_path"])
                fact_store.save_extraction(conn, accession, row, extraction, row["local_path"])
                facts += len(extraction["facts"])
                unresolved += sum(f["parse_status"] == "unresolved" for f in extraction["facts"])
            if load_taxonomy(conn, accession, taxonomy_folder(row)):
                taxonomies += 1
        except Exception as error:  # keep going; report failures at the end
            conn.rollback()
            failures.append((row["local_path"], error))

    print(f"Done. {facts} facts stored ({unresolved} unresolved), taxonomy loaded for {taxonomies} filings, "
          f"failed {len(failures)}.")
    for path, error in failures:
        print(f"  FAILED {path}: {error}")


if __name__ == "__main__":
    main()
