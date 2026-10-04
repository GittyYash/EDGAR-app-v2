"""LLM-written SQL over the XBRL fact store: the LLM writes the search query, code does everything else.

What the LLM gets
  SCHEMA_GUIDE   the fact store's tables and the XBRL rules behind them (concept, context, unit,
                 dimensions, durations vs instants, scale and sign already applied, duplicates)
  filing brief   the filing already chosen by the rules (accession, form, fiscal year, period end)
  per role       the metric words, the period the rules resolved (exact start/end dates), a figure the
                 question states, and hints: the filing's facts in that period whose concept / row label
                 share words with the metric (concept, dims_key, row label, unit; no values)
What it returns
  one ```sql block per role (a fact question has one role, 'answer'; a calculation has its operands),
  each a single SELECT whose result has the columns accession and n, best row first.

What code does
  runs each query on a read-only connection (only reads are authorized, time and row limits), reads the
  facts back by (accession, n) and maps them to their canonical occurrence, validates the first row with
  validation.validate_fact (period, dimensions, value re-derivation, ...). A failed role (SQL error, no rows,
  wrong columns, a row from another filing, a fact that fails validation) is sent back with the problem,
  up to SQL_MAX_ATTEMPTS calls. The values in the answer always come from the database, never from the LLM.
"""

import re
import sqlite3
import time
from pathlib import Path

from edgar_rag import fact_store
from edgar_rag.config import SQL_HINTS_PER_ROLE, SQL_MAX_ATTEMPTS, SQL_MAX_ROWS, SQL_TIMEOUT_SECONDS
from edgar_rag.fact_retrieval import (candidate_facts, company_words, expected_units, matches_value,
                                      score_candidates)
from edgar_rag.text_match import camel_tokens, tokens
from edgar_rag.validation import validate_fact

SCHEMA_GUIDE = """You write SQLite queries that find facts in an XBRL fact store built from SEC inline-XBRL filings
(10-K, 10-Q). Every table is keyed by `accession` (one filing); always filter on it.

TABLES
facts             one row per inline-XBRL element, i.e. one occurrence of a fact in the document
  n               document-order number; (accession, n) identifies the row
  concept         QName: 'us-gaap:Revenues', 'us-gaap:NetIncomeLoss', 'dei:EntityCommonStockSharesOutstanding',
                  or a company extension such as 'aapl:...'
  kind            'numeric' | 'nonnumeric'
  context_id      -> contexts
  unit_id         -> units (NULL for nonnumeric facts)
  value           exact value as text, ALREADY scaled and signed: '391035000000' = $391,035 million;
                  a loss is negative ('-19233000000'). Never multiply by scale or flip the sign.
  value_num       the same value as a float (for comparisons and sorting)
  display_text    the text as printed ('391,035'), before scale and sign
  row_label       label of the table row the value is in, e.g. 'Total net sales' (NULL outside tables)
  row_group       the header row above it, e.g. 'Net sales:'
  section         the item it appears in, e.g. 'Item 8. Financial Statements and Supplementary Data';
                  often NULL, so never filter on it
  is_canonical    1 for exactly one occurrence of each distinct fact; use f.is_canonical = 1
  parse_status    'ok' unless the fact could not be resolved; use f.parse_status = 'ok'
contexts          (accession, context_id): the period and dimensions of a fact
  period_type     'duration' (has start_date and end_date) | 'instant' (only end_date)
  start_date, end_date   ISO dates 'YYYY-MM-DD'
  duration_days   e.g. 364 for a fiscal year, 91 for a quarter
  dims_key        '' when the fact has no dimensions (the company-wide total), otherwise
                  'Axis=Member;Axis=Member', e.g. 'srt:ProductOrServiceAxis=us-gaap:ServiceMember'
context_dims      (accession, context_id, axis, member): one row per dimension of a context
units             (accession, unit_id, measure): 'iso4217:USD', 'xbrli:shares', 'iso4217:USD/xbrli:shares',
                  'xbrli:pure' (ratios: 0.25 = 25%)

XBRL RULES
- A fact is concept + context (entity, period, dimensions) + unit. The same fact is often printed several
  times (statement, notes, MD&A); is_canonical = 1 keeps one row per fact.
- Income-statement and cash-flow items are durations; balance-sheet items are instants (at end_date).
- Totals for the whole company have dims_key = ''. Breakdowns (segment, product/service, geography,
  class of stock, ...) are dimensional facts. Use a dimension only when the question names that breakdown,
  and then match its member, e.g. c.dims_key LIKE '%ServiceMember%' or a context_dims join.
- Companies choose different concepts for the same idea (revenue: us-gaap:Revenues,
  us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax, ...). The row_label shows the company's own
  wording; f.row_label LIKE '%net sales%' is a good way to find its choice.
- Net income: us-gaap:NetIncomeLoss is the part attributable to the company (the parent);
  us-gaap:ProfitLoss is consolidated net income INCLUDING noncontrolling interests ("including
  noncontrolling interests", "consolidated net income"); us-gaap:NetIncomeLossAttributableToNoncontrollingInterest
  is only the noncontrolling interests' share.
- Every figure a question asks for is reported as one fact, totals included. Find that fact; never return
  parts to be added up.

QUERY PATTERN
SELECT f.accession, f.n, f.concept, f.row_label, c.start_date, c.end_date, c.dims_key, u.measure
FROM facts f
JOIN contexts c ON c.accession = f.accession AND c.context_id = f.context_id
JOIN units u ON u.accession = f.accession AND u.unit_id = f.unit_id
WHERE f.accession = '<accession>' AND f.is_canonical = 1 AND f.parse_status = 'ok'
  AND f.concept = 'us-gaap:...' AND c.period_type = 'duration'
  AND c.start_date = '...' AND c.end_date = '...' AND c.dims_key = ''
"""

TASK_PROMPT = """{guide}
FILING
{filing}

ROLES TO FIND
{roles}

Question: {question}

Write one ```sql block per role. Start each block with the comment line `-- role: <role>`.
Each query must return the columns accession and n (other columns are welcome) and select exactly ONE fact:
the one that answers its role, in the period dates given for that role. Filter on concept and dims_key until
only that fact is left; don't use LIMIT 1 or ORDER BY to pick between different facts. The hints are facts that
exist in this filing for that period, but they come from word matching: pick the right one, or search for a
better one.
Reply with the sql blocks only.
"""

REPAIR_PROMPT = """
YOUR PREVIOUS QUERIES
{previous}

PROBLEMS
{problems}

Write corrected queries for these roles only: {roles}. Same format: one ```sql block per role.
"""

SQL_BLOCK_RE = re.compile(r"```(?:sqlite|sql)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
BARE_SQL_RE = re.compile(r"^\s*(?:--[^\n]*\n\s*)*(?:select|with)\b", re.IGNORECASE)
ROLE_RE = re.compile(r"--\s*role\s*:\s*([A-Za-z_]+)", re.IGNORECASE)
COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


# ---------------------------------------------------------------- safe execution
# Reads only: no writes, ATTACH, PRAGMA or schema changes (the connection is also opened read-only).
ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                   getattr(sqlite3, "SQLITE_RECURSIVE", 33)}


def read_only_authorizer(action, *_):
    return sqlite3.SQLITE_OK if action in ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def readonly_connect(conn):
    """A read-only connection to the same database file as `conn`."""
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    ro = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    ro.set_authorizer(read_only_authorizer)
    return ro


def run_query(ro, sql):
    """(column names, rows) of one SELECT, with a time limit and at most SQL_MAX_ROWS rows."""
    statement = sql.strip().rstrip(";").strip()
    if not re.match(r"(select|with)\b", COMMENT_RE.sub(" ", statement).strip(), re.IGNORECASE):
        raise sqlite3.ProgrammingError("only a single SELECT (or WITH ... SELECT) statement is allowed")
    deadline = time.monotonic() + SQL_TIMEOUT_SECONDS
    ro.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)   # non-zero aborts the query
    try:
        cursor = ro.execute(statement)
        columns = [d[0].lower() for d in cursor.description or []]
        return columns, cursor.fetchmany(SQL_MAX_ROWS)
    except sqlite3.OperationalError as error:
        if time.monotonic() > deadline:
            raise sqlite3.OperationalError(f"query took longer than {SQL_TIMEOUT_SECONDS}s "
                                           "(filter on f.accession and use the indexed columns)") from error
        raise
    finally:
        ro.set_progress_handler(None, 0)


# ---------------------------------------------------------------- prompt pieces
def describe_period(period):
    parts = [f"duration from {start} to {end}" for start, end in sorted(period["durations"])]
    parts += [f"instant at {end}" for end in sorted(period["instants"])]
    return f"{period['label']}: " + (" or ".join(parts) or "none")


def describe_filing(filing):
    return (f"accession '{filing['accession']}' | {filing['company_name']} ({filing['ticker']}) {filing['form']} | "
            f"fiscal year focus {filing['fiscal_year_focus']} {filing['fiscal_period_focus'] or ''} | "
            f"period end {filing['period_end_date']}")


def hints(conn, filing, metric, period, limit=SQL_HINTS_PER_ROLE):
    """The filing's facts in this period that best match the metric words (one line per concept + dims),
    from the deterministic scorer. Values are left out on purpose."""
    drop = company_words(filing)
    words, full_words = tokens(metric, drop), tokens(metric)
    if not words:
        return []
    candidates = candidate_facts(conn, filing, period, expected_units(words, metric), drop)
    ranked = score_candidates(conn, filing, candidates, words, full_words, drop) if candidates else []
    lines, seen = [], set()
    for c in ranked:
        key = (c["fact"]["concept"], c["context"]["dims_key"])
        if c["score"] <= 0 or key in seen:
            continue
        seen.add(key)
        rows = sorted({f"{o['row_group'] + ' / ' if o['row_group'] else ''}{o['row_label']}"
                       for o in c["occurrences"] if o["row_label"]})[:2]
        lines.append(f"  - {c['fact']['concept']} | dims_key '{c['context']['dims_key']}' | "
                     f"row: {'; '.join(rows) or '-'} | {c['unit']}")
        if len(lines) == limit:
            break
    return lines


def describe_role(conn, filing, role, hint_cache):
    stated = (f"\n  the question states this figure for it (rounded): {role['stated']:,f}"
              if role["stated"] is not None else "")
    if role["metric"] not in hint_cache:
        hint_cache[role["metric"]] = hints(conn, filing, role["metric"], role["period"])
    listed = "\n".join(hint_cache[role["metric"]]) or "  (no word match; search by concept or row_label)"
    return (f"role '{role['role']}': {role['metric']}\n  period {describe_period(role['period'])}{stated}\n"
            f"  hints:\n{listed}")


def parse_queries(reply, wanted):
    """{role: sql} from the reply's ```sql blocks (or a reply that is bare SQL). With a single role, the
    role label is optional and the first block is taken."""
    queries = {}
    blocks = SQL_BLOCK_RE.findall(reply) or ([reply] if BARE_SQL_RE.match(reply) else [])
    for block in blocks:
        match = ROLE_RE.search(block)
        if match and match.group(1).lower() in wanted:
            queries.setdefault(match.group(1).lower(), block.strip())
    if not queries and blocks and len(wanted) == 1:
        queries[next(iter(wanted))] = blocks[0].strip()
    return queries


# ---------------------------------------------------------------- results -> candidates
def candidate_for(conn, filing, n, metric):
    """The fact at (accession, n) as a candidate dict like fact_retrieval.candidate_facts builds (mapped to
    its canonical occurrence), so validation and the answer template treat both paths the same way."""
    accession = filing["accession"]
    fact = conn.execute("SELECT * FROM facts WHERE accession = ? AND n = ?", (accession, n)).fetchone()
    if fact is None:
        return None
    occurrences = fact_store.occurrences(conn, accession, fact["semantic_key"]) if fact["semantic_key"] else [fact]
    canonical = next((o for o in occurrences if o["is_canonical"]), fact)
    context = conn.execute("SELECT * FROM contexts WHERE accession = ? AND context_id = ?",
                           (accession, canonical["context_id"])).fetchone()
    dimensions = [dict(r) for r in conn.execute("SELECT * FROM context_dims WHERE accession = ? AND context_id = ?",
                                                (accession, canonical["context_id"]))]
    unit = conn.execute("SELECT measure FROM units WHERE accession = ? AND unit_id = ?",
                        (accession, canonical["unit_id"])).fetchone()
    drop = company_words(filing)
    member_words = set()
    for d in dimensions:
        member_words |= camel_tokens(d["member"] or d["typed_value"] or "", drop)
    return {"semantic_key": canonical["semantic_key"], "fact": canonical, "occurrences": occurrences,
            "context": context, "dimensions": dimensions, "unit": unit["measure"] if unit else None,
            "member_words": member_words, "unmatched_members": sorted(member_words - tokens(metric, drop)),
            "score": None, "matched_by": "llm sql", "matched_words": []}


def describe_found(candidate):
    """A fact as shown to the LLM in a repair message (no value)."""
    c = candidate["context"]
    if c is None:
        return f"concept {candidate['fact']['concept']}, context {candidate['fact']['context_id']} missing"
    period = f"{c['start_date']} to {c['end_date']}" if c["period_type"] == "duration" else f"at {c['end_date']}"
    return (f"concept {candidate['fact']['concept']}, period {period}, dims_key '{c['dims_key']}', "
            f"row '{candidate['fact']['row_label'] or '-'}', unit {candidate['unit']}")


def check_role(conn, ro, filing, role, sql, last_attempt=False):
    """Run one role's query and validate its first row. Returns (result, problem or None).
    A result with several different facts is a problem (the query must select one); on the last attempt
    the first row is kept as 'ambiguous', with the others as alternatives."""
    columns, rows = run_query(ro, sql)
    if "accession" not in columns or "n" not in columns:
        return None, f"the result has columns {columns}; it must include accession and n"
    if not rows:
        return None, "the query returned no rows"
    at_accession, at_n = columns.index("accession"), columns.index("n")
    if any(str(r[at_accession]) != filing["accession"] for r in rows):
        return None, f"rows must come from accession '{filing['accession']}' only"
    found, seen = [], set()
    for row in rows:
        candidate = candidate_for(conn, filing, row[at_n], role["metric"])
        if candidate and candidate["semantic_key"] not in seen:
            seen.add(candidate["semantic_key"])
            found.append(candidate)
    if not found:
        return None, "no row's n is a fact of this filing"
    best = found[0]
    if best["fact"]["kind"] != "numeric":
        return None, f"the first row is a nonnumeric fact ({best['fact']['concept']}); a number is needed"
    # Different facts with the same value (e.g. one total tagged twice) don't make an answer uncertain.
    rivals = [c for c in found[1:] if c["fact"]["kind"] == "numeric" and c["fact"]["value"] != best["fact"]["value"]]
    if rivals and not last_attempt:
        listed = "; ".join(describe_found(c) for c in [best, *rivals[:3]])
        return None, f"the query selects {len(rivals) + 1} different facts ({listed}); select only the one that answers"
    validation = validate_fact(conn, filing, best, role["period"])
    if not validation["valid"]:
        return None, f"the first row ({describe_found(best)}) is invalid: {'; '.join(validation['errors'])}"
    reason = "found by LLM-written SQL"
    if role["stated"] is not None and matches_value(best["fact"]["value"], role["stated"]):
        reason = "matches the figure stated in the question (found by LLM-written SQL)"
    elif rivals:
        reason = f"LLM-written SQL still selected {len(rivals) + 1} different facts after {SQL_MAX_ATTEMPTS} attempts"
    return {"status": "ambiguous" if rivals else "resolved", "best": best, "alternatives": rivals[:3], "reason": reason,
            "validation": validation, "period": role["period"]["label"], "question_tokens": [],
            "stated_value": role["stated"]}, None


# ---------------------------------------------------------------- main entry
def find_facts(conn, filing, question, roles, generate):
    """roles: [{'role', 'metric', 'period' (from resolve_period), 'stated'}].

    Returns ({role: result like fact_retrieval.resolve_fact's, plus 'validation'}, log), where log lists
    every attempt: {'attempt', 'role', 'sql', 'problem'}."""
    results, log = {}, []
    pending = {}
    for role in roles:
        if role["period"]["status"] != "ok":
            results[role["role"]] = not_found(role, role["period"]["reason"])
        else:
            pending[role["role"]] = role
    if not pending:
        return results, log

    hint_cache = {}
    prompt = TASK_PROMPT.format(guide=SCHEMA_GUIDE, filing=describe_filing(filing), question=question,
                                roles="\n".join(describe_role(conn, filing, r, hint_cache) for r in pending.values()))
    ro = readonly_connect(conn)
    try:
        feedback = ""
        for attempt in range(1, SQL_MAX_ATTEMPTS + 1):
            reply = generate(prompt + feedback)
            queries = parse_queries(reply, set(pending))
            problems = {}
            for name, role in pending.items():
                sql = queries.get(name)
                if sql is None:
                    problems[name] = "no ```sql block labeled with this role"
                    # Keep the start of the reply: shows whether it was empty, prose, or a format slip.
                    log.append({"attempt": attempt, "role": name, "sql": None, "problem": problems[name],
                                "reply": reply[:500] or "(empty reply)"})
                    continue
                try:
                    result, problem = check_role(conn, ro, filing, role, sql, attempt == SQL_MAX_ATTEMPTS)
                except sqlite3.Error as error:
                    result, problem = None, f"SQL error: {error}"
                log.append({"attempt": attempt, "role": name, "sql": sql, "problem": problem})
                if problem:
                    problems[name] = problem
                else:
                    results[name] = result
            pending = {name: role for name, role in pending.items() if name in problems}
            if not pending:
                break
            previous = "\n\n".join(f"```sql\n{queries[name]}\n```" for name in pending if name in queries)
            feedback = REPAIR_PROMPT.format(previous=previous or "(none)", roles=", ".join(pending),
                                            problems="\n".join(f"- {name}: {problems[name]}" for name in pending))
    finally:
        ro.close()
    for name, role in pending.items():
        last = next(e["problem"] for e in reversed(log) if e["role"] == name)
        results[name] = not_found(role, f"LLM-written SQL failed after {SQL_MAX_ATTEMPTS} attempts: {last}")
    return results, log


def not_found(role, reason):
    return {"status": "not_found", "best": None, "alternatives": [], "reason": reason,
            "period": role["period"]["label"], "question_tokens": [], "stated_value": role["stated"]}
