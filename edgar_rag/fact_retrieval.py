"""Deterministic XBRL fact retrieval: filing -> period -> concept + dimensions -> fact.

Steps (no LLM, no vectors):
  1. choose_filing     the company's filing for the requested form and fiscal year (metadata lookup)
  2. resolve_period    'fiscal 2023' inside that filing -> the ~12-month duration (and the instant at its
                       end) counted back from the filing's own period end; 10-Qs use 3-month or
                       year-to-date durations; an explicit date ("at December 31, 2024") is used as is
  3. candidate facts   every numeric fact in those contexts, grouped by semantic key (one fact, many
                       occurrences), with the right kind of unit (USD, shares, per share, pure)
  4. score             word overlap (text_match.f1) between the question and each fact's descriptions:
                       table row labels (with their group header, e.g. "Net sales: Services"), the
                       company's labels (label linkbase, if downloaded), the concept name, the dimension
                       members, and generic accounting synonyms (SYNONYMS below)
  5. decide            best score >= FACT_MIN_SCORE and it covers >= FACT_MIN_COVERAGE of the question's
                       words -> resolved; a close runner-up with a different value -> ambiguous (still
                       reported, with the alternatives); otherwise not_found

Ties are broken the same way every time (see score_candidates): the score with the company's own
words kept, the match of the filing's row labels, the match of the concept name, whether the question
names the fact's dimension members, synonym priority, a fact shown in a financial statement
(taxonomy) or a table, more occurrences, and finally document order.
"""

from datetime import date, timedelta
from decimal import Decimal

from edgar_rag import fact_store
from edgar_rag.config import FACT_AMBIGUITY_MARGIN, FACT_MIN_COVERAGE, FACT_MIN_SCORE
from edgar_rag.taxonomy import statement_concepts
from edgar_rag.text_match import camel_tokens, f1, tokens

# Generic accounting wording -> standard concepts (most specific first). They act as extra labels:
# a question saying "capital expenditures" matches a fact tagged PaymentsToAcquirePropertyPlantAndEquipment
# even when the filing's row label reads "Additions to property, plant and equipment".
REVENUE = ["us-gaap:Revenues", "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
           "us-gaap:RevenuesNetOfInterestExpense", "us-gaap:SalesRevenueNet",
           "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax"]
SYNONYMS = {
    "revenue": REVENUE, "total revenue": REVENUE, "net revenue": REVENUE, "net sales": REVENUE, "sales": REVENUE,
    # "Consolidated net income" includes the noncontrolling interests' share (ProfitLoss); plain "net income"
    # usually means the part attributable to the company (NetIncomeLoss).
    "consolidated net income": ["us-gaap:ProfitLoss"],
    "net income": ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss",
                   "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic"],
    "net earnings": ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss"],
    "net loss": ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss"],
    "operating income": ["us-gaap:OperatingIncomeLoss"],
    "gross profit": ["us-gaap:GrossProfit"],
    "cost of sales": ["us-gaap:CostOfRevenue", "us-gaap:CostOfGoodsAndServicesSold"],
    "cost of revenue": ["us-gaap:CostOfRevenue", "us-gaap:CostOfGoodsAndServicesSold"],
    "research and development": ["us-gaap:ResearchAndDevelopmentExpense",
                                 "us-gaap:ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"],
    "cash provided by operating activities": ["us-gaap:NetCashProvidedByUsedInOperatingActivities"],
    "cash from operations": ["us-gaap:NetCashProvidedByUsedInOperatingActivities"],
    "operating cash flow": ["us-gaap:NetCashProvidedByUsedInOperatingActivities"],
    "financing activities": ["us-gaap:NetCashProvidedByUsedInFinancingActivities"],
    "investing activities": ["us-gaap:NetCashProvidedByUsedInInvestingActivities"],
    "capital expenditures": ["us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
                             "us-gaap:PaymentsToAcquireProductiveAssets"],
    "total assets": ["us-gaap:Assets"],
    "total liabilities": ["us-gaap:Liabilities"],
    "stockholders equity": ["us-gaap:StockholdersEquity",
                            "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
    "cash and cash equivalents": ["us-gaap:CashAndCashEquivalentsAtCarryingValue"],
    "shares outstanding": ["dei:EntityCommonStockSharesOutstanding"],
    "diluted earnings per share": ["us-gaap:EarningsPerShareDiluted"],
    "basic earnings per share": ["us-gaap:EarningsPerShareBasic"],
}
SYNONYM_TOKENS = {phrase: tokens(phrase) for phrase in SYNONYMS}

USD, SHARES, PURE = "iso4217:USD", "xbrli:shares", "xbrli:pure"


# ---------------------------------------------------------------- 1. filing
def filing_for_date(conn, ticker, form, on_date):
    """The filing a dated question points at: the one whose period ends on that date, else the one whose
    cover date falls between its period end and its filing date (e.g. shares outstanding on Jan 28)."""
    rows = fact_store.find_filings(conn, ticker, form)
    for row in rows:
        if row["period_end_date"] == on_date:
            return row
    for row in rows:
        if (row["period_end_date"] or "") < on_date <= (row["filing_date"] or ""):
            return row
    return None


def choose_filing(conn, ticker, form=None, fiscal_year=None, on_date=None, fiscal_quarter=None):
    """(filing row, note). With a date and no fiscal year, see filing_for_date. With a fiscal year, a
    filing whose own fiscal year focus matches is used (and, for a 10-Q, whose fiscal period focus is
    the quarter asked for); if two match (a mis-tagged year), the one whose period ends in that calendar
    year wins. Without either, the latest filing of the form. Returns (None, reason) when nothing matches."""
    form = (form or "10-K").upper()
    if on_date and not fiscal_year:
        # The date is more specific than a guessed form: a quarter-end date points at a 10-Q.
        for candidate_form in (form, "10-Q" if form == "10-K" else "10-K"):
            row = filing_for_date(conn, ticker, candidate_form, on_date)
            if row:
                return row, None if candidate_form == form else f"the date {on_date} belongs to a {candidate_form}"
    rows = fact_store.find_filings(conn, ticker, form, fiscal_year)
    if form == "10-Q" and fiscal_quarter:
        if fiscal_quarter == "Q4":
            return None, "a fourth quarter has no 10-Q; it is reported only inside the 10-K's full year"
        rows = [r for r in rows if r["fiscal_period_focus"] == fiscal_quarter]
    if not rows:
        return None, f"no {form} for {ticker} with fiscal year {fiscal_year} {fiscal_quarter or ''} in the fact store"
    if len(rows) > 1 and fiscal_year:
        same_year = [r for r in rows if (r["period_end_date"] or "")[:4] == str(fiscal_year)]
        if len(same_year) == 1:
            return same_year[0], f"{len(rows)} filings tagged fiscal {fiscal_year}; chose the one ending in {fiscal_year}"
        return rows[0], f"{len(rows)} filings tagged fiscal {fiscal_year}; chose the latest"
    return rows[0], None


# ---------------------------------------------------------------- 2. period
def annual_ends(contexts):
    """Distinct end dates of ~12-month durations, newest first."""
    return sorted({c["end_date"] for c in contexts.values()
                   if c["period_type"] == "duration" and 350 <= (c["duration_days"] or 0) <= 380}, reverse=True)


def nearest_end(ends, target, tolerance_days=10):
    target = date.fromisoformat(target)
    close = [e for e in ends if abs((date.fromisoformat(e) - target).days) <= tolerance_days]
    return min(close, key=lambda e: abs((date.fromisoformat(e) - target).days)) if close else None


def resolve_period(conn, filing, fiscal_year=None, dates=(), quarter_kind=None):
    """The contexts a question's period refers to, inside one filing.

    Returns {'durations': {(start, end)}, 'instants': {end}, 'label': str, 'status', 'reason'}.
    fiscal_year counts back from the filing's own fiscal year focus: in Apple's FY2024 10-K,
    fiscal 2023 is the year before the current one (whatever its calendar dates are).
    """
    contexts = fact_store.context_rows(conn, filing["accession"])
    end_date = filing["period_end_date"] or filing["report_date"]
    durations, instants = set(), set()

    if dates:
        for d in dates:
            instants.add(d)
            spans = [(c["start_date"], c["end_date"], c["duration_days"]) for c in contexts.values()
                     if c["period_type"] == "duration" and c["end_date"] == d]
            durations |= pick_durations(spans, filing["form"], quarter_kind)
        return {"durations": durations, "instants": instants, "label": " / ".join(dates), "status": "ok",
                "reason": None}

    offset = (filing["fiscal_year_focus"] - fiscal_year) if fiscal_year and filing["fiscal_year_focus"] else 0
    if offset < 0:
        return {"durations": set(), "instants": set(), "label": f"FY{fiscal_year}", "status": "unresolved",
                "reason": f"fiscal {fiscal_year} is after this filing's fiscal year {filing['fiscal_year_focus']}"}

    if filing["form"] == "10-K":
        ends = annual_ends(contexts)
        target = nearest_end(ends, (date.fromisoformat(end_date) - timedelta(days=365 * offset)).isoformat())
        if target is None:
            return {"durations": set(), "instants": set(), "label": f"FY{fiscal_year}", "status": "unresolved",
                    "reason": f"no 12-month period {offset} year(s) before {end_date} in this filing"}
        spans = [(c["start_date"], c["end_date"], c["duration_days"]) for c in contexts.values()
                 if c["period_type"] == "duration" and c["end_date"] == target]
        durations = pick_durations(spans, "10-K", quarter_kind)
        if quarter_kind == "quarter" and not durations:
            return {"durations": set(), "instants": set(), "label": f"fourth quarter ended {target}",
                    "status": "unresolved",
                    "reason": "this 10-K reports no three-month period; a fourth quarter would have to be derived "
                              "as the full year minus the nine-month 10-Q figure"}
        instants = {target}
        label = f"{'three months' if quarter_kind == 'quarter' else 'fiscal year'} ended {target}"
    else:
        target_end = (date.fromisoformat(end_date) - timedelta(days=365 * offset)).isoformat()
        quarter_ends = {c["end_date"] for c in contexts.values() if c["period_type"] == "duration"}
        target = nearest_end(quarter_ends, target_end)
        if target is None:
            return {"durations": set(), "instants": set(), "label": target_end, "status": "unresolved",
                    "reason": f"no period ending near {target_end} in this filing"}
        spans = [(c["start_date"], c["end_date"], c["duration_days"]) for c in contexts.values()
                 if c["period_type"] == "duration" and c["end_date"] == target]
        durations = pick_durations(spans, filing["form"], quarter_kind)
        label = f"{'year to date' if quarter_kind == 'ytd' else 'three months'} ended {target}"
        instants = {target}
    return {"durations": durations, "instants": instants, "label": label, "status": "ok", "reason": None}


def pick_durations(spans, form, quarter_kind):
    """From durations ending on one date, keep the length the question means:
    'ytd' -> the longest one shorter than a year; 'quarter' (or any 10-Q question) -> ~3 months;
    otherwise (a 10-K year) -> ~12 months."""
    if quarter_kind == "ytd":
        partial = [days for _, _, days in spans if days < 350]
        return {(s, e) for s, e, days in spans if partial and days == max(partial)}
    if quarter_kind == "quarter" or form == "10-Q":
        return {(s, e) for s, e, days in spans if 80 <= days <= 100}
    return {(s, e) for s, e, days in spans if 350 <= days <= 380}


# ---------------------------------------------------------------- 3 + 4. candidates and scores
def expected_units(question_tokens, question):
    """Which unit kinds the question can be about. Money unless it mentions shares / per share / percent."""
    text = question.lower()
    if "per share" in text or "eps" in question_tokens:
        return {f"{USD}/{SHARES}"}
    if "share" in question_tokens and "outstanding" in question_tokens or "how many" in text and "share" in question_tokens:
        return {SHARES}
    if "%" in text or "percent" in text or "percentage" in text or "rate" in question_tokens:
        return {PURE}
    return {USD}


def company_words(filing):
    return frozenset(tokens(f"{filing['company_name']} {filing['ticker']}")) | {filing["ticker"].lower()}


def candidate_facts(conn, filing, period, units, drop):
    """Numeric facts in the period's contexts, one entry per semantic key (with all its occurrences)."""
    accession = filing["accession"]
    contexts = fact_store.context_rows(conn, accession)
    dims = fact_store.context_dimensions(conn, accession)
    unit_measures = {u: r["measure"] for u, r in fact_store.unit_rows(conn, accession).items()}
    wanted = [cid for cid, c in contexts.items() if c["parse_status"] == "ok" and (
        period is None     # every period (used to find the best concept before looking at dates)
        or (c["period_type"] == "duration" and (c["start_date"], c["end_date"]) in period["durations"])
        or (c["period_type"] == "instant" and c["end_date"] in period["instants"]))]
    # Cover-page facts (dei:...) carry their own dates, e.g. shares outstanding on a February date.
    cover = [cid for cid, c in contexts.items() if c["period_type"] == "instant" and c["end_date"] > (
        filing["period_end_date"] or "")]
    facts = fact_store.facts_for_contexts(conn, accession, sorted(set(wanted + cover))) if wanted or cover else []

    grouped = {}
    for fact in facts:
        if fact["parse_status"] != "ok" or unit_measures.get(fact["unit_id"]) not in units:
            continue
        if fact["context_id"] in cover and fact["context_id"] not in wanted and not fact["concept"].startswith("dei:"):
            continue
        grouped.setdefault(fact["semantic_key"], []).append(fact)

    candidates = []
    for key, group in grouped.items():
        canonical = next((f for f in group if f["is_canonical"]), group[0])
        context_dims = dims.get(canonical["context_id"], [])
        member_words = set()
        for d in context_dims:
            member_words |= camel_tokens(d["member"] or d["typed_value"] or "", drop)
        candidates.append({
            "semantic_key": key, "fact": canonical, "occurrences": group,
            "context": contexts[canonical["context_id"]], "dimensions": context_dims,
            "unit": unit_measures.get(canonical["unit_id"]), "member_words": member_words,
        })
    return candidates


def descriptions(candidate, labels, drop, question_tokens):
    """Token sets describing a candidate: [(source, tokens)]."""
    members = candidate["member_words"]
    concept = candidate["fact"]["concept"]
    found = [("concept", camel_tokens(concept, drop) | members)]
    for label in labels.get(concept, []):
        found.append((f"label: {label}", tokens(label, drop) | members))
    for occurrence in candidate["occurrences"]:
        if occurrence["row_label"]:
            row = occurrence["row_label"]
            found.append((f"row: {row}", tokens(row, drop) | members))
            if occurrence["row_group"]:
                found.append((f"row: {occurrence['row_group']} {row}",
                              tokens(f"{occurrence['row_group']} {row}", drop) | members))
    for phrase, phrase_tokens in SYNONYM_TOKENS.items():
        if concept in SYNONYMS[phrase] and phrase_tokens <= question_tokens:
            found.append((f"synonym: {phrase}", phrase_tokens | members))
    return found


def synonym_rank(concept, question_tokens):
    ranks = [SYNONYMS[p].index(concept) for p, t in SYNONYM_TOKENS.items()
             if concept in SYNONYMS[p] and t <= question_tokens]
    return min(ranks) if ranks else 99


def score_candidates(conn, filing, candidates, question_tokens, full_question_tokens, drop):
    """Score and sort candidates. The main score is the best F1 over all descriptions; ties are broken by
      score_full     the same with the company's own words kept ("Walmart U.S." is a segment name)
      row_score      how well the filing's own row labels match (no dimension words): a fact whose
                     visible label says something else is less likely the one asked for
      concept_score  how well the concept name (its labels, or a synonym phrase in the question) matches
      specific       the question names all of the fact's dimension members
    then synonym priority, statement presence, table presence, occurrences and document order."""
    labels = fact_store.labels_for(conn, filing["accession"])
    in_statements = statement_concepts(conn, filing["accession"]) if filing["taxonomy_loaded"] else set()
    for candidate in candidates:
        concept = candidate["fact"]["concept"]
        scored = [(f1(question_tokens, words), source, words) for source, words in
                  descriptions(candidate, labels, drop, question_tokens)]
        best = max(scored, key=lambda s: s[0])
        candidate["score"] = round(best[0], 4)
        candidate["matched_by"] = best[1]
        candidate["matched_words"] = sorted(question_tokens & best[2])
        full = dict(candidate, member_words=set().union(*[camel_tokens(d["member"] or d["typed_value"] or "")
                                                           for d in candidate["dimensions"]]))
        candidate["score_full"] = round(max(f1(full_question_tokens, words) for _, words in
                                            descriptions(full, labels, frozenset(), full_question_tokens)), 4)
        rows = [o["row_label"] for o in candidate["occurrences"] if o["row_label"]]
        rows += [f"{o['row_group']} {o['row_label']}" for o in candidate["occurrences"] if o["row_group"]]
        candidate["row_score"] = round(max([f1(question_tokens, tokens(r, drop)) for r in rows] or [0]), 4)
        names = [camel_tokens(concept, drop)] + [tokens(label, drop) for label in labels.get(concept, [])]
        # A synonym phrase the question contains also names its preferred (first) concept, so the most
        # specific phrase wins: "consolidated net income" -> ProfitLoss over "net income" -> NetIncomeLoss.
        names += [t for p, t in SYNONYM_TOKENS.items() if SYNONYMS[p][0] == concept and t <= question_tokens]
        candidate["concept_score"] = round(max(f1(question_tokens, words) for words in names), 4)
        candidate["specific"] = bool(candidate["member_words"]) and candidate["member_words"] <= question_tokens
        candidate["unmatched_members"] = sorted(candidate["member_words"] - question_tokens)
        candidate["in_statement"] = concept in in_statements
    candidates.sort(key=lambda c: (-c["score"], -c["score_full"], -c["row_score"], -c["concept_score"],
                                   not c["specific"], synonym_rank(c["fact"]["concept"], question_tokens),
                                   not c["in_statement"], not any(o["row_label"] for o in c["occurrences"]),
                                   -len(c["occurrences"]), c["fact"]["n"]))
    return candidates


def indistinguishable(a, b, margin=FACT_AMBIGUITY_MARGIN):
    """True when no tie-breaker separates two candidates by more than the margin."""
    return all(abs(a[key] - b[key]) <= margin for key in ("score", "score_full", "row_score", "concept_score")) \
        and a["specific"] == b["specific"]


# ---------------------------------------------------------------- 5. decide
def matches_value(value, stated):
    """A figure written in the question matches a fact when they differ by at most one unit of the
    figure's last written digit: '$10.649B' matches 10,649,000,000 but not 10,631,000,000."""
    stated = Decimal(stated)
    one_unit = Decimal(1).scaleb(stated.as_tuple().exponent)
    return stated != 0 and abs(abs(Decimal(value)) - abs(stated)) <= one_unit


def resolve_fact(conn, filing, question, period, metric_text=None, stated_value=None):
    """Find the fact a question (or one operand of a calculation) asks for.

    metric_text: the words to match (default: the whole question).
    stated_value: a figure given in the question; facts equal to it (within tolerance) are preferred,
                  and a mismatch is reported instead of silently trusting either side.
    Returns {'status': 'resolved' | 'ambiguous' | 'not_found', 'best', 'alternatives', 'reason', ...}.
    """
    drop = company_words(filing)
    question_tokens = tokens(metric_text or question, drop)
    full_question_tokens = tokens(metric_text or question)
    result = {"status": "not_found", "best": None, "alternatives": [], "reason": None,
              "question_tokens": sorted(question_tokens), "period": period["label"], "stated_value": stated_value}
    if period["status"] != "ok":
        result["reason"] = period["reason"]
        return result
    if not question_tokens:
        result["reason"] = "no content words to match"
        return result

    units = expected_units(question_tokens, metric_text or question)
    candidates = candidate_facts(conn, filing, period, units, drop)
    if not candidates:
        result["reason"] = f"no {', '.join(sorted(units))} facts for {period['label']}"
        return result
    ranked = score_candidates(conn, filing, candidates, question_tokens, full_question_tokens, drop)

    if stated_value is not None:
        agreeing = [c for c in ranked if matches_value(c["fact"]["value"], stated_value) and c["score"] > 0]
        if agreeing:
            result.update(status="resolved", best=agreeing[0], alternatives=agreeing[1:4],
                          reason="matches the figure stated in the question")
            return result
        result["reason"] = "no fact equals the figure stated in the question"

    best = ranked[0]
    result["alternatives"] = ranked[1:4]

    # What before when: if the best-matching concept (over all periods) has no fact in this period,
    # say so instead of settling for a weaker concept that happens to have one.
    overall = score_candidates(conn, filing, candidate_facts(conn, filing, None, units, drop),
                               question_tokens, full_question_tokens, drop)[0]
    same_kind = lambda c: (c["fact"]["concept"], c["context"]["dims_key"])
    if overall["score"] >= FACT_MIN_SCORE and overall["score"] > best["score"] + FACT_AMBIGUITY_MARGIN \
            and same_kind(overall) != same_kind(best):
        result["reason"] = (f"{overall['fact']['concept']} ({overall['matched_by']}) matches best but is not "
                            f"reported for {period['label']}")
        result["best_guess"] = best
        return result

    if best["score"] < FACT_MIN_SCORE:
        result["reason"] = (result["reason"] + "; " if result["reason"] else "") + \
            f"best match score {best['score']} < {FACT_MIN_SCORE}"
        result["best_guess"] = best
        return result
    coverage = len(best["matched_words"]) / len(question_tokens)
    if coverage < FACT_MIN_COVERAGE:
        result["reason"] = (f"the best fact ({best['fact']['concept']}) covers only {best['matched_words']} "
                            f"of {sorted(question_tokens)}; it is part of the answer at most")
        result["best_guess"] = best
        return result
    result["best"] = best
    rivals = [c for c in ranked[1:] if indistinguishable(best, c)
              and Decimal(c["fact"]["value"]) != Decimal(best["fact"]["value"])]
    if rivals:
        result["status"] = "ambiguous"
        result["alternatives"] = rivals[:4]
        result["reason"] = f"{len(rivals)} other fact(s) match equally well with different values"
    else:
        result["status"] = "resolved"
    return result


# ---------------------------------------------------------------- text blocks (narrative routing)
def best_text_block(conn, filing, question):
    """The notes / policy text block whose concept name best matches the question, or None."""
    drop = company_words(filing)
    question_tokens = tokens(question, drop)
    rows = conn.execute("SELECT n, concept FROM facts WHERE accession = ? AND kind = 'nonnumeric' AND "
                        "concept LIKE '%TextBlock' AND parse_status = 'ok' ORDER BY n", (filing["accession"],))
    labels = fact_store.labels_for(conn, filing["accession"])
    best = None
    for row in rows:
        options = [camel_tokens(row["concept"], drop) - {"disclosure", "text", "block", "policy"}]
        options += [tokens(label, drop) - {"disclosure", "text", "block", "policy"}
                    for label in labels.get(row["concept"], [])]
        score = max(f1(question_tokens, words) for words in options if words) if any(options) else 0
        if best is None or score > best[0]:
            best = (score, row["n"], row["concept"])
    if best and best[0] >= FACT_MIN_SCORE:
        return {"n": best[1], "concept": best[2], "score": round(best[0], 4)}
    return None
