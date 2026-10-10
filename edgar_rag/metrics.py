"""Evaluation helpers: loading benchmark files, matching numbers, retrieval metrics.

The benchmark has no gold chunk IDs (they depend on our chunking), so a retrieved
chunk counts as *evidence* when it (a) comes from the gold filing and (b) contains
the gold number in some unit (e.g. 391,035 in a "millions" table = $391.035 billion).
"""

import json
import re
from datetime import datetime

from edgar_rag.config import RESULTS_DIR
from edgar_rag.question_filters import detect_ticker, filters_from_question

FILTER_MODES = ["none", "ticker", "ticker_year", "auto", "detect"]

# Multiply the benchmark's gold_numeric_value by this to get a plain number (dollars, shares, %).
UNIT_SCALE = {
    "USD_millions": 1e6,
    "USD_billions": 1e9,
    "million_shares": 1e6,
    "percent": 1,
}

SCALE_WORDS = {"trillion": 1e12, "billion": 1e9, "bn": 1e9, "b": 1e9,
               "million": 1e6, "mn": 1e6, "m": 1e6, "thousand": 1e3, "k": 1e3}

NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
NUMBER_WITH_SCALE_RE = re.compile(
    r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(trillion|billion|million|thousand|bn|mn|[bmk]\b)?",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- benchmark files
def load_benchmark(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)["records"]


def gold_value(record):
    """The gold answer as a plain number (e.g. 391035 USD_millions -> 391035000000.0)."""
    return record["gold_numeric_value"] * UNIT_SCALE[record["gold_unit"]]


def search_filters(record, mode, companies=None):
    """Search filters for a benchmark question, mimicking what a user would pass to query.py.

    none        -> search all filings
    ticker      -> only the question's company
    ticker_year -> only the question's company, form and fiscal year ('FY2024' -> 2024)
    auto        -> the question's company, plus the form and year detected from the question text
                   (what query.py does when only --ticker is given)
    detect      -> company, form and year all detected from the question text (rules only, no LLM;
                   what query.py does with no filters). companies: fact_store.companies(conn).
                   The ticker is None when no single company is found.
    """
    if mode == "detect":
        return {"ticker": detect_ticker(record["question"], companies)["ticker"],
                **filters_from_question(record["question"])}
    if mode == "ticker":
        return {"ticker": record["ticker"]}
    if mode == "ticker_year":
        return {"ticker": record["ticker"], "form": record["form"],
                "fiscal_year": int(record["fiscal_period"].replace("FY", ""))}
    if mode == "auto":
        return {"ticker": record["ticker"], **filters_from_question(record["question"])}
    return {}


def save_results(name, settings, summary, rows):
    """Write results/<name>_<timestamp>.json and return its path."""
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"{name}_{datetime.now():%Y%m%d_%H%M%S}.json"
    payload = {"settings": settings, "summary": summary, "records": rows}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------- number matching
def is_close(value, target, rel_tol):
    # Compare magnitudes: filings print losses as "(19,233)" and answers say "net loss of $19.2 billion",
    # while some gold values are negative (-19.233).
    return target != 0 and abs(abs(value) - abs(target)) / abs(target) <= rel_tol


def rounding_tolerance(record):
    """Relative tolerance implied by the gold value's precision: '24.3' could be 24.25-24.35."""
    decimals = len(repr(float(record["gold_numeric_value"])).split(".")[1].rstrip("0"))
    return 0.5 * 10 ** -decimals / abs(record["gold_numeric_value"])


def chunk_contains_value(text, record, rel_tol=0.001):
    """True if the chunk contains the gold number, in any of the common table units.

    The tolerance is 0.1%, widened for rounded gold values (e.g. "approximately $24.3 billion").
    """
    target = gold_value(record)
    rel_tol = max(rel_tol, rounding_tolerance(record))
    # Percent values appear as-is; money/share values may be in units, thousands, millions or billions.
    scales = [1] if record["gold_unit"] == "percent" else [1, 1e3, 1e6, 1e9]
    for match in NUMBER_RE.findall(text):
        # Skip bare years like "2024" so they don't match "$2.024 billion".
        if "," not in match and "." not in match and 1990 <= int(match) <= 2039:
            continue
        number = float(match.replace(",", ""))
        if any(is_close(number * scale, target, rel_tol) for scale in scales):
            return True
    return False


def fact_matches_gold(value, record, rel_tol=0.001):
    """True if a structured value (plain units; percent for calculations) matches the gold value.
    Stricter than the answer check (0.1%, widened only for rounded gold values like '$24.3 billion')."""
    value = float(value)
    rel_tol = max(rel_tol, rounding_tolerance(record))
    target = gold_value(record)
    # A pure-ratio fact (0.2263) and a percent gold (22.63) describe the same number.
    candidates = [value, value * 100] if record["gold_unit"] == "percent" else [value]
    return any(is_close(v, target, rel_tol) for v in candidates)


def final_answer_line(answer):
    """The text after the last 'Final answer:' marker, or the whole answer if missing."""
    parts = re.split(r"final answer\s*:", answer, flags=re.IGNORECASE)
    return parts[-1].strip() if len(parts) > 1 else answer


def numbers_in_answer(text):
    """Numbers in an answer with scale words applied: '$391.035 billion' -> 391035000000.0."""
    values = []
    for number, scale_word in NUMBER_WITH_SCALE_RE.findall(text):
        value = float(number.replace(",", ""))
        if scale_word:
            value *= SCALE_WORDS[scale_word.lower()]
        values.append(value)
    return values


def answer_is_numerically_correct(answer, record, rel_tol=0.01):
    """True if any number on the 'Final answer' line is within 1% of the gold value."""
    target = gold_value(record)
    return any(is_close(v, target, rel_tol) for v in numbers_in_answer(final_answer_line(answer)))


# ---------------------------------------------------------------- retrieval metrics
def first_rank(hits, condition):
    """1-based rank of the first hit satisfying condition, or None."""
    for rank, hit in enumerate(hits, start=1):
        if condition(hit):
            return rank
    return None


def summarize_ranks(ranks, ks):
    """Hit@k for each k plus MRR, from a list of ranks (None = not found)."""
    n = len(ranks)
    if n == 0:
        return {}
    summary = {f"hit@{k}": round(sum(1 for r in ranks if r and r <= k) / n, 3) for k in ks}
    summary["mrr"] = round(sum(1 / r for r in ranks if r) / n, 3)
    return summary
