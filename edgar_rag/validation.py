"""Deterministic validation of retrieved evidence, before anything reaches the synthesis LLM.

validate_fact checks that a retrieved fact is internally consistent and fits the plan:
  parse          the fact was fully resolved at ingestion (no missing context/unit/transform)
  concept        its QName prefix resolved to a namespace
  context        its context exists and was resolved; entity is the filer
  unit           its unit exists and was resolved
  value          re-deriving the value from the displayed text (transform, scale, sign) gives the stored value
  period         the context's period is the one the plan asked for
  dimensions     dimensional facts only when the question named the member(s)
  duplicates     inconsistent duplicates are reported with their other values
  location       the fact has a document location (a visible stand-in for hidden facts)
  calculation    (taxonomy loaded) the calculation-linkbase children add up to the value

Errors make the fact invalid; warnings are passed on to the answer. Nothing is repaired here.
check_answer_numbers then verifies that every number the synthesis LLM wrote is backed by evidence.
"""

import re
from decimal import Decimal

from edgar_rag import fact_store
from edgar_rag.ixbrl import numeric_value
from edgar_rag.ixt import TransformError
from edgar_rag.question_filters import MONTHS
from edgar_rag.taxonomy import calculation_children


def validate_fact(conn, filing, candidate, period):
    fact, context = candidate["fact"], candidate["context"]
    accession = filing["accession"]
    checks, errors, warnings = {}, [], []

    def check(name, ok, message, error=True):
        checks[name] = "ok" if ok else ("fail" if error else "warn")
        if not ok:
            (errors if error else warnings).append(message)

    check("parse", fact["parse_status"] == "ok", f"fact not resolved at ingestion: {fact['reason']}")
    check("concept", fact["concept_ns"] is not None, f"concept prefix not declared: {fact['concept']}")
    check("context", context is not None and context["parse_status"] == "ok", "context missing or unresolved")
    if context is not None:
        filer = (filing["cik"] or "").lstrip("0")
        check("entity", (context["entity_id"] or "").lstrip("0") == filer,
              f"context entity {context['entity_id']} is not the filer {filing['cik']}", error=False)
    units = fact_store.unit_rows(conn, accession)
    unit = units.get(fact["unit_id"])
    check("unit", unit is not None and unit["parse_status"] == "ok", f"unit {fact['unit_id']} missing or unresolved")

    try:
        fmt_local = fact["format"].rpartition(":")[2] if fact["format"] else None
        recomputed = numeric_value(fact["display_text"] or "", fact["format_ns"], fmt_local, fact["scale"], fact["sign"])
        check("value", recomputed == Decimal(fact["value"]),
              f"value {fact['value']} does not re-derive from '{fact['display_text']}' (got {recomputed})")
    except (TransformError, TypeError) as error:
        check("value", False, f"value cannot be re-derived: {error}")

    if context is not None and period is not None:
        in_period = ((context["start_date"], context["end_date"]) in period["durations"]
                     if context["period_type"] == "duration" else context["end_date"] in period["instants"])
        is_cover = fact["concept"].startswith("dei:")
        check("period", in_period or is_cover,
              f"period {context['start_date']}..{context['end_date']} is not {period['label']}")

    if candidate["dimensions"]:
        check("dimensions", not candidate["unmatched_members"],
              f"dimensional fact ({candidate['fact']['context_id']}) has members the question doesn't name: "
              f"{', '.join(candidate['unmatched_members'])}", error=False)
    else:
        checks["dimensions"] = "ok"

    if fact["duplicate_status"] == "inconsistent":
        others = sorted({o["value"] for o in candidate["occurrences"]})
        check("duplicates", False, f"inconsistent duplicate values in the filing: {', '.join(others)}")
    else:
        checks["duplicates"] = fact["duplicate_status"] or "n/a"

    has_location = bool(fact["dom_path"]) and (not fact["hidden"] or bool(fact["visible_path"]))
    check("location", has_location, "hidden fact with no visible occurrence in the document", error=False)

    if filing["taxonomy_loaded"]:
        checks["calculation"], message = calculation_check(conn, filing, candidate)
        if checks["calculation"] == "mismatch":
            warnings.append(message)
    else:
        checks["calculation"] = "n/a (taxonomy not loaded)"

    return {"valid": not errors, "checks": checks, "errors": errors, "warnings": warnings}


def calculation_check(conn, filing, candidate):
    """Sum the calculation children (same context and unit) and compare within the facts' precision."""
    fact = candidate["fact"]
    children = calculation_children(conn, filing["accession"], fact["concept"])
    if not children:
        return "n/a", None
    by_role = {}
    for child, weight, role in children:
        by_role.setdefault(role, []).append((child, weight))
    for role, items in by_role.items():
        total, precision, complete = Decimal(0), Decimal(0), True
        for child, weight in items:
            row = conn.execute("SELECT value, decimals FROM facts WHERE accession = ? AND concept = ? AND "
                               "context_id = ? AND unit_id IS ? AND parse_status = 'ok' AND is_canonical = 1",
                               (filing["accession"], child, fact["context_id"], fact["unit_id"])).fetchone()
            if row is None:
                complete = False
                break
            total += Decimal(row["value"]) * Decimal(str(weight or 1))
            if row["decimals"] not in (None, "INF"):
                precision += Decimal(1).scaleb(-int(row["decimals"]))
        if complete:
            if abs(total - Decimal(fact["value"])) <= max(precision, Decimal("0.5")):
                return "ok", None
            return "mismatch", f"calculation children in {role} sum to {total}, fact is {fact['value']}"
    return "incomplete", None


# ---------------------------------------------------------------- answer check
DIGITS = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
NUMBER_RE = re.compile(rf"-?\$?\(?{DIGITS}\)?\s*(?:%|percent|trillion|billion|million|thousand|bn|mn|[BMK]\b)?",
                       re.IGNORECASE)
# Dates, form names, citations and references are not amounts: "December 31, 2024", "2024-09-28",
# "52-week", "10-K", "[10]", "Note 7". LLMs often write dates with non-breaking hyphens (U+2011).
HYPHEN = "[-‐‑‒–]"
NOT_AMOUNT_RE = re.compile(
    rf"\b(?:{MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b|\b(?:{MONTHS})\.?\s+\d{{4}}\b"
    rf"|\b\d{{4}}{HYPHEN}\d{{2}}{HYPHEN}\d{{2}}\b|\b\d{{1,2}}/\d{{1,2}}/\d{{2,4}}\b|\b\d+{HYPHEN}(?:week|day|month|year)s?\b"
    rf"|\b10{HYPHEN}[KQ]\b|\bFY\s?\d{{2,4}}\b|\bQ[1-4]\b|[\[【]\d+[\]】]"
    r"|\b(?:Note|Item|Part|Section)\s+\d+[A-Z]?\b", re.IGNORECASE)
SCALE = {"trillion": 12, "billion": 9, "bn": 9, "b": 9, "million": 6, "mn": 6, "m": 6, "thousand": 3, "k": 3}


def written_numbers(text):
    """[(text, value, step)] amounts in an answer, with scale words applied. step is one unit of the last
    written digit ('$8.1 billion' -> 0.1 billion), i.e. how precisely the number was written.
    Dates, bare years and small counts ("[1]") are skipped."""
    found = []
    for match in NUMBER_RE.finditer(NOT_AMOUNT_RE.sub(" ", text)):
        raw = match.group(0).strip()
        digits = re.search(DIGITS, raw).group(0).replace(",", "")
        if re.fullmatch(r"(19|20)\d\d", digits) or re.fullmatch(r"\d", digits):
            continue
        value = Decimal(digits)
        step = Decimal(1).scaleb(value.as_tuple().exponent)
        word = re.search(r"(trillion|billion|million|thousand|bn|mn|[BMK])\s*$", raw, re.IGNORECASE)
        if word:
            value, step = value.scaleb(SCALE[word.group(1).lower()]), step.scaleb(SCALE[word.group(1).lower()])
        found.append((raw, value, step))
    return found


def check_answer_numbers(answer, evidence_values, question):
    """Numbers in the answer that no evidence value (fact, derivation, question figure) supports.
    Values are compared as magnitudes at every common display scale (units, thousands, millions, billions,
    percent). A number is supported when it equals a value to within one unit of its own last digit:
    '$8.1 billion' supports 8,051,000,000, but '$8,062 million' does not."""
    supported = [abs(Decimal(str(v))) for v in evidence_values if v is not None]
    supported += [abs(v) for _, v, _ in written_numbers(question)]
    unsupported = []
    for raw, value, step in written_numbers(answer):
        value = abs(value)
        ok = any(abs(value - target * Decimal(10) ** -s) <= step
                 for target in supported if target for s in (0, 3, 6, 9, -2, 2))
        if not ok and value != 0:
            unsupported.append(raw)
    return unsupported
