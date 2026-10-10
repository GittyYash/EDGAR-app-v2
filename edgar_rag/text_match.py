"""Deterministic word matching between a question and fact descriptions (labels, row labels, concept names).

Everything is reduced to a set of normalized tokens, and two sets are compared with an F1 score
(1.0 = same words, 0.0 = nothing in common). No embeddings, no LLM: the same input always gives
the same score, and the tokens that matched can be shown.
"""

import re

STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "at", "for", "to", "by", "from", "as", "with", "and", "or", "its", "their",
    "what", "was", "were", "is", "are", "be", "been", "did", "does", "do", "how", "much", "many", "which", "s",
    "company", "companies", "total", "reported", "report", "amount", "value", "figure",
    "fiscal", "year", "years", "fy", "quarter", "quarters", "month", "months", "period", "during", "ended",
    "ending", "end", "has", "have", "had", "this", "that", "inc", "corp", "corporation", "co", "ltd", "plc",
    "member", "axis", "domain", "segment", "segments", "abstract", "usd", "dollar", "dollars",
    "million", "millions", "billion", "billions", "thousand", "thousands",
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
    "november", "december", "three", "six", "nine", "twelve",
}
LEMMAS = {
    "used": "use", "uses": "use", "using": "use", "provided": "provide", "provides": "provide",
    "spent": "spend", "spending": "spend", "paid": "pay", "earned": "earn", "sold": "sell",
    "earnings": "earning", "operating": "operate", "operations": "operate", "operation": "operate",
    "taxes": "tax", "sales": "sale", "losses": "loss", "incomes": "income",
}
CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
# Common financial abbreviations, expanded before matching ("R&D expenses" = "research and development expenses").
ABBREVIATIONS = {
    "r&d": "research and development", "sg&a": "selling general and administrative",
    "d&a": "depreciation and amortization", "pp&e": "property plant and equipment",
    "capex": "capital expenditures", "cogs": "cost of goods sold", "opex": "operating expenses",
    "eps": "earnings per share", "ebit": "operating income",
    # one-word spellings of two-word terms
    "cashflow": "cash flow", "cashflows": "cash flows",
}
ABBREVIATION_RE = re.compile(r"(?<![\w&])(" + "|".join(re.escape(a) for a in ABBREVIATIONS) + r")(?![\w&])",
                             re.IGNORECASE)


def normalize_word(word):
    word = LEMMAS.get(word, word)
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def tokens(text, drop=frozenset()):
    """Normalized content words of a text. `drop` removes extra words (e.g. the company's name)."""
    text = ABBREVIATION_RE.sub(lambda m: ABBREVIATIONS[m.group(1).lower()], text)
    text = text.replace("&", " and ").replace("’", "'")
    text = re.sub(r"\b([A-Za-z])\.(?=[A-Za-z]\.)", r"\1", text)     # "U.S." -> "US."
    text = re.sub(r"(?<=\b[A-Za-z])\.(?=\s|$)", "", text)
    words = re.findall(r"[a-z]+", text.lower())
    result = set()
    for word in words:
        word = normalize_word(word)
        if word not in STOPWORDS and word not in drop:
            result.add(word)
    return result


def camel_tokens(name, drop=frozenset()):
    """'NetCashProvidedByUsedInFinancingActivities' -> {'net', 'cash', 'provide', 'use', 'financing', 'activity'}."""
    local_name = name.rpartition(":")[2]
    for suffix in ("Member", "Axis", "Domain", "TextBlock", "Abstract"):
        local_name = local_name.removesuffix(suffix)
    words = CAMEL_RE.findall(local_name)
    # A one-letter prefix belongs to the next word at the start of a name: IPhone -> iphone, EBay -> ebay.
    if len(words) >= 2 and len(words[0]) == 1 and local_name.startswith(words[0] + words[1]) and words[1][1:].islower():
        words = [words[0] + words[1]] + words[2:]
    return tokens(" ".join(words), drop)


def f1(question, description):
    """F1 overlap of two token sets."""
    common = len(question & description)
    if not common:
        return 0.0
    precision, recall = common / len(description), common / len(question)
    return 2 * precision * recall / (precision + recall)
