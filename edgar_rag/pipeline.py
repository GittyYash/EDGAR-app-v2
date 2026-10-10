"""Hybrid question answering: plan -> deterministic XBRL retrieval -> validation -> chunks -> synthesis.

Modes
  vector   the v1 path: vector search + LLM answer (kept for comparison)
  facts    deterministic only: numbers come from validated XBRL facts and are rendered by a template;
           no vector search, no LLM (unless llm_planner or llm_sql is on)
  hybrid   facts first; the chunks that show the fact (fact <-> chunk links) come first in the context,
           then vector hits. A resolved fact or calculation gives the final answer line by template;
           the LLM (if used) only writes the explanation, and every number it writes is checked
           against the evidence; an explanation with unsupported numbers is withheld. Narrative questions (and unresolved ones) use chunks and the LLM, and
           narrative questions whose topic matches a note's text block are searched inside that note first.

How facts are found (hybrid and facts modes)
  rules       fact_retrieval.resolve_fact: word matching over row labels, concept names and synonyms (default)
  llm_sql     sql_retrieval.find_facts: the LLM writes a SELECT over the fact store, guided by the schema,
              the XBRL rules, the period the rules resolved and word-matched hints; 'always' uses it for
              every fact, 'fallback' only for the facts the rules leave unresolved. Either way the values
              come from the database and pass the same validation.
"""

from decimal import Decimal

from edgar_rag import fact_store
from edgar_rag.calculations import CalculationError, compute
from edgar_rag.config import MAX_FACT_CHUNKS, TOP_K
from edgar_rag.fact_retrieval import best_text_block, choose_filing, resolve_fact, resolve_period
from edgar_rag.planner import llm_choose, plan_question
from edgar_rag.question_filters import filters_from_question
from edgar_rag.sql_retrieval import find_facts
from edgar_rag.validation import check_answer_numbers, validate_fact

MODES = ["hybrid", "facts", "vector"]
LLM_SQL_MODES = ["always", "fallback"]

EVIDENCE_PROMPT = """You are a financial analyst answering a question about an SEC filing.
The STRUCTURED EVIDENCE below comes from the filing's XBRL data and has already been validated:
values are exact and already scaled (they are in plain units, e.g. dollars, not millions).
The DOCUMENT EVIDENCE is text from the filing.

Rules:
- Use only the evidence. Do not change any value, unit, period or dimension.
- Explain the answer in 2-4 sentences, citing document blocks like [1].
- If the evidence shows a conflict or a warning, say so.
- Do not write a "Final answer" line; it is added automatically.

STRUCTURED EVIDENCE
{structured}

DOCUMENT EVIDENCE
{documents}

Question: {question}
"""


# ---------------------------------------------------------------- formatting
def format_number(value, places):
    return f"{value:,.{places}f}"


def display_places(decimals, scale_digits):
    """Decimal places to show after dividing by 10^scale_digits, from the fact's decimals attribute."""
    if decimals in (None, "", "INF"):
        return 3
    return max(0, min(3, scale_digits + int(decimals)))    # decimals -6 in millions -> 0 places, -3 -> 3


def format_value(value, unit, decimals=None):
    """Render a validated value deterministically, e.g. 391035000000 USD -> '$391,035 million ($391.035 billion)'."""
    value = Decimal(value)
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    if unit == "percent":
        return f"{value:.2f}%"
    if unit == "iso4217:USD":
        if magnitude >= Decimal(10) ** 6:
            millions = magnitude / Decimal(10) ** 6
            places = display_places(decimals, 6)
            return (f"{sign}${format_number(millions, places)} million "
                    f"({sign}${format_number(magnitude / Decimal(10) ** 9, 3)} billion)")
        return f"{sign}${format_number(magnitude, 2)}"
    if unit == "xbrli:shares":
        if magnitude >= Decimal(10) ** 6:
            return f"{sign}{format_number(magnitude / Decimal(10) ** 6, 3)} million shares"
        return f"{sign}{format_number(magnitude, 0)} shares"
    if unit == "iso4217:USD/xbrli:shares":
        return f"{sign}${format_number(magnitude, 2)} per share"
    if unit == "xbrli:pure":
        return f"{value * 100:.2f}%"
    return f"{value} {unit}"


def describe_fact(candidate, validation):
    fact, context = candidate["fact"], candidate["context"]
    period = (f"{context['start_date']} to {context['end_date']}" if context["period_type"] == "duration"
              else f"at {context['end_date']}")
    dims = "; ".join(f"{d['axis']} = {d['member'] or d['typed_value']}" for d in candidate["dimensions"]) or "none (total)"
    rows = sorted({f"{o['row_group'] + ' / ' if o['row_group'] else ''}{o['row_label']}"
                   for o in candidate["occurrences"] if o["row_label"]})[:3]
    return {
        "concept": fact["concept"], "value": fact["value"], "unit": candidate["unit"], "period": period,
        "context_id": fact["context_id"], "entity": context["entity_id"], "dimensions": dims,
        "displayed": fact["display_text"], "scale": fact["scale"], "decimals": fact["decimals"], "sign": fact["sign"],
        "shown_as": rows, "section": fact["section"], "occurrences": len(candidate["occurrences"]),
        "element_id": fact["element_id"], "dom_path": fact["dom_path"], "duplicate_status": fact["duplicate_status"],
        "match": {"score": candidate["score"], "by": candidate["matched_by"], "words": candidate["matched_words"]},
        "validation": validation,
    }


def structured_text(evidence):
    lines = []
    for item in evidence["facts"]:
        f = item["fact"]
        lines.append(f"- {item['role']}: concept {f['concept']} = {f['value']} {f['unit']} | period {f['period']} | "
                     f"dimensions {f['dimensions']} | context {f['context_id']} | shown as {'; '.join(f['shown_as']) or '-'} "
                     f"| section {f['section'] or '-'} | element {f['element_id']}")
        for warning in f["validation"]["warnings"]:
            lines.append(f"  warning: {warning}")
    if evidence["derivation"]:
        d = evidence["derivation"]
        lines.append(f"- derived: {d['formula']} = {d['expression']} with {d['inputs']} -> {d['value']:.4f} {d['unit']}")
    for issue in evidence["issues"]:
        lines.append(f"- note: {issue}")
    return "\n".join(lines) or "(none)"


# ---------------------------------------------------------------- structured retrieval
def operand_period(conn, filing, operand, plan):
    """The period one fact refers to (operand None = the whole fact question)."""
    period_plan = plan["period"]
    year = operand.get("fiscal_year") if operand else period_plan["fiscal_year"]
    return resolve_period(conn, filing, year, [] if operand else period_plan["dates"], period_plan["quarter_kind"])


def resolve_operand(conn, filing, question, operand, period, llm_generate=None):
    """Resolve one fact with the rules (a whole fact question, or one calculation operand) and validate it."""
    metric = operand["metric"] if operand else None
    stated = operand.get("stated") if operand else None
    result = resolve_fact(conn, filing, question, period, metric_text=metric, stated_value=stated)

    if llm_generate and result["status"] in ("ambiguous", "not_found"):
        options = [c for c in [result.get("best") or result.get("best_guess"), *result["alternatives"]] if c]
        chosen = llm_choose(metric or question, options, llm_generate) if options else None
        if chosen:
            result.update(status="resolved", best=chosen, reason="chosen by the LLM planner from the candidates")
    if result["status"] in ("resolved", "ambiguous"):
        result["validation"] = validate_fact(conn, filing, result["best"], period)
        if not result["validation"]["valid"]:
            result["status"] = "invalid"
    return result


def resolve_operands(conn, filing, question, plan, generate=None, llm_planner=False, llm_sql=None):
    """One validated result per fact the plan needs, and the SQL log.
    llm_sql None: the rules only; 'always': LLM-written SQL only; 'fallback': the rules, then SQL for the
    facts they leave unresolved (ambiguous, not found, invalid); a failed SQL search keeps the rules' result."""
    operands = plan["calculation"]["operands"] if plan["kind"] == "calculation" else [None]
    periods = [operand_period(conn, filing, operand, plan) for operand in operands]
    results = [None] * len(operands)
    if llm_sql != "always":
        results = [resolve_operand(conn, filing, question, operand, period, generate if llm_planner else None)
                   for operand, period in zip(operands, periods)]
    todo = [i for i, r in enumerate(results) if r is None or r["status"] != "resolved"] if llm_sql else []
    if not todo:
        return results, []
    roles = [{"role": operands[i]["role"] if operands[i] else "answer",
              "metric": operands[i]["metric"] if operands[i] else question,
              "period": periods[i], "stated": operands[i].get("stated") if operands[i] else None} for i in todo]
    found, log = find_facts(conn, filing, question, roles, generate)
    for i, role in zip(todo, roles):
        if results[i] is None or found[role["role"]]["status"] == "resolved":
            results[i] = found[role["role"]]
    return results, log


def structured_evidence(conn, question, plan, ticker, form, fiscal_year, generate=None, llm_planner=False,
                        llm_sql=None):
    """Run the structured side of the plan. Returns an evidence dict (facts, derivation, issues)."""
    evidence = {"filing": None, "facts": [], "derivation": None, "final_value": None, "issues": [],
                "status": "unresolved", "fact_numbers": [], "sql": []}
    if not ticker:   # no company given or detected (question_filters.detect_ticker): no filing to look in
        evidence["issues"].append("no company: pass a ticker")
        return evidence
    dates = plan["period"]["dates"]
    filing, note = choose_filing(conn, ticker, form, fiscal_year, on_date=dates[0] if dates else None,
                                 fiscal_quarter=plan["period"]["fiscal_quarter"])
    if filing is None:
        evidence["issues"].append(note)
        return evidence
    evidence["filing"] = dict(filing)
    if note:
        evidence["issues"].append(note)
    if plan["kind"] == "narrative":
        evidence["status"] = "narrative"
        return evidence

    results, evidence["sql"] = resolve_operands(conn, filing, question, plan, generate, llm_planner, llm_sql)
    if plan["kind"] == "fact":
        result = results[0]
        evidence["resolution"] = summarize(result)
        if result["status"] in ("resolved", "ambiguous"):
            best = result["best"]
            evidence["facts"].append({"role": "answer", "fact": describe_fact(best, result["validation"])})
            evidence["fact_numbers"] = [o["n"] for o in best["occurrences"]]
            evidence["final_value"] = (best["fact"]["value"], best["unit"], best["fact"]["decimals"])
            evidence["status"] = result["status"]
            if result["status"] == "ambiguous":
                evidence["issues"].append("ambiguous: " + "; ".join(
                    f"{c['fact']['concept']} ({c['matched_by']}) = {c['fact']['value']}" for c in result["alternatives"]))
        else:
            evidence["issues"].append(f"structured lookup {result['status']}: {result['reason']}")
        return evidence

    # Calculation: resolve each operand, then compute in code.
    calculation = plan["calculation"]
    operands, statuses = {}, []
    for operand, result in zip(calculation["operands"], results):
        statuses.append(result["status"])
        stated = operand.get("stated")
        if result["status"] in ("resolved", "ambiguous"):
            best = result["best"]
            evidence["facts"].append({"role": operand["role"], "fact": describe_fact(best, result["validation"])})
            evidence["fact_numbers"] += [o["n"] for o in best["occurrences"]]
            operands[operand["role"]] = {"value": best["fact"]["value"], "unit": best["unit"]}
            if stated is not None and not (result["reason"] or "").startswith("matches the figure"):
                evidence["issues"].append(f"{operand['role']}: the question states {stated}, the filing's fact is "
                                          f"{best['fact']['value']} ({best['fact']['concept']})")
        elif stated is not None:
            operands[operand["role"]] = {"value": stated, "unit": "iso4217:USD"}
            evidence["issues"].append(f"{operand['role']}: no validated fact ({result['reason']}); "
                                      f"using the figure stated in the question ({stated})")
        else:
            evidence["issues"].append(f"{operand['role']}: {result['status']} ({result['reason']})")
    try:
        evidence["derivation"] = compute(calculation["formula"], operands)
        derivation = evidence["derivation"]
        evidence["final_value"] = (derivation["value"], derivation["unit"], None)
        evidence["status"] = "resolved" if all(s == "resolved" for s in statuses) else "partial"
    except CalculationError as error:
        evidence["issues"].append(f"calculation not possible: {error}")
    return evidence


def summarize(result):
    """A JSON-friendly summary of a resolve_fact result (for logs and evaluation output)."""
    def brief(c):
        return {"concept": c["fact"]["concept"], "value": c["fact"]["value"], "score": c["score"],
                "by": c["matched_by"], "context": c["fact"]["context_id"]}
    best = result.get("best") or result.get("best_guess")
    return {"status": result["status"], "reason": result["reason"], "period": result["period"],
            "question_tokens": result["question_tokens"], "best": brief(best) if best else None,
            "alternatives": [brief(c) for c in result["alternatives"]]}


# ---------------------------------------------------------------- chunks
def fact_chunks(conn, collection, accession, numbers, limit=MAX_FACT_CHUNKS):
    """Chunks that show the retrieved facts, in document order (deterministic lookup, no ranking)."""
    links = fact_store.chunks_for_facts(conn, accession, numbers)
    chunk_ids = []
    for n in numbers:
        for chunk_id in links.get(n, []):
            if chunk_id not in chunk_ids:
                chunk_ids.append(chunk_id)
    chunk_ids = sorted(chunk_ids)[:limit]
    return get_chunks(collection, chunk_ids, source="fact link")


def get_chunks(collection, chunk_ids, source):
    if not chunk_ids:
        return []
    found = collection.get(ids=chunk_ids, include=["documents", "metadatas"])
    by_id = {i: (d, m) for i, d, m in zip(found["ids"], found["documents"], found["metadatas"])}
    return [{"id": i, "text": by_id[i][0], "metadata": by_id[i][1], "score": None, "source": source}
            for i in chunk_ids if i in by_id]


def text_block_chunks(conn, collection, filing, question, k):
    """For narrative questions: rank the chunks of the best-matching note (text block) by similarity."""
    from edgar_rag.embeddings import embed_query   # loads the model only when needed

    block = best_text_block(conn, filing, question)
    if block is None:
        return [], None
    rows = conn.execute("SELECT chunk_id, link FROM chunk_facts WHERE accession = ? AND n = ? AND link LIKE 'text_%' "
                        "ORDER BY chunk_id", (filing["accession"], block["n"])).fetchall()
    starts = [r["chunk_id"] for r in rows if r["link"] == "text_start"]
    ends = [r["chunk_id"] for r in rows if r["link"] == "text_end"]
    chunk_ids = []
    for start, end in zip(starts, ends):
        first, last = int(start.rsplit("-", 1)[1]), int(end.rsplit("-", 1)[1])
        chunk_ids += [f"{filing['accession']}-{i:04d}" for i in range(first, last + 1)]
    if not chunk_ids:
        return [], block
    found = collection.get(ids=chunk_ids, include=["documents", "metadatas", "embeddings"])
    query = embed_query(question)
    scored = sorted(((sum(a * b for a, b in zip(query, vector)), i, d, m) for i, d, m, vector in
                     zip(found["ids"], found["documents"], found["metadatas"], found["embeddings"])), reverse=True)
    return [{"id": i, "text": d, "metadata": m, "score": s, "source": f"note {block['concept']}"}
            for s, i, d, m in scored[:k]], block


def merge_hits(first, second, k):
    merged, seen = [], set()
    for hit in first + second:
        if hit["id"] not in seen:
            seen.add(hit["id"])
            merged.append(hit)
    return merged[:k]


# ---------------------------------------------------------------- main entry
def retrieve(question, ticker, form=None, fiscal_year=None, k=TOP_K, mode="hybrid", conn=None,
             collection=None, generate=None, llm_planner=False, llm_sql=None):
    """Plan and retrieve. Returns {'plan', 'evidence', 'hits'}; no answer generation.
    generate (the LLM call) is needed only for llm_planner / llm_sql ('always' or 'fallback')."""
    from edgar_rag.retrieval import search
    from edgar_rag.vector_store import get_collection

    if mode != "facts":
        collection = collection or get_collection()
    if mode == "vector":
        hits = search(question, k, ticker=ticker, form=form, fiscal_year=fiscal_year, collection=collection)
        return {"plan": None, "evidence": None, "hits": [dict(h, source="vector") for h in hits]}

    conn = conn or fact_store.connect()
    plan = plan_question(question)
    # Filing filters the caller didn't give are taken from the question (same rules as query.py);
    # a question with an explicit date picks its filing by that date instead of a guessed year.
    detected = filters_from_question(question)
    if not fiscal_year and not plan["period"]["dates"]:
        fiscal_year = detected.get("fiscal_year")
    evidence = structured_evidence(conn, question, plan, ticker, form or detected.get("form"), fiscal_year,
                                   generate, llm_planner, llm_sql)
    if mode == "facts":
        return {"plan": plan, "evidence": evidence, "hits": []}

    hits = []
    filing = evidence["filing"]
    if filing and evidence["fact_numbers"]:
        hits = fact_chunks(conn, collection, filing["accession"], evidence["fact_numbers"])
    elif filing and plan["kind"] in ("fact", "narrative"):
        block_hits, block = text_block_chunks(conn, collection, filing, question, k)
        if block:
            evidence["text_block"] = block
            plan["kind"] = "narrative"
        hits = block_hits
    vector_filters = {"ticker": ticker, "form": form, "fiscal_year": fiscal_year}
    if filing:   # search the same filing the facts came from
        vector_filters = {"ticker": ticker, "form": filing["form"], "fiscal_year": filing["fiscal_year_focus"]}
    vector_hits = [dict(h, source="vector") for h in search(question, k, collection=collection, **vector_filters)]
    return {"plan": plan, "evidence": evidence, "hits": merge_hits(hits, vector_hits, k)}


def answer(question, ticker, form=None, fiscal_year=None, k=TOP_K, mode="hybrid", use_llm=True,
           llm_planner=False, llm_sql=None, conn=None, collection=None):
    """Retrieve and answer. Returns the retrieval dict plus 'answer', 'final_answer', 'answer_source',
    'unsupported_numbers'."""
    generate = None
    if mode != "facts" or llm_planner or llm_sql:   # facts mode runs without the groq package or an API key
        from edgar_rag.generation import generate

    retrieval = retrieve(question, ticker, form, fiscal_year, k, mode, conn, collection, generate, llm_planner,
                         llm_sql)
    return compose_answer(question, retrieval, mode, use_llm)


def compose_answer(question, retrieval, mode="hybrid", use_llm=True, generate=None):
    """The answer step of answer(), split out for callers that show the retrieval first (the web app).
    generate: the LLM call to use (the web app passes one bound to the user's key); None = the default."""
    if mode != "facts":   # facts mode runs without the groq package or an API key
        from edgar_rag import generation
        generate = generate or generation.generate

    evidence, hits = retrieval["evidence"], retrieval["hits"]
    result = dict(retrieval, answer="", final_answer=None, answer_source=None, unsupported_numbers=[])

    if mode == "vector":
        result["answer"] = generation.answer_question(question, hits, generate)
        result["answer_source"] = "llm (vector context)"
        return result

    if evidence["final_value"] is not None:
        value, unit, decimals = evidence["final_value"]
        final = format_value(value, unit, decimals)
        result["final_answer"] = final
        result["answer_source"] = f"template ({evidence['status']} {'calculation' if evidence['derivation'] else 'fact'})"
        explanation = ""
        if use_llm and mode == "hybrid":
            documents = "\n\n".join(f"[{i}] {h['text']}" for i, h in enumerate(hits, start=1))
            explanation = generate(EVIDENCE_PROMPT.format(structured=structured_text(evidence), documents=documents,
                                                          question=question)).strip()
            supported = [f["fact"]["value"] for f in evidence["facts"]] + [value]
            if evidence["derivation"]:
                supported += list(evidence["derivation"]["inputs"].values())
            result["unsupported_numbers"] = check_answer_numbers(explanation, supported, question)
            if result["unsupported_numbers"]:
                # The explanation contradicts or goes beyond the validated evidence: don't show it next to
                # the template answer (e.g. it quoted a neighbouring line's value).
                # The numbers themselves stay in result["unsupported_numbers"].
                explanation = "(LLM explanation withheld: it mentioned numbers the validated evidence doesn't support.)"
        notes = "".join(f"\nNote: {issue}" for issue in evidence["issues"])
        result["answer"] = f"{explanation}{notes}\nFinal answer: {final}".strip()
        return result

    if mode == "facts":
        result["answer"] = "Not resolved from XBRL facts: " + "; ".join(evidence["issues"])
        result["answer_source"] = "none"
        return result

    # Narrative or unresolved: the LLM answers from chunks (v1 prompt). use_llm=False only skips the
    # explanation of resolved facts; without a validated fact the chunks are all there is.
    result["answer"] = generation.answer_question(question, hits, generate)
    result["answer_source"] = "llm (chunks)"
    return result
