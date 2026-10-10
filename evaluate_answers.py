"""Step 4b - Evaluate end-to-end answers on the benchmark questions.

For every question we run the pipeline (edgar_rag/pipeline.py) and score the answer:
  numeric_correct   - a number on the "Final answer:" line is within 1% of the gold value
                      (unit words like million/billion are understood)
  judge_correct     - (only with --judge) an LLM judge says the answer matches the gold answer
  evidence_in_context - the gold number appears in at least one retrieved chunk; this tells
                      apart retrieval failures (evidence missing) from generation failures.
                      Not computed for calculation questions (their gold value is derived).
  fact_correct      - (hybrid / facts) the structured value matches the gold within 0.1%
  answer_source     - template (validated fact / calculation) or llm (chunks)
  unsupported_numbers - numbers in the LLM explanation that no evidence value supports

LLM calls per question: vector 1; hybrid 1 (0 with --no-llm when the fact resolves); facts 0.
--judge adds 1, --llm-planner may add 1 when a fact is ambiguous, --llm-sql always adds 1-3 (~3-4K tokens
each) to every fact / calculation question, --llm-sql fallback only to those the rules leave unresolved.
The Groq free tier allows 200K
tokens/day per model, so use --limit or --ids. If the LLM keeps failing (e.g. the daily limit is used
up), the run stops and saves partial results.

Usage:
    python evaluate_answers.py --limit 10               # quick test on 10 questions (hybrid mode)
    python evaluate_answers.py                          # all questions, hybrid, filter by ticker
    python evaluate_answers.py --mode facts             # deterministic only: no chunks, no LLM
    python evaluate_answers.py --mode vector            # v1: vector search + LLM
    python evaluate_answers.py --no-llm                 # hybrid without the LLM explanation
    python evaluate_answers.py --llm-planner            # let the LLM choose among ambiguous facts
    python evaluate_answers.py --mode facts --llm-sql always     # facts found by LLM-written SQL only
    python evaluate_answers.py --llm-sql fallback       # rules first, LLM-written SQL when they fail
    python evaluate_answers.py --judge                  # also grade with the LLM judge
    python evaluate_answers.py --filter ticker_year     # filter by ticker + form + fiscal year
    python evaluate_answers.py --filter auto            # vector: form/year detected from the question
    python evaluate_answers.py --filter detect          # company too detected from the question (rules)
    python evaluate_answers.py --top-k 5                # chunks sent to the LLM (default from config)
    python evaluate_answers.py --ids ANS_001 ANS_091    # only these question ids
    python evaluate_answers.py --dataset path/to/file.json

In hybrid / facts mode, 'ticker' and 'auto' both pass only the ticker and let the pipeline read the
form, year or date from the question. 'detect' passes the company found by question_filters.detect_ticker
(rules only, no LLM call) and reports company_detected. Results are saved to results/answers_<timestamp>.json.
"""

import argparse
from collections import defaultdict

from tqdm import tqdm

from edgar_rag import config, fact_store
from edgar_rag.generation import judge_answer
from edgar_rag.metrics import (FILTER_MODES, answer_is_numerically_correct, chunk_contains_value, fact_matches_gold,
                               final_answer_line, load_benchmark, save_results, search_filters)
from edgar_rag.pipeline import LLM_SQL_MODES, MODES, answer


def rate(rows, key):
    values = [r[key] for r in rows if r.get(key) is not None]
    return round(sum(values) / len(values), 3) if values else None


def main():
    parser = argparse.ArgumentParser(description="Evaluate RAG answers on the benchmark questions.")
    parser.add_argument("--dataset", default=str(config.ANSWER_EVAL_PATH), help="benchmark JSON file")
    parser.add_argument("--mode", choices=MODES, default="hybrid", help="pipeline mode (default hybrid)")
    parser.add_argument("--filter", choices=FILTER_MODES, default="ticker", help="metadata filter (default: ticker)")
    parser.add_argument("--top-k", type=int, default=config.TOP_K, help=f"chunks sent to the LLM (default {config.TOP_K})")
    parser.add_argument("--no-llm", action="store_true", help="hybrid: no LLM explanation when the fact resolves")
    parser.add_argument("--llm-planner", action="store_true", help="let the LLM choose among ambiguous facts")
    parser.add_argument("--llm-sql", choices=LLM_SQL_MODES,
                        help="find facts with LLM-written SQL: always, or as a fallback when the rules fail")
    parser.add_argument("--judge", action="store_true", help="also grade answers with the LLM judge")
    parser.add_argument("--limit", type=int, help="only evaluate the first N questions")
    parser.add_argument("--ids", nargs="+", help="only evaluate these question ids")
    args = parser.parse_args()
    if args.mode != "vector" and args.filter == "none":
        parser.error("--filter none only works with --mode vector (the fact lookup needs a company)")
    if args.mode == "vector" and (args.llm_sql or args.llm_planner):
        parser.error("--llm-sql / --llm-planner need --mode hybrid or facts")

    records = load_benchmark(args.dataset)
    if args.ids:
        records = [r for r in records if r["id"] in args.ids]
    records = records[: args.limit]
    conn = fact_store.connect() if args.mode != "vector" or args.filter == "detect" else None
    companies = fact_store.companies(conn) if args.filter == "detect" else None
    collection = None
    if args.mode != "facts":
        from edgar_rag.vector_store import get_collection
        collection = get_collection()

    def available(record):
        if args.mode == "facts":
            return fact_store.filing_row(conn, record["accession_number"]) is not None
        from edgar_rag.vector_store import is_filing_indexed
        return is_filing_indexed(collection, record["accession_number"])

    rows, skipped = [], []
    for record in tqdm(records, desc="Evaluating answers"):
        if not available(record):
            skipped.append(record["id"])
            continue
        filters = search_filters(record, args.filter, companies)
        if args.mode != "vector" and args.filter in ("auto", "detect"):
            filters = {"ticker": filters["ticker"]}
        try:
            result = answer(record["question"], filters.get("ticker"), filters.get("form"), filters.get("fiscal_year"),
                            args.top_k, args.mode, use_llm=not args.no_llm, llm_planner=args.llm_planner,
                            llm_sql=args.llm_sql, conn=conn, collection=collection)
        except Exception as error:
            print(f"\nStopping: pipeline failed on {record['id']}: {error}")
            break
        hits, evidence = result["hits"], result["evidence"]
        row = {
            "id": record["id"],
            "question_type": record["question_type"],
            "question": record["question"],
            "gold_answer": record["gold_answer"],
            # Calculated golds (e.g. a growth %) never appear in the filing, so skip this check for them.
            "evidence_in_context": (None if record["question_type"] == "calculation" or not hits
                                    else any(chunk_contains_value(h["text"], record) for h in hits)),
            "retrieved_ids": [h["id"] for h in hits],
            "answer": result["answer"],
            "final_answer": final_answer_line(result["answer"]),
            "numeric_correct": answer_is_numerically_correct(result["answer"], record),
            "answer_source": result["answer_source"],
            "unsupported_numbers": result["unsupported_numbers"],
        }
        if args.filter == "detect":
            row.update(detected_ticker=filters.get("ticker"), ticker_correct=filters.get("ticker") == record["ticker"])
        if evidence is not None:
            value = evidence["final_value"][0] if evidence["final_value"] else None
            row.update(fact_status=evidence["status"],
                       fact_correct=fact_matches_gold(value, record) if value is not None else False,
                       fact_issues=evidence["issues"], fact_concepts=[f["fact"]["concept"] for f in evidence["facts"]],
                       sql=evidence["sql"])
        if args.judge:
            try:
                row["judge_correct"], row["judge_reply"] = judge_answer(record["question"], record["gold_answer"],
                                                                        result["answer"])
            except Exception as error:
                print(f"\nStopping: judge call failed on {record['id']}: {error}")
                break
        rows.append(row)

    groups = defaultdict(list)
    for row in rows:
        groups["all"].append(row)
        groups[f"type={row['question_type']}"].append(row)
    summary = {
        name: {"n": len(group),
               "numeric_accuracy": rate(group, "numeric_correct"),
               "judge_accuracy": rate(group, "judge_correct"),
               "evidence_in_context": rate(group, "evidence_in_context"),
               "fact_accuracy": rate(group, "fact_correct"),
               "company_detected": rate(group, "ticker_correct"),
               "template_answers": round(sum(str(r["answer_source"]).startswith("template") for r in group)
                                         / len(group), 3),
               "sql_calls": sum(len({e["attempt"] for e in r.get("sql", [])}) for r in group),
               "with_unsupported_numbers": sum(bool(r["unsupported_numbers"]) for r in group)}
        for name, group in groups.items()
    }

    print()
    for name, values in summary.items():
        print(f"{name:<22} " + "  ".join(f"{k}={v}" for k, v in values.items()))
    if skipped:
        print(f"\nSkipped {len(skipped)} questions whose gold filing is not available: {', '.join(skipped)}")

    settings = {"dataset": args.dataset, "mode": args.mode, "filter": args.filter, "top_k": args.top_k,
                "no_llm": args.no_llm, "llm_planner": args.llm_planner, "llm_sql": args.llm_sql, "judge": args.judge,
                "sql_max_attempts": config.SQL_MAX_ATTEMPTS, "sql_hints_per_role": config.SQL_HINTS_PER_ROLE,
                "answer_model": config.ANSWER_MODEL, "reasoning_effort": config.REASONING_EFFORT,
                "judge_model": config.JUDGE_MODEL, "embedding_model": config.EMBEDDING_MODEL,
                "chunk_size": config.CHUNK_SIZE, "chunk_overlap": config.CHUNK_OVERLAP,
                "fact_min_score": config.FACT_MIN_SCORE, "max_fact_chunks": config.MAX_FACT_CHUNKS,
                "skipped": skipped}
    print(f"Saved to {save_results('answers', settings, summary, rows)}")


if __name__ == "__main__":
    main()
