"""Guess the fiscal year and form (10-K / 10-Q) a question is about, with simple rules.

Used by query.py when --year / --form are not given, and by the evaluation's "auto" filter.
The company is not detected here; pass --ticker for that.

Year rules, first match wins:
  1. "fiscal 2025", "fiscal year 2025", "FY2025"          -> 2025
  2. bare years such as "in 2024" (dates excluded)        -> 2024
  3. the year of a date such as "at December 31, 2024"    -> 2024
When a rule finds several years, the latest wins: "from fiscal 2023 to fiscal 2024" -> 2024,
because the later 10-K also reports the earlier year.
Form rules:
  "10-K" / "10-Q" written in the question wins; then quarter words ("second quarter",
  "Q2", "three months", "six months", ...) -> 10-Q; otherwise a question with a year -> 10-K.
  The fourth quarter has no 10-Q (it's reported in the 10-K), so "Q4" / "fourth quarter" -> 10-K.
"""

import re

MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
YEAR = r"((?:19|20)\d{2})"

FISCAL_YEAR_RE = re.compile(rf"\bfiscal\s+(?:year\s+)?{YEAR}\b|\bFY\s*'?{YEAR}\b", re.IGNORECASE)
DATE_RE = re.compile(rf"\b(?:{MONTHS})\.?\s+\d{{1,2}},?\s+{YEAR}\b", re.IGNORECASE)
BARE_YEAR_RE = re.compile(rf"\b{YEAR}\b")
FORM_RE = re.compile(r"\b10-?([KQ])\b", re.IGNORECASE)
FOURTH_QUARTER_RE = re.compile(r"\bfourth quarter\b|\bQ4\b", re.IGNORECASE)
QUARTER_RE = re.compile(r"\bquarter(ly)?\b|\bQ[1-3]\b|\b(three|six|nine) months\b", re.IGNORECASE)


def detect_fiscal_year(question):
    """The fiscal year the question asks about, or None."""
    fiscal_years = [int(a or b) for a, b in FISCAL_YEAR_RE.findall(question)]
    if fiscal_years:
        return max(fiscal_years)
    date_years = [int(year) for year in DATE_RE.findall(question)]
    bare_years = [int(year) for year in BARE_YEAR_RE.findall(DATE_RE.sub(" ", question))]
    if bare_years:
        return max(bare_years)
    return max(date_years) if date_years else None


def detect_form(question, fiscal_year=None):
    """'10-K', '10-Q' or None."""
    written = FORM_RE.search(question)
    if written:
        return f"10-{written.group(1).upper()}"
    if FOURTH_QUARTER_RE.search(question):
        return "10-K"
    if QUARTER_RE.search(question):
        return "10-Q"
    return "10-K" if fiscal_year else None


def filters_from_question(question):
    """{'form': ..., 'fiscal_year': ...} with only the values that were detected."""
    fiscal_year = detect_fiscal_year(question)
    form = detect_form(question, fiscal_year)
    detected = {"form": form, "fiscal_year": fiscal_year}
    return {name: value for name, value in detected.items() if value}
