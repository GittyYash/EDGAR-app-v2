"""Guess the company, fiscal year and form (10-K / 10-Q) a question is about, with simple rules.

Used by query.py when --ticker / --year / --form are not given, and by the evaluation's "auto" and
"detect" filters.

Company rules (detect_ticker):
  1. a ticker written in capitals ("MSFT", "BRK-B"); tickers that are also words or common
     abbreviations ("IT", "NOW", "C", "MA", ...) are only found by name
  2. a company name: the fact store's name without legal suffixes ("COCA COLA CO" -> "coca cola"),
     the same without generic trailing words ("Cisco Systems" -> "cisco") and COMPANY_ALIASES
     ("Google" -> GOOGL). Possessives work ("Lowe's", "Apple's").
  A match inside a longer one is dropped ("GE" in "GE Vernova"). Two different companies -> ambiguous,
  no guess. Nothing found -> the LLM picks from the company list (when an LLM is allowed), and its
  reply is accepted only if it is one of those tickers.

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


# ---------------------------------------------------------------- company
# Common names the fact store's legal names don't give. Names are matched case-insensitively.
COMPANY_ALIASES = {
    "AMZN": ["aws"], "AXP": ["amex"], "BMY": ["bristol myers"], "BRK-B": ["berkshire"], "C": ["citi"],
    "CDNS": ["cadence"], "CRWD": ["crowdstrike"], "DE": ["john deere"], "DIS": ["disney"],
    "GE": ["ge aerospace"], "GOOGL": ["google"], "JNJ": ["j&j"], "JPM": ["jpmorgan", "jp morgan", "j p morgan"],
    "LLY": ["lilly"], "META": ["meta", "facebook"], "NEE": ["nextera"], "ON": ["onsemi"], "PEP": ["pepsi"],
    "PG": ["p&g"], "RTX": ["raytheon"], "SCHW": ["charles schwab", "schwab"], "SMCI": ["supermicro"],
    "STX": ["seagate"], "TMUS": ["t-mobile"], "XOM": ["exxon", "exxon mobil", "exxonmobil"],
}
LEGAL_SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "companies", "plc", "ltd",
                  "limited", "nv", "n", "v", "com", "group", "&"}     # "N.V." normalizes to "n v"
# Dropped from the end of a name for a second, shorter name ("Cisco Systems" -> "cisco").
# Not "holdings": "Booking Holdings" -> "booking" would match "bookings".
GENERIC_NAME_WORDS = {"technologies", "technology", "systems", "solutions", "networks", "platforms", "sciences",
                      "scientific", "communications", "international", "wholesale", "laboratories", "financial",
                      "semiconductors", "pharmaceuticals"}
# Tickers that are also words or common abbreviations; only their names find them.
WORD_TICKERS = {"A", "C", "T", "V", "IT", "ON", "NOW", "LOW", "WELL", "KEYS", "GEN", "DE", "MA", "PM", "MO", "MS"}

TICKER_PROMPT = """Which company is this question about? Answer with one ticker from the list, or NONE
if the question names no company in the list or names more than one. Answer with the ticker only.

Companies:
{companies}

Question: {question}"""


def normalize(text):
    """Apostrophes removed, other punctuation (except &) -> space: "Lowe's" -> "Lowes", "Coca-Cola" -> "Coca Cola"."""
    text = re.sub(r"['’]", "", text)
    return " ".join(re.sub(r"[^\w&]+", " ", text).split())


def company_names(ticker, company_name):
    """Lowercase names a question may use for one company."""
    words = normalize(company_name.split("/")[0]).lower().split()
    while words and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    names = {" ".join(words)}
    while len(words) > 1 and words[-1] in GENERIC_NAME_WORDS:
        words.pop()
        names.add(" ".join(words))
    names.update(normalize(alias).lower() for alias in COMPANY_ALIASES.get(ticker, []))
    return {name for name in names if name}


def find_mentions(text, phrase, flags=0):
    """(start, end) spans of phrase as whole words in text, allowing a plural / possessive "s"."""
    pattern = rf"(?<![\w&]){re.escape(phrase)}s?(?![\w&])"
    return [m.span() for m in re.finditer(pattern, text, flags)]


def detect_ticker(question, companies, generate=None):
    """The company a question is about.

    companies: (ticker, company name) rows, from fact_store.companies(conn).
    generate:  the LLM call, used only when the rules find nothing; None = rules only.
    Returns {'ticker': str or None, 'candidates': [tickers found], 'source': 'ticker' / 'name' / 'llm' / None,
    'matched': the words that matched}.
    """
    text = normalize(question)
    lower = text.lower()
    names = {}
    for ticker, company_name in companies:
        names.setdefault(ticker, set()).update(company_names(ticker, company_name))

    mentions = []   # (start, end, ticker, source)
    for ticker, ticker_names in names.items():
        if ticker not in WORD_TICKERS:
            mentions += [(s, e, ticker, "ticker") for s, e in find_mentions(text, normalize(ticker))]
        for name in ticker_names:
            mentions += [(s, e, ticker, "name") for s, e in find_mentions(lower, name)]
    # A match inside a longer match of another company is part of that name ("GE" in "GE Vernova").
    mentions = [m for m in mentions
                if not any(o[2] != m[2] and o[0] <= m[0] and m[1] <= o[1] and o[1] - o[0] > m[1] - m[0]
                           for o in mentions)]
    candidates = sorted({m[2] for m in mentions})
    if len(candidates) == 1:
        first = min(m for m in mentions if m[2] == candidates[0])
        return {"ticker": candidates[0], "candidates": candidates, "source": first[3], "matched": text[first[0]:first[1]]}
    if candidates or generate is None:
        return {"ticker": None, "candidates": candidates, "source": None, "matched": None}

    listing = "\n".join(f"{ticker}: {company_name}" for ticker, company_name in companies)
    reply = generate(TICKER_PROMPT.format(companies=listing, question=question)).strip()
    # The whole reply must be one ticker: picking a ticker out of a sentence would read "IT" (Gartner) from
    # "I think it is none".
    ticker = reply.strip(" .`'\"").upper()
    if ticker in names:
        return {"ticker": ticker, "candidates": [ticker], "source": "llm", "matched": reply}
    return {"ticker": None, "candidates": [], "source": None, "matched": reply}
