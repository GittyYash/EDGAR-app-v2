"""Read data/raw/manifest.jsonl, the list of downloaded filings."""

import json

from edgar_rag.config import MANIFEST_PATH, PROJECT_ROOT


def normalize_accession(accession):
    """'0000320193-24-000123' -> '000032019324000123' (the eval files use the dash-free form)."""
    return accession.replace("-", "")


def load_manifest(tickers=None, forms=None):
    """Return manifest rows, optionally filtered by ticker and form lists.

    Each row has: ticker, cik, company_name, form, accession, filing_date,
    report_date, primary_document, url, local_path.
    """
    tickers = {t.upper() for t in tickers} if tickers else None
    forms = {f.upper() for f in forms} if forms else None

    rows = []
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            if tickers and row["ticker"].upper() not in tickers:
                continue
            if forms and row["form"].upper() not in forms:
                continue
            row["local_path"] = PROJECT_ROOT / row["local_path"].replace("\\", "/")
            rows.append(row)
    return rows
