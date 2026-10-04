"""Query planning: decide what a question needs, with rules first and the LLM only as a fallback.

A plan says what to retrieve, never what the answer is:
  kind          'fact'         one reported number (resolved from XBRL facts)
                'calculation'  a formula over reported numbers (growth %, margin %, ...)
                'narrative'    text; retrieved from document chunks
  period        fiscal year / explicit dates / quarter kind taken from the question
  calculation   formula name and operands (each operand: metric words, fiscal year, stated figure)

The rules cover the common shapes deterministically. With --llm-planner, the LLM is asked only to
pick one of the candidate facts the deterministic resolver found (a constrained choice from a numbered
list, without values), when the rules end ambiguous or below the score threshold.
"""

import re
from decimal import Decimal

from edgar_rag.question_filters import DATE_RE, MONTHS, detect_fiscal_year
from edgar_rag.text_match import tokens

AMOUNT_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(trillion|billion|million|thousand|bn|mn|[TBMK])?\b", re.IGNORECASE)
SCALES = {"trillion": 12, "t": 12, "billion": 9, "bn": 9, "b": 9, "million": 6, "mn": 6, "m": 6,
          "thousand": 3, "k": 3}
GROWTH_RE = re.compile(r"\b(percent(age)?|%)\b.*\b(increase|decrease|change|grow|growth|decline|rise|fall)|"
                       r"\bgrowth rate\b|\b(increase|decrease|change|grow|grew|decline)\w*\b.*\bpercent", re.IGNORECASE)
MARGIN_RE = re.compile(r"\b(net income|net|operating|gross|profit)\s+margin\b", re.IGNORECASE)
GROWTH_METRIC_RE = re.compile(r"\bdid\s+(.*?)\s+(increase|decrease|change|grow|decline|rise|fall)", re.IGNORECASE)
YTD_RE = re.compile(r"\b(six|nine) months\b|\byear[- ]to[- ]date\b", re.IGNORECASE)
QUARTER_RE = re.compile(r"\bthree months\b|\bquarter(ly)?\b|\bQ[1-3]\b", re.IGNORECASE)


QUARTER_NUMBER_RE = re.compile(r"\b(first|second|third|fourth)\s+(?:fiscal\s+)?quarter\b|\bQ([1-4])\b", re.IGNORECASE)
QUARTER_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4}


def fiscal_quarter(question):
    """'second quarter' / 'Q2' -> 'Q2' (the 10-Q's dei:DocumentFiscalPeriodFocus), else None."""
    match = QUARTER_NUMBER_RE.search(question)
    if not match:
        return None
    number = QUARTER_WORDS[match.group(1).lower()] if match.group(1) else int(match.group(2))
    return f"Q{number}"


def quarter_kind(question):
    """'ytd' (six / nine months, year to date), 'quarter' (three months, quarter) or None (a full year)."""
    if YTD_RE.search(question):
        return "ytd"
    return "quarter" if QUARTER_RE.search(question) else None
MONTH_NUMBERS = {name.lower(): i for i, name in enumerate(MONTHS.split("|"), start=1)}
# Questions about text, not a number: "How does X account for ...", "Why ...", "What are the risks ...".
NARRATIVE_RE = re.compile(r"^\s*(how (does|do|did|is|are|will|has|have)|why|describe|explain|discuss|summari[sz]e)\b|"
                          r"\b(risks?|polic(y|ies)|strateg(y|ies)|approach|account(s|ed)? for|accounting treatment|"
                          r"factors|reasons?|drivers?)\b", re.IGNORECASE)
NUMERIC_RE = re.compile(r"\bhow (much|many)\b|\bwhat (was|were) (the )?(total |amount|value|number)|%|\bpercent",
                        re.IGNORECASE)
MARGIN_NUMERATORS = {"net income": "net income", "net": "net income", "profit": "net income",
                     "operating": "operating income", "gross": "gross profit"}


def stated_amounts(question):
    """[(Decimal value in units, start offset, matched text)] for dollar figures written in the question."""
    amounts = []
    for match in AMOUNT_RE.finditer(question):
        value = Decimal(match.group(1).replace(",", ""))
        scale = match.group(2)
        if scale:
            value = value.scaleb(SCALES[scale.lower()])
        amounts.append((value, match.start(), match.group(0)))
    return amounts


def explicit_dates(question):
    """ISO dates written in the question, e.g. 'December 31, 2024' -> '2024-12-31'."""
    found = []
    for match in re.finditer(rf"\b({MONTHS})\.?\s+(\d{{1,2}}),?\s+((?:19|20)\d{{2}})\b", question, re.IGNORECASE):
        month = MONTH_NUMBERS[match.group(1).lower()]
        found.append(f"{match.group(3)}-{month:02d}-{int(match.group(2)):02d}")
    return found


def phrase_near(question, start, end):
    """The metric words next to a stated figure: '$62.360B of net income' or 'operating income of $29.348B'."""
    after = re.match(r"\s+of\s+([A-Za-z][A-Za-z ,'&-]*?)(?=\s+(?:and|to|in|for|from)\b|[,?.]|$)", question[end:])
    if after:
        return after.group(1).strip()
    before = re.search(r"([A-Za-z][A-Za-z '&-]*?)\s+of\s*$", question[:start])
    if before:
        words = [w for w in before.group(1).split() if len(w) > 1 and w.lower() not in ("using", "and", "with")]
        return " ".join(words[-3:]) or None
    return None


def plan_question(question):
    """Rule-based plan. Deterministic: the same question always gives the same plan."""
    fiscal_year = detect_fiscal_year(question)
    dates = [] if re.search(r"\b(fiscal|FY)\b", question, re.IGNORECASE) else explicit_dates(question)
    plan = {
        "question": question, "kind": "fact", "source": "rules",
        "period": {"fiscal_year": fiscal_year, "dates": dates, "quarter_kind": quarter_kind(question),
                   "fiscal_quarter": fiscal_quarter(question)},
        "calculation": None,
    }
    amounts = stated_amounts(question)

    margin = MARGIN_RE.search(question)
    if margin:
        numerator = MARGIN_NUMERATORS[margin.group(1).lower()]
        operands = [{"role": "numerator", "metric": numerator, "fiscal_year": fiscal_year, "stated": None},
                    {"role": "denominator", "metric": "revenue", "fiscal_year": fiscal_year, "stated": None}]
        for value, start, text in amounts:
            phrase = phrase_near(question, start, start + len(text))
            words = tokens(phrase or "")
            is_numerator = bool(words & {"income", "earning", "profit"}) or (
                bool(words & {"operate"}) and not words & {"revenue", "sale"})
            operand = operands[0] if is_numerator else operands[1]
            operand["stated"] = value
            if phrase:
                operand["metric"] = phrase
        plan["kind"] = "calculation"
        plan["calculation"] = {"formula": "ratio_percent", "operands": operands}
        return plan

    if GROWTH_RE.search(question):
        metric_match = GROWTH_METRIC_RE.search(question)
        metric = metric_match.group(1) if metric_match else question
        years = sorted({int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", DATE_RE.sub(" ", question))})
        old_year, new_year = (years[0], years[-1]) if len(years) >= 2 else (
            (fiscal_year - 1, fiscal_year) if fiscal_year else (None, None))
        old = {"role": "old", "metric": metric, "fiscal_year": old_year, "stated": None}
        new = {"role": "new", "metric": metric, "fiscal_year": new_year, "stated": None}
        if len(amounts) >= 2:                  # "from $X to $Y": first figure is the old value
            old["stated"], new["stated"] = amounts[0][0], amounts[1][0]
        plan["kind"] = "calculation"
        plan["calculation"] = {"formula": "percent_change", "operands": [old, new]}
        plan["period"]["fiscal_year"] = new_year
        return plan

    if NARRATIVE_RE.search(question) and not NUMERIC_RE.search(question):
        plan["kind"] = "narrative"
    return plan


# ---------------------------------------------------------------- LLM fallback (constrained choice)
CHOOSE_PROMPT = """You are choosing which XBRL fact answers a question about an SEC filing.
Each candidate is a fact reported in the filing: its concept, the labels it is shown with,
its dimensions (empty = company total) and its period. Values are not shown on purpose.

Question: {question}

Candidates:
{candidates}

Reply with only the number of the candidate that answers the question, or 0 if none does."""


def describe_candidate(candidate):
    dims = ", ".join(f"{d['axis']}={d['member'] or d['typed_value']}" for d in candidate["dimensions"]) or "none"
    labels = sorted({o["row_label"] for o in candidate["occurrences"] if o["row_label"]})[:3]
    context = candidate["context"]
    period = (f"{context['start_date']} to {context['end_date']}" if context["period_type"] == "duration"
              else f"at {context['end_date']}")
    return (f"concept {candidate['fact']['concept']} | shown as {'; '.join(labels) or '-'} | "
            f"dimensions: {dims} | period: {period} | unit: {candidate['unit']}")


def llm_choose(question, candidates, generate):
    """Ask the LLM to pick one candidate. Returns the chosen candidate or None."""
    listing = "\n".join(f"{i}. {describe_candidate(c)}" for i, c in enumerate(candidates, start=1))
    reply = generate(CHOOSE_PROMPT.format(question=question, candidates=listing)).strip()
    match = re.search(r"\d+", reply)
    if not match:
        return None
    number = int(match.group())
    return candidates[number - 1] if 1 <= number <= len(candidates) else None
