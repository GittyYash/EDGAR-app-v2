"""Step 4a - Evaluate retrieval quality on the benchmark questions (no LLM calls, no API key).

For every question we retrieve the top-k chunks and record:
  filing rank   - rank of the first chunk from the gold filing (right company + right 10-K)
  evidence rank - rank of the first chunk from the gold filing that contains the gold number
In hybrid mode we also record the structured (XBRL) result:
  fact status   - resolved / ambiguous / invalid / not_found / unresolved
  fact correct  - the resolved fact's value (or the computed value, for calculations) matches the gold
Reported metrics: Hit@1/3/5/10 and MRR for filing and evidence, fact resolution and accuracy,
overall and per question type.

Questions whose gold filing is not in the index are skipped and counted.

Usage:
    python evaluate_retrieval.py                          # default: hybrid mode, filter by ticker, k=10
    python evaluate_retrieval.py --mode vector            # v1: vector search only
    python evaluate_retrieval.py --filter none            # search the whole index (vector mode)
    python evaluate_retrieval.py --filter ticker_year     # filter by ticker + form + fiscal year
    python evaluate_retrieval.py --filter auto            # ticker + form/year detected from the question
    python evaluate_retrieval.py --filter detect          # company too detected from the question (rules)
    python evaluate_retrieval.py --k 20                   # retrieve more chunks per question
    python evaluate_retrieval.py --limit 10               # first 10 questions only (quick test)
    python evaluate_retrieval.py --dataset path/to/file.json

In hybrid mode, 'ticker' and 'auto' both pass only the ticker and let the pipeline read the form, year
or date from the question; 'none' is not available (the fact lookup needs a company).
'detect' passes the company found by question_filters.detect_ticker (rules only, no LLM) and reports
how often it is the gold company ("company detected").
Results are saved to results/retrieval_<timestamp>.json.
"""

import argparse
from collections import defaultdict

from tqdm import tqdm

from edgar_rag import config, fact_store
from edgar_rag.metrics import (FILTER_MODES, chunk_contains_value, fact_matches_gold, first_rank, load_benchmark,
                               save_results, search_filters, summarize_ranks)
from edgar_rag.pipeline import retrieve
from edgar_rag.vector_store import get_collection, is_filing_indexed


def print_summary(summary):
    for group, metrics in summary.items():
        print(f"\n{group}")
        for name, values in metrics.items():
            print(f"  {name:<9} " + "  ".join(f"{k}={v}" for k, v in values.items()))


def rate(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 3) if values else None


def main():
    parser = argparse.ArgumentParser(description="Evaluate retrieval on the benchmark questions.")
    parser.add_argument("--dataset", default=str(config.RETRIEVAL_EVAL_PATH), help="benchmark JSON file")
    parser.add_argument("--mode", choices=["hybrid", "vector"], default="hybrid", help="retrieval mode (default hybrid)")
    parser.add_argument("--filter", choices=FILTER_MODES, default="ticker", help="metadata filter (default: ticker)")
    parser.add_argument("--k", type=int, default=10, help="chunks retrieved per question (default 10)")
    parser.add_argument("--limit", type=int, help="only evaluate the first N questions")
    args = parser.parse_args()
    if args.mode == "hybrid" and args.filter == "none":
        parser.error("--filter none only works with --mode vector (the fact lookup needs a company)")

    records = load_benchmark(args.dataset)[: args.limit]
    collection = get_collection()
    conn = fact_store.connect() if args.mode == "hybrid" or args.filter == "detect" else None
    companies = fact_store.companies(conn) if args.filter == "detect" else None
    ks = [k for k in (1, 3, 5, 10) if k <= args.k]

    rows, skipped = [], []
    for record in tqdm(records, desc="Evaluating retrieval"):
        if not is_filing_indexed(collection, record["accession_number"]):
            skipped.append(record["id"])
            continue
        filters = search_filters(record, args.filter, companies)
        if args.mode == "hybrid" and args.filter in ("auto", "detect"):
            filters = {"ticker": filters["ticker"]}     # the pipeline detects form / year / date itself
        result = retrieve(record["question"], filters.get("ticker"), filters.get("form"), filters.get("fiscal_year"),
                          args.k, args.mode, conn=conn, collection=collection)
        hits = result["hits"]
        in_gold_filing = lambda hit: hit["metadata"]["accession"] == record["accession_number"]
        row = {
            "id": record["id"],
            "question_type": record["question_type"],
            "question": record["question"],
            "gold_answer": record["gold_answer"],
            "filing_rank": first_rank(hits, in_gold_filing),
            "evidence_rank": first_rank(hits, lambda h: in_gold_filing(h) and chunk_contains_value(h["text"], record)),
            "retrieved_ids": [h["id"] for h in hits],
            "retrieved_sources": [h.get("source") for h in hits],
        }
        if args.filter == "detect":
            row.update(detected_ticker=filters.get("ticker"), ticker_correct=filters.get("ticker") == record["ticker"])
        evidence = result["evidence"]
        if evidence is not None:
            value = evidence["final_value"][0] if evidence["final_value"] else None
            row.update(fact_status=evidence["status"], fact_value=str(value) if value is not None else None,
                       fact_correct=fact_matches_gold(value, record) if value is not None else False,
                       fact_gold_filing=(evidence["filing"] or {}).get("accession") == record["accession_number"],
                       fact_resolution=evidence.get("resolution"), fact_issues=evidence["issues"])
        rows.append(row)

    # Group results overall and by question type.
    groups = defaultdict(list)
    for row in rows:
        groups["all"].append(row)
        groups[f"type={row['question_type']}"].append(row)
    summary = {}
    for name, group in groups.items():
        summary[name] = {
            "n": {"questions": len(group)},
            "filing": summarize_ranks([r["filing_rank"] for r in group], ks),
            "evidence": summarize_ranks([r["evidence_rank"] for r in group], ks),
        }
        if args.mode == "hybrid":
            summary[name]["facts"] = {
                "resolved": rate([r["fact_status"] in ("resolved", "ambiguous", "partial") for r in group]),
                "correct": rate([r["fact_correct"] for r in group]),
                "gold_filing": rate([r["fact_gold_filing"] for r in group]),
            }
        if args.filter == "detect":
            summary[name]["company"] = {"detected": rate([r["ticker_correct"] for r in group])}

    print_summary(summary)
    if skipped:
        print(f"\nSkipped {len(skipped)} questions whose gold filing is not indexed: {', '.join(skipped)}")

    settings = {"dataset": args.dataset, "mode": args.mode, "filter": args.filter, "k": args.k,
                "embedding_model": config.EMBEDDING_MODEL, "chunk_size": config.CHUNK_SIZE,
                "chunk_overlap": config.CHUNK_OVERLAP, "fact_min_score": config.FACT_MIN_SCORE,
                "max_fact_chunks": config.MAX_FACT_CHUNKS, "skipped": skipped}
    print(f"Saved to {save_results('retrieval', settings, summary, rows)}")


if __name__ == "__main__":
    main()
