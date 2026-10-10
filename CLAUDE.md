# CLAUDE.md

Project context for Claude and a running history of work sessions.

## Documentation rules

Three markdown files are **maintained only by Claude**. Keep each one to its purpose:

| File | Purpose | Update when |
|---|---|---|
| `README.md` | High-level overview, setup, script usage with options | features, scripts or options change |
| `CLAUDE.md` | Project context, conventions, session history (this file) | every working session (add a history entry) |
| `METHODOLOGY.md` | How the implementation works and why, plus the implementation change log | any change to parsing, chunking, embeddings, retrieval, generation or evaluation |

- When a script's options change, update both its module docstring (usage block) **and** the README table.
- Record every implementation change in the METHODOLOGY change log (date, version, what, why, eval impact).
- Record measured evaluation numbers in METHODOLOGY with the settings used (filter mode, k, models).

## Project

RAG pipeline over SEC EDGAR 10-K / 10-Q filings (last ~5 years) using free tools:
an inline-XBRL fact store in SQLite, local embeddings, ChromaDB on disk, and Groq free tier (`openai/gpt-oss-20b`)
for explanations, text answers, judging and optional LLM-written SQL.

- **Current version:** v2 — "XBRL structured retrieval". Developed on branch `xbrl-structured-retrieval` and merged into
  `main` on 2026-10-04; that was the repo's first commit. v1 (basic vector RAG) remains as `--mode vector`.
  On 2026-10-10 company detection and a web app were added, and **v2 was wrapped up**. The next version (v3, an agent
  harness) is a **separate project** that reuses this project's `data/` in place. Don't start v3 work in this repo.
- **Remote:** private GitHub repo `GittyYash/EDGAR-app-v2` (created 2026-10-10).
- **Objective:** accurate fact extraction and basic inference (simple calculations), with high retrieval and answer
  evaluation scores. **The user wants deterministic retrieval wherever possible:** numbers come from validated XBRL facts
  and a template renders them; the LLM never writes the answer's number.

## Conventions

- Keep code simple and readable: plain functions, small modules, no framework abstractions
  (no LangChain/LlamaIndex). Short comments explain *why*, not *what*.
- All tunables go in `edgar_rag/config.py`; scripts only parse CLI options.
- Top-level scripts are thin CLIs (`argparse`) with a usage docstring; shared logic lives in `edgar_rag/`.
- Scripts that write data can be resumed (skip work already done); destructive resets need an explicit flag (`--rebuild`, `--overwrite`).
- Platform: Windows 11, PowerShell, Python 3.14. The user runs scripts in the uv venv `.venv`.
  Windows Smart App Control blocks torch, so query embedding uses `numpy_bert.py` and bulk embedding must use Colab.
- The user runs the pipeline and eval scripts and reports back. Claude gives the commands; its own checks run
  in-process with scratch scripts and a stubbed LLM (no Groq calls).
- Markdown docs are updated once at the end of a piece of work, not while implementing.

## Key facts about the data

- `data/raw/`: 138 tickers, 2,719 filings (679 10-K, 2,040 10-Q), primary HTML docs only (inline XBRL), ~7.7 GB.
  Downloaded before this project version; no download script in v1. `manifest.jsonl` lists every filing.
- Manifest accessions have dashes (`0000320193-24-000123`); benchmark accessions do not. The pipeline
  stores the **dash-free** form in metadata (`normalize_accession`).
- Benchmark (`data/evaluation/`, provided by the user): 30 issuers × one 10-K, 100 retrieval + 100 answer
  questions, no gold chunk IDs. Gold filings for **BAC, XOM, NKE are not in `data/raw`**, so those questions are skipped.
- **Default benchmark is v1.1** (`*_v1_1.json`, 2026-09-30). Every gold was re-verified against its filing; the v1.0
  `*_verified.json` files are kept. v1.1 fixed:
  - Visa operating income: ≈$24.3B → $23,595M
  - LOW: FY2025 → FY2024 / "fiscal 2024" (Lowe's own naming)
  - the INTC net-loss wording
  - rounded golds replaced by exact figures
  Per-record evidence is in `verification`; reasons are in `change_v1_1`. `build_v1_1.py` was a scratch script and is not in the repo.
- INTC net loss gold is negative (−19.233); filings print losses in parentheses. Metrics compare magnitudes.
- Not in the data (common in user questions): GM, Ford (F), BAC, NKE. XOM has only 1 filing.
- Generated data is ~21.5 GB and gitignored (raw 7.7, facts 5.2, index 8.8, processed 0.7, colab 1.2).
- `data/facts/facts.sqlite`: 2,719 filings, 4,535,784 facts, 228 unresolved (APH/CB "nil" words, WFC FY2025 10-K
  without `ix:header`). `taxonomy_loaded = 0` everywhere, because `download_xbrl.py` has never been run.
  `section` is NULL for some filings' facts (e.g. INTC).
- Fiscal year comes from XBRL `dei:DocumentFiscalYearFocus` (the company's own fiscal year).
  It can be wrong in the source: CRM's 10-K for the year ending 2026-01-31 (`000110852426000060`) is tagged 2025,
  the same as the real FY2025 10-K, so `fiscal_year=2025` matches two CRM 10-Ks. With the v1.0 benchmark under
  `--filter ticker_year`, LOW "FY2025" matched the filing ending 2026-01-30 (not the gold filing ending 2025-01-31).

## Commands

```bash
python parse_filings.py            # Step 1 (text + fact markers)
python extract_facts.py            # Step 1b (XBRL -> data/facts/facts.sqlite)
python build_index.py --export-chunks   # Step 2 via Colab GPU: export -> colab/embed_chunks.ipynb ->
python build_index.py --embeddings      #   download data/colab/embeddings.npz -> build index + chunk_facts links
python query.py "question" [--ticker AAPL] [--mode hybrid|facts|vector] [--llm-sql always|fallback --show-sql]
start_app.bat                                       # web app: builds the UI if needed, serve.py, opens the browser
python serve.py [--no-browser] [--reload]           # web app server (http://127.0.0.1:8000)
python evaluate_retrieval.py --filter auto          # hybrid, no API key needed (--filter detect: company too)
python evaluate_answers.py --mode facts             # no LLM
python evaluate_answers.py --limit 10 [--judge] [--llm-sql always]
```

## Session history

Newest first.

### 2026-10-10 — Company detection, web app, v2 wrap-up
- **Company detection:** the user asked whether the LLM could remove the need for `--ticker`. Built
  `question_filters.detect_ticker`: rules (ticker in caps, name, aliases), with an LLM fallback whose reply must be a known
  ticker. `--ticker` is now optional; `--filter detect` was added to both evals.
  - The user's run: `--filter detect` = `--filter auto` on all 90 questions (evidence Hit@1 0.967), company detected 1.0.
- **Web app** (the user's mockup, refocused on provenance; the user confirmed the features and the stack):
  - FastAPI `edgar_rag/api.py` with streamed answers, `chat.py` and React/Vite/Tailwind in `frontend/`.
  - Features: answer card, sources panel, filing viewer with the fact highlighted, trend chart, filings tab, LLM-SQL panel.
  - Follow-ups are rewritten into standalone questions.
  - **The user's "25k context" = per chat session in the app**, compacted deterministically to digests.
  - `start_app.bat` gives a double-click launch, and `serve.py` opens the browser.
  - Groq key: entered in the browser, kept in `sessionStorage`, sent per request; the app never reads `.env`.
  - Checked by Claude with a stubbed LLM in the browser pane. **Not checked:** the real Groq path in the app.
  - The in-app browser pane blocks iframes (`ERR_BLOCKED_BY_CLIENT`), so the filing viewer was checked by opening the
    document URL directly.
- **The user's test questions exposed the pipeline's limits** (now in METHODOLOGY §11 and the README):
  - one company per question;
  - GM and Ford aren't in the data, so the Tesla/GM/Ford question answered for Tesla only;
  - unreported breakdowns (EV, ads) can match company totals;
  - chatty wording lowers the match score;
  - "cashflow" as one word wasn't recognised (fixed).
- **Design decision:** the user wants the app to work like a general LLM with better fact awareness and fewer tokens.
  Agreed direction: an **agent harness with the RAG pipeline as tools**, built as a **new v3 project** (new repo, same
  data in place). Claude wrote a v3 starter prompt for the user (kept outside this repo).
- **Wrap-up:**
  - pinned `requirements.txt`;
  - `*.sqbpro` ignored;
  - docs updated;
  - committed and pushed to the new private repo `GittyYash/EDGAR-app-v2` (`gh` isn't installed; the user created the repo
    on github.com).
  - The user's scratch files (`test.py`, `test2.py`, `test.ipynb`, `src/`, `pyproject.toml`, `uv.lock`) were left as they are.

### 2026-10-04 — LLM-written SQL for fact retrieval; docs pass; first commit + merge to main
- **The user asked for query enhancement:** the LLM writes SQL over the SQLite fact store, using the XBRL rules and schema.
  New `edgar_rag/sql_retrieval.py`, with `--llm-sql always|fallback` (query.py, evaluate_answers.py) and `--show-sql`.
  - The rules still pick the filing and period.
  - Values are read back by (accession, n) and validated.
  - Failures go back to the LLM for repair, up to 3 calls.
  - Read-only connection, an authorizer and a time limit.
  - Details in METHODOLOGY §13.
- **The user's runs:**
  - INTC: first wrong (two facts selected, first row taken). Fixed with a several-values check and guide text; then correct.
  - `--limit 30`: 27/27, the same concepts as the rules.
  - 11 hard ids: INTC correct, CVX wrong ($8,262M restricted-cash total vs $6,781M).
    8 of the 9 calculations passed only via stated figures, because the model put both roles in one block.
- **Open, not fixed (the user moved on to the docs and commit):**
  1. split a block at its `-- role:` lines;
  2. a confident wrong concept passes validation (CVX).
- Docs pass for the whole v2 branch (README, METHODOLOGY §12–§14). Correction to the 2026-09-30 entry below: a hybrid `auto`
  retrieval run on v1.1 does exist (`retrieval_20260930_123332`, evidence Hit@1 0.967).
- First git commit (everything was untracked) on `xbrl-structured-retrieval`, merged into `main`.
  The user's scratch files (`test.py`, `test2.py`, `test.ipynb`, `src/`, `pyproject.toml`, `uv.lock`) were committed as they were.

### 2026-09-27 to 09-29 — v2 XBRL structured retrieval built (branch `xbrl-structured-retrieval`)
- Built the deterministic XBRL design:
  - `ixbrl.py` / `ixt.py` → SQLite fact store;
  - fact markers → `chunk_facts`;
  - planner (rules), `fact_retrieval`, `calculations`, `validation`, `pipeline` (modes hybrid / facts / vector);
  - `taxonomy.py` + `download_xbrl.py`;
  - `fact_coverage.py`, `validate_facts.py`.
- The user re-parsed, re-indexed (Colab) and ran the evals (v1.0).
  - Retrieval: hybrid evidence Hit@1 0.944 (ticker_year) and 0.922 (ticker).
  - Answers: facts 0.944 numeric; hybrid 0.956 numeric (it stopped at ANS_051 on the Groq budget).
- Then fixed: the "consolidated net income" synonym (KO), `FACT_MIN_COVERAGE = 0.6` (CVX), and the unsupported-number
  check (dates, precision). Added `numpy_bert.py` after Smart App Control blocked torch.
- The docs were deliberately not updated until 2026-10-04.

### 2026-09-30 — Benchmark review and gold re-verification (benchmark v1.1)
- **The user asked whether the benchmark is adequate.** Claude's verdict: keep it as a frozen regression set, but it's
  too narrow to guide further work:
  - it's saturated (0.94–0.96 on 90 questions);
  - it covers about 1% of the filings and has no 10-Qs;
  - every question is a headline XBRL number;
  - the calculation questions give their operands in the question;
  - the retrieval and answer sets share 90 questions;
  - there are no unanswerable questions;
  - it has been tuned against.
  Recommended next: a held-out v2 set. It has not been built; the user hasn't decided.
- **The user asked to verify every gold and produce an updated dataset.** Claude checked all 110 unique questions:
  - 27 local filings: fact store + printed raw-HTML rows;
  - BAC, XOM, NKE: sec.gov in the browser pane.
  It wrote `*_v1_1.json` and switched `config` to them. The corrections are in the METHODOLOGY change log (2026-09-30).
  Loading and scoring the new files with `edgar_rag.metrics` was checked; **the eval scripts have not been re-run on v1.1**.
- The docs pass for the xbrl-structured-retrieval work is still pending. This session only touched the benchmark sections.

### 2026-09-26 — Step 0 analysed, step 2 applied
- The user ran step 0 (answer baseline, TOP_K=8, ticker_year, judge, 27 questions): numeric 0.926, judge 0.926,
  evidence_in_context 0.926. Both misses (WMT ANS_026, META ANS_015) were retrieval misses; there were no generation errors and no neighbouring-year errors.
- Step 2 applied: `TOP_K = 10` (config, README, METHODOLOGY). The user chose to skip a separate answer re-run;
  one full answer eval after the step 4 re-index will measure steps 1–4 together.
- Step 3 implemented: `edgar_rag/question_filters.py`, `query.py` auto form/year + `--no-detect`, `--filter auto` in both evals.
  The detector matches the benchmark labels on 96/100 questions. The user's `--filter auto` run gave ev MRR 0.442
  (ticker 0.308, ticker_year 0.487). The gap to ticker_year is exactly the 4 mismatched questions.
- Step 4 implemented: long tables are split with a repeated caption + header rows (`chunking.split_table`,
  `TABLE_HEADING_MAX_CHARS = 400`). Checked read-only on the 27 benchmark 10-Ks: +1.0% chunks, and fewer chunks over 512 tokens.
- **Next: the user re-parses and re-indexes** (steps 1 + 4 together) via Colab, then runs the retrieval evals (auto, ticker_year)
  and the full answer eval.
- **The user runs the pipeline/eval scripts themselves.** Claude gives the commands and doesn't run them.
- Claude's scratch script accidentally created an empty ChromaDB folder `data/index/chroma/chroma` (wrong path).
  Deleting it was blocked by the permission classifier; the user checked and the folder was already gone.

### 2026-09-25 — Improvement plan started: Groq switch, step 1 (table column check), metric fix
- The user gave a 6-step plan:
  - (0) baseline answer eval
  - (1) table column-shift check
  - (2) TOP_K 8→10
  - (3) detect year/form from the question + `--filter auto`
  - (4) repeat table headings in continuation chunks (re-index)
  - (5) reranker (ask before downloading)
  - Rules: measure after each step and stop before re-indexing or downloading. The user runs the eval commands and reports back.
- **LLM switched to Groq**, as the user asked. Answer and judge are both `openai/gpt-oss-20b` (the user chose this),
  with reasoning effort low and a token-based throttle. `.env` has `GROQ_API_KEY` only.
  **`groq` is not installed in the global Python yet**: the user must run `pip install groq`.
  - The user also has an uncommitted `pyproject.toml`/`uv.lock` (uv project with groq + dotenv), a `src/edgar_rag_pipeline_v2/`
    stub and a `test.py` Groq sample. Claude didn't touch them; `requirements.txt` stays the dependency list.
  - **The Groq path has not been run by Claude** (the package wasn't installed and no API calls were made).
  - The user's smoke test (`query.py` AAPL FY2024 net sales) worked: `Final answer: $391,035 million`, which is correct.
    The user now runs scripts in the uv venv `edgar-rag-pipeline-v2`. The answer had no `[n]` citation even though the prompt asks for one.
- **Step 1 done** (details and numbers in the METHODOLOGY change log). Real column misreads exist in segment, equity and debt tables.
  `table_to_text` now keeps empty slots; it's verified on examples but needs a re-parse and re-index (bundled with step 4).
- Found and fixed two metric gaps: negative gold (INTC) and rounded gold (tolerance). Found a suspect Visa gold.
  Re-ran the retrieval baseline: ticker ev MRR 0.308, ticker_year ev MRR 0.487.
- A PowerShell bulk replace once corrupted `evaluate_retrieval.py` (every `(` became `n`). Claude restored it.
  **Lesson: don't do multi-file text replacement with PowerShell arrays; use Edit.**
- Waiting on: the user's step-0 answer eval results. Steps 2+ come after that, so the answer baseline uses TOP_K=8.

### 2026-09-25 — Parsing review (no code change)
- The user questioned whether parsing is correct. Claude reviewed real outputs, e.g. the AAPL FY2024 EPS table and the
  JPM financial highlights. Both are correct: label + values on one line, correct order.
- Scanned the 27 benchmark 10-Ks for column shifts caused by dropping empty cells. The flagged rows checked by hand
  were false positives (separate `$` cells, trailing "Change" column). No confirmed shift, but it remains a theoretical risk.
- Every benchmark gold value exists in its parsed filing (seen in the first session), so parsing is not the retrieval bottleneck.
  The weaker point is chunking: chunks that start mid-table lose the column headers (years) and the unit line.

### 2026-09-24 — First full-index retrieval evaluation
- The user ran `evaluate_retrieval.py` (default `--filter ticker`) on the full index. Claude also ran `--filter ticker_year`.
  90 questions evaluated, 10 skipped (BAC/XOM/NKE).
  - ticker: evidence Hit@10 0.578, MRR 0.306
  - ticker_year: evidence Hit@10 0.856, MRR 0.481; filing Hit@1 0.956
  - Numbers and failure analysis are in the METHODOLOGY change log.
- Diagnosis:
  - (1) With only a ticker filter, 10-Qs and other years' 10-Ks crowd out the gold filing (top-1 from a 10-Q in 25/90).
  - (2) Within the right filing, MD&A prose outranks statement tables (evidence Hit@1 0.31).
- Environment note: the user runs scripts with the global Python 3.14 (no `.venv`). A `src/` folder exists
  in the project that Claude did not create.
- Answer evaluation (`evaluate_answers.py`) has not been run yet.

### 2026-09-24 — Colab GPU indexing
- User wanted indexing done in minutes instead of ≈6 h. The laptop has no CUDA GPU (Intel Arc 140T iGPU).
  The user chose to run embedding on Google Colab from VS Code (Google Colab extension) and keep the index local.
- Added `--export-chunks` and `--embeddings [PATH]` to `build_index.py`, `colab/embed_chunks.ipynb` (bge-small, fp16 on a T4),
  config paths `COLAB_*`, and `data/colab/` to `.gitignore`. Only embeddings run on Colab; ChromaDB is built locally.
- Discussed and rejected: bigger chunks. Cost scales with total tokens, and bge-small truncates input at 512 tokens.
- Verified locally with scratch paths: export → notebook code (CPU) → import gives the same top-10 as the CPU index,
  resume and skip work, and a model mismatch is refused. Measured ChromaDB inserts at ≈1,000 chunks/s (≈7–10 min for 430k).
  **The notebook has not been run on a real Colab GPU.**
- The user's Colab extension has **no "Upload to Colab"** menu item, so Google Drive is now the main transfer path
  (`My Drive/edgar_colab/`, mounted with "Colab: Mount Google Drive to Server..."). The notebook reads `/content` first, then Drive.
- The user was parsing (`parse_filings.py`) during the session.

### 2026-09-24 — v1 initial build
- Created the project structure, `edgar_rag/` package, the 5 CLI scripts, `requirements.txt`, `.env.example`, `.gitignore`, and the three docs.
- Decisions made with the user:
  - Use the existing downloaded data (no download script).
  - ChromaDB with **persistent** storage (`PersistentClient`, `data/index/chroma`).
  - Local embeddings (`BAAI/bge-small-en-v1.5`), because the Gemini free-tier embedding quota is too small for ~430k chunks.
  - Index all filings by default.
  - Answer model `gemini-3.1-flash-lite`.
  - Evaluation uses the user-provided benchmark.
- Verified in a temporary environment (outputs outside the project): parsing, chunking, indexing and
  retrieval evaluation on 5 companies' 10-Ks (25 filings, 7,065 chunks); numeric answer scoring unit
  cases; the evaluate_answers flow with a stubbed Gemini; the Gemini request format (with an invalid key).
  **The real Gemini answer path has not been run yet (no API key during the session).**
- Measured: embedding ≈ 22 chunks/s on CPU at batch size 16 (15/s at 64), so `EMBED_BATCH_SIZE = 16`.
- Smoke-test retrieval (21 benchmark questions whose filings were indexed; small partial index, so not v1 results):
  filing Hit@1 ≈ 0.90–1.00; evidence Hit@1 ≈ 0.19–0.24, Hit@10 ≈ 0.76–0.86. Evidence misses are real
  ranking misses (MD&A prose outranks statement tables), not metric errors.
- Next: user sets up the environment, runs the full parse + index, runs both evaluations, and records the results in METHODOLOGY.
