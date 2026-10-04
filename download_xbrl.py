"""Step 1c (optional) - Download each filing's XBRL taxonomy files and SEC-extracted instance from EDGAR.

data/raw only has the primary HTML document. This fetches, per filing, from its EDGAR folder:
  *.xsd, *_lab.xml, *_pre.xml, *_cal.xml, *_def.xml   the filing's own schema and linkbases
  FilingSummary.xml                                    statement / note names
  *_htm.xml                                            the SEC's XBRL instance extracted from the iXBRL
                                                       (used by validate_facts.py as a test oracle)
into data/xbrl/<TICKER>/<FORM>/<ACCESSION>/. Then run extract_facts.py again to load the taxonomy.

The SEC requires a User-Agent with your name and e-mail: set SEC_USER_AGENT in .env, e.g.
    SEC_USER_AGENT=Jane Doe jane@example.com
Requests are throttled to config.SEC_REQUESTS_PER_SECOND (the SEC's limit is 10/s).

Usage:
    python download_xbrl.py --tickers AAPL MSFT      # these companies' filings
    python download_xbrl.py --forms 10-K             # every 10-K (679 filings, ~7 requests each)
    python download_xbrl.py --benchmark              # only the benchmark's gold filings
    python download_xbrl.py --limit 5                # stop after 5 filings (quick test)
    python download_xbrl.py --no-instance            # skip the *_htm.xml instance (the largest file)

Files that already exist are skipped, so the script can be stopped and restarted.
"""

import argparse
import json
import os
import time
import urllib.error
import urllib.request

from dotenv import load_dotenv
from tqdm import tqdm

from edgar_rag.config import (ANSWER_EVAL_PATH, SEC_REQUESTS_PER_SECOND, SEC_USER_AGENT_ENV, XBRL_DIR)
from edgar_rag.manifest import load_manifest, normalize_accession

WANTED_SUFFIXES = (".xsd", "_lab.xml", "_pre.xml", "_cal.xml", "_def.xml")
_last_request = 0.0


def fetch(url, user_agent):
    """GET a URL politely (throttled, retried on 429/5xx). Returns bytes."""
    global _last_request
    for attempt in range(4):
        wait = _last_request + 1 / SEC_REQUESTS_PER_SECOND - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.time()
        request = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept-Encoding": "identity"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * 2 ** attempt)
                continue
            raise
    raise RuntimeError(f"giving up on {url}")


def wanted(name, with_instance):
    if name == "FilingSummary.xml" or name.endswith(WANTED_SUFFIXES):
        return True
    return with_instance and name.endswith("_htm.xml")


def download_filing(row, user_agent, with_instance):
    """Download the wanted files of one filing. Returns the number of files written."""
    accession = normalize_accession(row["accession"])
    folder = XBRL_DIR / row["ticker"].upper() / row["form"].upper() / accession
    base = f"https://www.sec.gov/Archives/edgar/data/{int(row['cik'])}/{accession}"
    listing = json.loads(fetch(f"{base}/index.json", user_agent))
    names = [item["name"] for item in listing["directory"]["item"] if wanted(item["name"], with_instance)]
    folder.mkdir(parents=True, exist_ok=True)
    written = 0
    for name in names:
        path = folder / name
        if path.exists():
            continue
        data = fetch(f"{base}/{name}", user_agent)
        path.with_suffix(path.suffix + ".part").write_bytes(data)
        path.with_suffix(path.suffix + ".part").replace(path)   # never leave a half-written file
        written += 1
    (folder / "_complete").write_text(json.dumps(names), encoding="utf-8")
    return written


def main():
    parser = argparse.ArgumentParser(description="Download XBRL taxonomy files for the filings in the manifest.")
    parser.add_argument("--tickers", nargs="+", help="only these tickers")
    parser.add_argument("--forms", nargs="+", help="only these forms, e.g. 10-K")
    parser.add_argument("--benchmark", action="store_true", help="only the benchmark's gold filings")
    parser.add_argument("--limit", type=int, help="maximum number of filings to download")
    parser.add_argument("--no-instance", action="store_true", help="skip the SEC-extracted instance (*_htm.xml)")
    args = parser.parse_args()

    load_dotenv()
    user_agent = os.environ.get(SEC_USER_AGENT_ENV)
    if not user_agent or "@" not in user_agent:
        raise SystemExit(f"Set {SEC_USER_AGENT_ENV} in .env to 'Your Name your.email@example.com' (SEC rule).")

    rows = load_manifest(args.tickers, args.forms)
    if args.benchmark:
        gold = {i["accession_number"] for i in json.loads(ANSWER_EVAL_PATH.read_text(encoding="utf-8"))["issuers"]}
        rows = [r for r in rows if normalize_accession(r["accession"]) in gold]
    done = lambda r: (XBRL_DIR / r["ticker"].upper() / r["form"].upper() /
                      normalize_accession(r["accession"]) / "_complete").exists()
    rows = [r for r in rows if not done(r)]
    if args.limit:
        rows = rows[: args.limit]
    print(f"Filings to download: {len(rows)}")

    failures, files = [], 0
    for row in tqdm(rows, desc="Downloading"):
        try:
            files += download_filing(row, user_agent, not args.no_instance)
        except Exception as error:  # keep going; report failures at the end
            failures.append((row["ticker"], row["accession"], error))
    print(f"Done. Wrote {files} files, failed {len(failures)} filings.")
    for ticker, accession, error in failures:
        print(f"  FAILED {ticker} {accession}: {error}")
    print("Next: python extract_facts.py   (loads the taxonomy for these filings)")


if __name__ == "__main__":
    main()
