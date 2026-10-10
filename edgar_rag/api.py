"""HTTP API for the web app (serve.py). The React frontend in frontend/ is served from frontend/dist.

Routes
  GET    /api/health                        what is available (Groq key, fact store, index, built frontend)
  GET    /api/companies                     companies in the fact store, with filing counts
  GET    /api/companies/{ticker}/filings    a company's 10-K / 10-Q filings
  GET    /api/filings/{accession}/document  the filing's HTML, with a script that highlights a fact by element id
  GET    /api/trend                         one concept across a company's filings (annual or quarterly)
  GET    /api/sessions                      chat sessions, newest first
  POST   /api/sessions                      new session
  GET    /api/sessions/{id}                 a session with its turns and context usage
  DELETE /api/sessions/{id}
  POST   /api/sessions/{id}/ask             ask a question; the answer streams as Server-Sent Events:
         status   progress messages
         query    the question as understood: rewritten follow-up, company and how it was found
         need_company  no single company found: candidates to pick from (the turn stops here)
         evidence the filing, validated facts, calculation, LLM SQL and passages, plus the template answer
         answer   the final answer text (explanation + "Final answer:" line)
         done     the stored turn number and the session's context usage
         error    a message; the turn is not stored

The answer itself comes from pipeline.retrieve + pipeline.compose_answer, exactly as in query.py; follow-up
questions are made self-contained first (chat.rewrite_question).

Groq API key: the browser sends the user's key with each question in the X-Groq-Api-Key header (the
frontend keeps it in sessionStorage, i.e. only in that browser tab). The server uses it for that request
and never stores or logs it; the .env key of the command-line scripts is not used here. Facts mode
needs no key.
"""

import json
from functools import lru_cache, partial
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from edgar_rag import chat, fact_store
from edgar_rag.config import FACTS_DB_PATH, FRONTEND_DIST_DIR, INDEX_DIR, RAW_DIR, TOP_K
from edgar_rag.pipeline import LLM_SQL_MODES, MODES, compose_answer, format_value, retrieve
from edgar_rag.question_filters import detect_ticker, filters_from_question

app = FastAPI(title="EDGAR RAG")

# Injected into a served filing: highlights the fact whose element id is in ?highlight= or sent by the parent
# page (postMessage), and reports back whether it was found and visible (facts in ix:hidden are not).
HIGHLIGHT_SCRIPT = b"""
<style>.edgar-hl{outline:3px solid #f59e0b!important;background:#fef3c7!important;border-radius:2px}</style>
<script>
(function () {
  function show(id) {
    document.querySelectorAll('.edgar-hl').forEach(function (e) { e.classList.remove('edgar-hl'); });
    var el = id ? document.getElementById(id) : null;
    var visible = !!(el && el.getClientRects().length);
    if (visible) { el.classList.add('edgar-hl'); el.scrollIntoView({block: 'center'}); }
    parent.postMessage({type: 'highlight-result', id: id, found: !!el, visible: visible}, '*');
  }
  window.addEventListener('message', function (e) { if (e.data && e.data.type === 'highlight') show(e.data.id); });
  var first = new URLSearchParams(location.search).get('highlight');
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { show(first); });
  else show(first);
})();
</script>
"""

TREND_SQL = """SELECT f.value_num, u.measure, c.period_type, c.start_date, c.end_date, c.duration_days
FROM facts f JOIN contexts c ON c.accession = f.accession AND c.context_id = f.context_id
LEFT JOIN units u ON u.accession = f.accession AND u.unit_id = f.unit_id
WHERE f.accession = ? AND f.concept = ? AND f.is_canonical = 1 AND f.parse_status = 'ok' AND c.dims_key = ?
  AND c.end_date = ? AND f.value_num IS NOT NULL"""


class AskRequest(BaseModel):
    question: str
    ticker: str | None = None
    form: str | None = None
    fiscal_year: int | None = None
    mode: str = "hybrid"
    llm_sql: str | None = None
    explain: bool = True


@lru_cache(maxsize=1)
def collection():
    from edgar_rag.vector_store import get_collection
    return get_collection()


def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


# ---------------------------------------------------------------- companies and filings
@app.get("/api/health")
def health():
    return {"facts_db": FACTS_DB_PATH.exists(),
            "index": INDEX_DIR.exists(), "frontend_built": (FRONTEND_DIST_DIR / "index.html").exists(),
            "modes": MODES, "llm_sql_modes": LLM_SQL_MODES}


@app.get("/api/companies")
def companies():
    conn = fact_store.connect()
    rows = conn.execute("""SELECT ticker, MAX(company_name) AS name, COUNT(*) AS filings,
        SUM(form = '10-K') AS annual, SUM(form = '10-Q') AS quarterly, MIN(period_end_date) AS first_period,
        MAX(period_end_date) AS last_period FROM filings GROUP BY ticker ORDER BY ticker""")
    return [dict(r) for r in rows]


@app.get("/api/companies/{ticker}/filings")
def company_filings(ticker: str):
    conn = fact_store.connect()
    rows = conn.execute("""SELECT accession, ticker, company_name, form, fiscal_year_focus, fiscal_period_focus,
        period_end_date, filing_date, n_facts, source_url FROM filings WHERE ticker = ?
        ORDER BY period_end_date DESC, filing_date DESC""", (ticker.upper(),))
    return [dict(r) for r in rows]


@app.get("/api/filings/{accession}/document")
def filing_document(accession: str):
    row = fact_store.filing_row(fact_store.connect(), accession)
    if row is None or not row["source_path"]:
        raise HTTPException(404, "filing not in the fact store")
    path = Path(row["source_path"]).resolve()
    if not path.is_relative_to(RAW_DIR.resolve()) or not path.exists():
        raise HTTPException(404, "filing file not found under data/raw")
    html = path.read_bytes()
    end = html.lower().rfind(b"</body>")
    html = html[:end] + HIGHLIGHT_SCRIPT + html[end:] if end >= 0 else html + HIGHLIGHT_SCRIPT
    return Response(html, media_type="text/html")


def trend_points(conn, ticker, concept, dims_key="", freq="annual"):
    """Values of one concept at each filing's period end. annual: 10-K full years (or year-end balances);
    quarterly: three-month periods from 10-Qs, Q4 derived as the 10-K year minus the nine months to Q3
    (a 10-Q never covers Q4), and every quarter-end balance."""
    filings = conn.execute("SELECT accession, form, fiscal_year_focus, fiscal_period_focus, period_end_date "
                           "FROM filings WHERE ticker = ? ORDER BY period_end_date", (ticker.upper(),)).fetchall()
    points, nine_months = {}, {}
    for filing in filings:
        for r in conn.execute(TREND_SQL, (filing["accession"], concept, dims_key, filing["period_end_date"])):
            point = {"end_date": r["end_date"], "value": r["value_num"], "unit": r["measure"], "form": filing["form"],
                     "accession": filing["accession"], "fiscal_year": filing["fiscal_year_focus"], "derived": None}
            days = r["duration_days"] or 0
            if r["period_type"] == "instant":
                if freq == "annual" and filing["form"] != "10-K":
                    continue
                point["label"] = f"{filing['fiscal_period_focus']} FY{filing['fiscal_year_focus']}"
            elif freq == "annual":
                if filing["form"] != "10-K" or not 350 <= days <= 380:
                    continue
                point["label"] = f"FY{filing['fiscal_year_focus']}"
            elif filing["form"] == "10-Q" and 80 <= days <= 100:
                point["label"] = f"{filing['fiscal_period_focus']} FY{filing['fiscal_year_focus']}"
            elif filing["form"] == "10-Q" and 260 <= days <= 290:
                nine_months[r["start_date"]] = r["value_num"]
                continue
            elif filing["form"] == "10-K" and 350 <= days <= 380 and r["start_date"] in nine_months:
                point.update(value=r["value_num"] - nine_months[r["start_date"]],
                             label=f"Q4 FY{filing['fiscal_year_focus']}", derived="10-K full year - 10-Q nine months")
            else:
                continue
            points.setdefault(point["end_date"], point)
    return [points[k] for k in sorted(points)]


@app.get("/api/trend")
def trend(ticker: str, concept: str, dims_key: str = "", freq: str = "annual"):
    if freq not in ("annual", "quarterly"):
        raise HTTPException(400, "freq must be annual or quarterly")
    return {"ticker": ticker.upper(), "concept": concept, "dims_key": dims_key, "freq": freq,
            "points": trend_points(fact_store.connect(), ticker, concept, dims_key, freq)}


# ---------------------------------------------------------------- sessions
@app.get("/api/sessions")
def sessions():
    return chat.list_sessions(chat.connect())


@app.post("/api/sessions")
def new_session():
    conn = chat.connect()
    return chat.get_session(conn, chat.create_session(conn))


@app.get("/api/sessions/{session_id}")
def session(session_id: str):
    conn = chat.connect()
    found = chat.get_session(conn, session_id)
    if found is None:
        raise HTTPException(404, "no such session")
    return dict(found, turns=chat.get_turns(conn, session_id), context=chat.context_usage(conn, session_id))


@app.delete("/api/sessions/{session_id}")
def remove_session(session_id: str):
    chat.delete_session(chat.connect(), session_id)
    return {"deleted": session_id}


# ---------------------------------------------------------------- asking
def evidence_payload(conn, retrieval):
    """What the UI shows for a retrieval: filing, facts (with dims_key for the trend chart), calculation,
    LLM SQL, passages and the template answer."""
    evidence, hits = retrieval["evidence"], retrieval["hits"]
    payload = {"plan": retrieval["plan"], "evidence": None,
               "hits": [{"id": h["id"], "text": h["text"], "score": h.get("score"), "source": h.get("source"),
                         "metadata": h["metadata"]} for h in hits]}
    if evidence is None:
        return payload
    filing = evidence["filing"]
    facts = []
    for item in evidence["facts"]:
        fact = dict(item["fact"])
        context = conn.execute("SELECT dims_key FROM contexts WHERE accession = ? AND context_id = ?",
                               (filing["accession"], fact["context_id"])).fetchone()
        fact["dims_key"] = context["dims_key"] if context else None
        facts.append({"role": item["role"], "fact": fact})
    final = evidence["final_value"]
    payload["evidence"] = {
        "status": evidence["status"], "issues": evidence["issues"], "facts": facts,
        "derivation": evidence["derivation"], "sql": evidence["sql"], "text_block": evidence.get("text_block"),
        "filing": {k: filing[k] for k in ("accession", "ticker", "company_name", "form", "fiscal_year_focus",
                                          "fiscal_period_focus", "period_end_date", "filing_date", "source_url")}
                  if filing else None,
        "template_answer": format_value(*final) if final else None,
    }
    return payload


def resolve_company(question, request, conn, facts, session_id, generate):
    """(ticker, how it was found, candidates). Order: the request, the rules, the conversation, the LLM."""
    if request.ticker:
        return request.ticker.upper(), "chosen", [request.ticker.upper()]
    companies = fact_store.companies(facts)
    found = detect_ticker(question, companies)
    if found["ticker"] or found["candidates"]:
        return found["ticker"], f"{found['source']}: {found['matched']}" if found["ticker"] else None, found["candidates"]
    previous = chat.last_filters(conn, session_id).get("ticker")
    if previous:
        return previous, "conversation", [previous]
    if generate:
        found = detect_ticker(question, companies, generate)
        if found["ticker"]:
            return found["ticker"], "llm", [found["ticker"]]
    return None, None, []


def answer_events(session_id, request, api_key=None):
    conn, facts = chat.connect(), fact_store.connect()
    llm_allowed = request.mode != "facts" or bool(request.llm_sql)   # facts mode stays LLM-free otherwise
    generate = None
    try:
        if llm_allowed:
            if not api_key:
                yield sse("error", {"message": "This mode uses the LLM: add your Groq API key in the sidebar, "
                                               "or switch to Facts mode (no key needed)."})
                return
            from edgar_rag import generation
            generate = partial(generation.generate, api_key=api_key)
        question = request.question.strip()
        standalone, rewritten = question, False
        history = chat.history_text(conn, session_id)
        if llm_allowed and history:
            yield sse("status", {"message": "Reading the conversation"})
            standalone, rewritten = chat.rewrite_question(question, history, generate)

        ticker, ticker_source, candidates = resolve_company(standalone, request, conn, facts, session_id, generate)
        detected = filters_from_question(standalone)
        query = {"question": question, "standalone": standalone, "rewritten": rewritten, "ticker": ticker,
                 "ticker_source": ticker_source, "form": request.form or detected.get("form"),
                 "fiscal_year": request.fiscal_year or detected.get("fiscal_year"),
                 "chosen": {"form": bool(request.form), "fiscal_year": bool(request.fiscal_year)},
                 "mode": request.mode, "llm_sql": request.llm_sql}
        yield sse("query", query)
        if ticker is None and request.mode != "vector":
            yield sse("need_company", {"candidates": candidates})
            return

        yield sse("status", {"message": "Looking up XBRL facts" if request.mode != "vector" else "Searching passages"})
        retrieval = retrieve(standalone, ticker, request.form, request.fiscal_year, TOP_K, request.mode, conn=facts,
                             collection=collection() if request.mode != "facts" else None, generate=generate,
                             llm_sql=request.llm_sql)
        evidence = evidence_payload(facts, retrieval)
        yield sse("evidence", evidence)

        needs_llm = request.mode != "facts" and (request.explain or not retrieval["evidence"]
                                                 or retrieval["evidence"]["final_value"] is None)
        if needs_llm:
            yield sse("status", {"message": "Writing the explanation"})
        try:
            result = compose_answer(standalone, retrieval, request.mode, use_llm=request.explain, generate=generate)
        except Exception as error:
            if not (retrieval["evidence"] and retrieval["evidence"]["final_value"] is not None):
                raise
            # The verified number doesn't need the LLM: keep it and say the explanation failed.
            result = compose_answer(standalone, retrieval, request.mode, use_llm=False, generate=generate)
            result["answer"] = f"(LLM explanation unavailable: {type(error).__name__})\n{result['answer']}"
        answer = {k: result[k] for k in ("answer", "final_answer", "answer_source", "unsupported_numbers")}
        yield sse("answer", answer)

        filing = (evidence["evidence"] or {}).get("filing") or {}
        filters = {"ticker": ticker, "form": filing.get("form") or query["form"],
                   "fiscal_year": filing.get("fiscal_year_focus") or query["fiscal_year"]}
        n = chat.add_turn(conn, session_id, question, standalone, result, filters,
                          {"query": query, **evidence, "answer": answer})
        yield sse("done", {"turn": n, "context": chat.context_usage(conn, session_id)})
    except Exception as error:
        yield sse("error", {"message": f"{type(error).__name__}: {error}"})


@app.post("/api/sessions/{session_id}/ask")
def ask(session_id: str, request: AskRequest, x_groq_api_key: str | None = Header(default=None)):
    if request.mode not in MODES:
        raise HTTPException(400, f"mode must be one of {MODES}")
    if request.llm_sql not in (None, *LLM_SQL_MODES):
        raise HTTPException(400, f"llm_sql must be one of {LLM_SQL_MODES}")
    if request.mode == "vector" and request.llm_sql:
        raise HTTPException(400, "llm_sql needs mode hybrid or facts")
    if not request.question.strip():
        raise HTTPException(400, "empty question")
    if chat.get_session(chat.connect(), session_id) is None:
        raise HTTPException(404, "no such session")
    api_key = (x_groq_api_key or "").strip() or None
    return StreamingResponse(answer_events(session_id, request, api_key), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- frontend
if (FRONTEND_DIST_DIR / "index.html").exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST_DIR, html=True), name="frontend")
else:
    @app.get("/", response_class=HTMLResponse)
    def frontend_missing():
        return ("<p>The frontend is not built. Run <code>npm install</code> and <code>npm run build</code> in "
                "<code>frontend/</code>, or <code>npm run dev</code> there and open http://localhost:5173.</p>")
