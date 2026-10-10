"""Step 3 - Ask a question: plan, retrieve (XBRL facts + chunks), validate and answer.

Usage:
    python query.py "What was Apple's total net sales in fiscal 2024?"   # company, form, year from the question
    python query.py "What was Apple's total net sales in fiscal 2024?" --ticker AAPL
    python query.py "..." --ticker AAPL --year 2024 --form 10-K   # explicit filing filters
    python query.py "..." --ticker AAPL --mode facts                # deterministic only: no vectors, no LLM
    python query.py "..." --ticker AAPL --mode vector               # the v1 path: vector search + LLM
    python query.py "..." --ticker AAPL --no-llm                    # hybrid, but skip the LLM explanation
    python query.py "..." --ticker AAPL --llm-planner               # let the LLM pick among ambiguous facts
    python query.py "..." --ticker AAPL --llm-sql always            # the LLM writes the SQL that finds the facts
    python query.py "..." --ticker AAPL --llm-sql fallback          # rules first, LLM SQL for what they miss
    python query.py "..." --ticker AAPL --show-sql                  # print every LLM-written query (with --llm-sql)
    python query.py "..." --ticker AAPL --related                   # also show the concept's taxonomy relations
    python query.py "..." --top-k 5                                 # chunks sent to the LLM
    python query.py "..." --show-chunks                             # also print the retrieved chunks
    python query.py "..." --retrieve-only                           # stop after retrieval (no answer LLM call)
    python query.py "..." --mode vector --no-detect                 # vector mode: don't guess company/form/year

Modes (default hybrid):
  hybrid  numbers come from validated XBRL facts (extract_facts.py) and are rendered by a template; the
          chunks that show those facts come first, then vector hits; the LLM only explains
  facts   the same structured lookup without chunks or LLM
  vector  vector search + LLM answer, as in v1
When --form or --year is not given, it is guessed from the question ("fiscal 2024", "in 2024",
"second quarter", a date, ...). Options you pass always win.
When --ticker is not given, the company is found in the question by rules (a ticker in capitals, the
company's name or a common alias; see question_filters.py). If the rules find none, the LLM picks one
from the fact store's company list (not in facts mode unless --llm-sql / --llm-planner is on); its
answer must be one of those tickers. A question naming several companies stops with a message.
--llm-sql (hybrid / facts): the LLM gets the fact store's schema, the XBRL rules, the resolved period and
word-matched hints, and writes the SELECT that finds each fact; values still come from the database and are
validated. 1-3 LLM calls per question. --llm-planner and --llm-sql still run with --retrieve-only.
"""

import argparse
import json

from edgar_rag import fact_store
from edgar_rag.config import TOP_K
from edgar_rag.pipeline import LLM_SQL_MODES, MODES, answer, retrieve
from edgar_rag.question_filters import detect_ticker, filters_from_question
from edgar_rag.taxonomy import related_concepts


def print_chunks(hits):
    for i, hit in enumerate(hits, start=1):
        score = f"{hit['score']:.3f}" if hit.get("score") is not None else "-"
        print(f"\n--- [{i}] {hit.get('source', '')} score={score} id={hit['id']} ---")
        print(hit["text"])


def print_evidence(plan, evidence):
    print(f"Plan: kind={plan['kind']} period={plan['period']} source={plan['source']}")
    if plan["calculation"]:
        c = plan["calculation"]
        print("  calculation:", c["formula"], [(o["role"], o["metric"], o["fiscal_year"],
                                                str(o["stated"]) if o["stated"] is not None else None)
                                               for o in c["operands"]])
    filing = evidence["filing"]
    if filing:
        print(f"Filing: {filing['ticker']} {filing['form']} fiscal {filing['fiscal_year_focus']} "
              f"(period ending {filing['period_end_date']}) accession {filing['accession']}")
    for item in evidence["facts"]:
        f = item["fact"]
        print(f"\nStructured evidence ({item['role']}):")
        for key in ("concept", "value", "unit", "period", "context_id", "entity", "dimensions", "displayed", "scale",
                    "decimals", "sign", "shown_as", "section", "occurrences", "element_id", "duplicate_status", "match"):
            print(f"  {key:<16} {f[key]}")
        v = f["validation"]
        print(f"  {'validation':<16} {'VALID' if v['valid'] else 'INVALID'} {json.dumps(v['checks'])}")
        for message in v["errors"] + v["warnings"]:
            print(f"    - {message}")
    if evidence["derivation"]:
        d = evidence["derivation"]
        print(f"\nDerivation: {d['formula']} = {d['expression']}, inputs {d['inputs']} -> {d['value']:.6f} {d['unit']}")
    if evidence.get("text_block"):
        print(f"\nNarrative routed to note: {evidence['text_block']}")
    for issue in evidence["issues"]:
        print(f"Note: {issue}")


def print_sql(log):
    for entry in log:
        outcome = f"problem: {entry['problem']}" if entry["problem"] else "ok"
        print(f"\n--- LLM SQL, attempt {entry['attempt']}, role {entry['role']}: {outcome}")
        if entry["sql"]:
            print(entry["sql"])
        elif entry.get("reply"):
            print(f"(reply was) {entry['reply']}")


def main():
    parser = argparse.ArgumentParser(description="Ask a question about the indexed EDGAR filings.")
    parser.add_argument("question", help="the question, in quotes")
    parser.add_argument("--ticker", help="the company, e.g. AAPL (default: detected from the question)")
    parser.add_argument("--form", help="only this form: 10-K or 10-Q")
    parser.add_argument("--year", type=int, help="only this fiscal year, e.g. 2024")
    parser.add_argument("--mode", choices=MODES, default="hybrid", help="retrieval mode (default hybrid)")
    parser.add_argument("--top-k", type=int, default=TOP_K, help=f"chunks to retrieve (default {TOP_K})")
    parser.add_argument("--show-chunks", action="store_true", help="print the retrieved chunks")
    parser.add_argument("--retrieve-only", action="store_true", help="stop after retrieval (no answer LLM call)")
    parser.add_argument("--no-llm", action="store_true", help="hybrid: no LLM explanation for resolved facts")
    parser.add_argument("--llm-planner", action="store_true", help="let the LLM choose among ambiguous facts")
    parser.add_argument("--llm-sql", choices=LLM_SQL_MODES,
                        help="find facts with LLM-written SQL: always, or as a fallback when the rules fail")
    parser.add_argument("--show-sql", action="store_true", help="print the LLM-written queries and their problems")
    parser.add_argument("--related", action="store_true", help="show taxonomy relations of the answer's concept")
    parser.add_argument("--no-detect", action="store_true", help="don't guess --ticker / --form / --year from the question")
    args = parser.parse_args()

    if args.mode == "vector" and (args.llm_sql or args.llm_planner):
        parser.error("--llm-sql / --llm-planner need --mode hybrid or facts")
    ticker = args.ticker.upper() if args.ticker else None
    if not ticker and not args.no_detect:
        # facts mode stays LLM-free unless an --llm-* option already asks for the LLM (as in pipeline.answer).
        llm_allowed = args.mode != "facts" or args.llm_planner or args.llm_sql
        generate = None
        if llm_allowed:
            from edgar_rag.generation import generate
        detection = detect_ticker(args.question, fact_store.companies(fact_store.connect()), generate)
        ticker = detection["ticker"]
        if ticker:
            print(f"Company: {ticker} (detected from '{detection['matched']}' by {detection['source']})")
        elif args.mode != "vector":
            found = (f"it names several companies ({', '.join(detection['candidates'])})" if detection["candidates"]
                     else "no company in the fact store was found in it")
            parser.error(f"--ticker not given and {found}; pass --ticker")
    if args.mode != "vector" and not ticker:
        parser.error("--ticker is required for --mode hybrid / facts with --no-detect")
    detected = {} if args.no_detect else filters_from_question(args.question)
    form = args.form or (detected.get("form") if args.mode == "vector" else None)
    year = args.year or (detected.get("fiscal_year") if args.mode == "vector" else None)
    print(f"Mode: {args.mode}. Filters: ticker={ticker or 'any'} form={form or 'auto'} fiscal_year={year or 'auto'}")

    if args.retrieve_only:
        generate = None
        if args.llm_planner or args.llm_sql:
            from edgar_rag.generation import generate
        result = retrieve(args.question, ticker, form, year, args.top_k, args.mode, generate=generate,
                          llm_planner=args.llm_planner, llm_sql=args.llm_sql)
        result.update(answer="", final_answer=None, answer_source="none (retrieve only)", unsupported_numbers=[])
    else:
        result = answer(args.question, ticker, form, year, args.top_k, args.mode,
                        use_llm=not args.no_llm, llm_planner=args.llm_planner, llm_sql=args.llm_sql)

    if result["plan"]:
        if args.show_sql:
            print_sql(result["evidence"]["sql"])
        print_evidence(result["plan"], result["evidence"])
    hits = result["hits"]
    if args.show_chunks or args.retrieve_only:
        print_chunks(hits)
    if result["answer"]:
        print(f"\n=== Answer ({result['answer_source']}) ===")
        print(result["answer"])
    if result["unsupported_numbers"]:
        print(f"\nWARNING: numbers in the explanation not found in the evidence: {result['unsupported_numbers']}")

    if args.related and result["evidence"] and result["evidence"]["facts"]:
        conn = fact_store.connect()
        accession = result["evidence"]["filing"]["accession"]
        for item in result["evidence"]["facts"]:
            concept = item["fact"]["concept"]
            relations = related_concepts(conn, accession, concept)
            print(f"\nTaxonomy relations of {concept}:" + ("" if relations else " none loaded (run download_xbrl.py)"))
            for kind, items in relations.items():
                for direction, arcrole, other, weight in items[:15]:
                    print(f"  {kind:<12} {direction:<6} {arcrole:<22} {other}" + (f" weight {weight}" if weight else ""))

    if hits:
        print("\n=== Sources ===")
        for i, hit in enumerate(hits, start=1):
            m = hit["metadata"]
            print(f"[{i}] ({hit.get('source', '')}) {m['ticker']} {m['form']} FY{m['fiscal_year']} {m['fiscal_period']} "
                  f"(period ending {m['report_date']}) {m['source_url']}")


if __name__ == "__main__":
    main()
