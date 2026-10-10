# EDGAR RAG Pipeline

> Maintained by Claude. High-level overview and how-to guide.
> Implementation details and change history: [METHODOLOGY.md](METHODOLOGY.md) · Project context and session history: [CLAUDE.md](CLAUDE.md)

Ask questions about SEC **10-K and 10-Q filings** (last ~5 years, 138 large S&P 500 companies) and get
answers backed by citations. Numbers come from the filings' own **XBRL facts**, looked up exactly and validated.
Retrieval runs locally (free); the LLM (**Groq's free tier**, `openai/gpt-oss-20b`) explains answers and handles text questions.
Use it from the command line or from a **web app** (chat, sources, the number highlighted in the filing, trend charts).

**Current version:** v2 — XBRL structured retrieval (on `main`; developed on branch `xbrl-structured-retrieval`),
plus company detection and the web app (2026-10-10). v1 (basic vector RAG) is still available as `--mode vector`.
**Goal:** extract facts and do simple calculations accurately, measured by retrieval and answer evaluations.

> **Quick start (web app):** with the data built (Steps 1–2), double-click `start_app.bat`, paste your Groq key in the
> sidebar (or use Facts mode without one), and ask. See [Step 5](#step-5-web-app).

---

## How it works

```
 EDGAR iXBRL ─┬─► parse_filings.py ──► text ──► build_index.py ──► ChromaDB (chunks, on disk)
              │                                  chunk + embed          │  chunk <-> fact links
              └─► extract_facts.py ──► SQLite fact store ◄──────────────┘
                                      (contexts, units, dimensions, facts)

 question ──► query.py or the web app (serve.py) ──► company, form, year detected from the question
                      ──► plan: fact / calculation / text, which filing, which period   (rules)
                      ──► find the fact(s): word-matching rules, or SQL written by the LLM (--llm-sql)
                      ──► validate, calculate in code ──► "Final answer:" rendered from the fact
                      ──► the chunks that show the fact + similar chunks ──► the LLM explains, with [citations]
```

| Component | Choice | Cost |
|---|---|---|
| Filings | Already downloaded to `data/raw/` (2,719 filings) | — |
| XBRL facts | Extracted from the inline XBRL into SQLite (`data/facts/facts.sqlite`, 4.5M facts) | free, local |
| Embeddings | `BAAI/bge-small-en-v1.5`, runs locally or on a free Colab GPU for bulk indexing | free, no key |
| Vector store | ChromaDB, persistent on disk (`data/index/chroma`) | free, no server |
| LLM (explanations, text answers, judge, optional SQL) | `openai/gpt-oss-20b` via Groq | Groq free tier |

---

## Project layout

```
├── parse_filings.py        Step 1: HTML filings -> clean text (with invisible fact markers)
├── extract_facts.py        Step 1b: inline XBRL -> SQLite fact store
├── download_xbrl.py        Step 1c (optional): each filing's taxonomy files + SEC instance from EDGAR
├── build_index.py          Step 2: chunk + embed + store in ChromaDB, and link chunks to facts
├── query.py                Step 3: ask a question
├── evaluate_retrieval.py   Step 4a: retrieval + fact metrics (no API key needed)
├── evaluate_answers.py     Step 4b: answer accuracy
├── serve.py                Step 5: run the web app (API + built frontend), opens the browser
├── start_app.bat           Step 5: double-click launcher (Windows)
├── fact_coverage.py        Tool: how many benchmark golds exist as XBRL facts
├── validate_facts.py       Tool: compare extracted facts with the SEC's XBRL instance
├── edgar_rag/              Shared code
│   ├── config.py           All settings (paths, chunk size, model names, top-k, fact thresholds, chat limits ...)
│   ├── parsing.py, chunking.py, embeddings.py, numpy_bert.py, vector_store.py, retrieval.py   text + vector side
│   ├── ixbrl.py, ixt.py, fact_store.py, taxonomy.py                                          XBRL extraction + store
│   ├── planner.py, question_filters.py, fact_retrieval.py, sql_retrieval.py, text_match.py   planning + finding facts
│   ├── validation.py, calculations.py, pipeline.py, generation.py                            validation + answers
│   ├── api.py, chat.py     web app: HTTP API (streamed answers), chat sessions + context compaction
│   └── metrics.py          evaluation helpers
├── frontend/               web app UI (React + Vite + Tailwind); `npm run build` -> frontend/dist
├── colab/
│   └── embed_chunks.ipynb  Step 2 on a free Colab GPU (embeddings only)
├── data/
│   ├── raw/                Downloaded filings + manifest.jsonl
│   ├── evaluation/         Benchmark question sets (retrieval + answer)
│   ├── processed/          (generated) clean text per filing
│   ├── facts/              (generated) facts.sqlite
│   ├── xbrl/               (generated, optional) taxonomy files from download_xbrl.py
│   ├── colab/              (generated) chunks sent to Colab + vectors downloaded from it
│   ├── index/chroma/       (generated) vector index
│   └── app/                (generated) web app chat sessions (sessions.sqlite)
├── results/                (generated) evaluation outputs
├── requirements.txt        exact tested versions
└── .env.example            Template for your Groq API key (command-line scripts)
```

Only code, the manifest and the benchmark files are in git. The generated data (about 21 GB: raw filings 7.7 GB,
fact store 5.2 GB, index 8.8 GB) stays on the machine that built it; a fresh clone has to run Steps 1–2 first.

---

## Setup

### 1. Python environment

Python 3.11+ (tested on 3.14). From the project folder in PowerShell:

```bash
python -m venv .venv
```
```bash
.venv\Scripts\Activate.ps1
```
```bash
pip install -r requirements.txt
```

> **Windows long paths:** if `pip` fails with `No such file or directory ... onnxruntime ...`, the full
> path is longer than Windows allows. Keep the `.venv` inside this project folder (a short path),
> or turn on long-path support (search for "Enable Win32 long paths" in the Windows docs).

### 2. Vector database (ChromaDB): manual setup

ChromaDB runs **inside Python**. There is no server to install and nothing to download separately.

1. **Install:** `pip install chromadb` (already included in `requirements.txt`).
2. **Check it works:**
   ```bash
   python -c "import chromadb; c = chromadb.PersistentClient(path='data/index/chroma'); print('ChromaDB OK, collections:', c.list_collections())"
   ```
   This creates the empty folder `data/index/chroma`. `PersistentClient` saves everything to that folder,
   so the index survives restarts and never needs rebuilding unless you change chunking or embeddings.
3. **Fill it:** run `build_index.py` (Step 2 below). It creates the collection `edgar_filings`.
4. **Inspect it at any time:**
   ```bash
   python -c "import chromadb; c = chromadb.PersistentClient(path='data/index/chroma'); col = c.get_collection('edgar_filings'); print(col.count(), 'chunks'); print(col.peek(1)['metadatas'])"
   ```
5. **Reset it:** run `python build_index.py --rebuild`, or delete the `data/index/chroma` folder.

### 3. Embedding model

No setup needed. `BAAI/bge-small-en-v1.5` (~130 MB) downloads from Hugging Face the first time
`build_index.py` runs and is cached after that.

If Windows blocks torch ("An Application Control policy has blocked this file", from Smart App Control), queries
still work: the same model runs in plain numpy (`edgar_rag/numpy_bert.py`) once it's in the Hugging Face cache.
That is too slow for bulk indexing, so build the index on Colab (Step 2A).

### 4. Groq API key (free)

1. Create a key at <https://console.groq.com/keys>.
2. **Web app:** paste it into the sidebar's *Groq API key* field. The browser keeps it in that tab only
   (`sessionStorage`, gone when the tab closes) and sends it with each question; the server never stores it.
3. **Command-line scripts** (`query.py`, the evaluations): copy `.env.example` to `.env` and paste the key:
   `GROQ_API_KEY=...`. `.env` is in `.gitignore`, so it is never committed. The web app doesn't read it.

Free-tier limits per model: 30 requests/min, **8K tokens/min**, **200K tokens/day**
(see <https://console.groq.com/docs/rate-limits>). Tokens are the binding limit. After each call the code
waits long enough to stay under `TOKENS_PER_MINUTE` (7,000) and retries rate-limit errors automatically.
The answer model and the judge are both `openai/gpt-oss-20b`, so they share one daily budget.
A question costs about 3.5K tokens, or 4–5K with `--judge`, so about **40 judged questions fit in a day**.
`--mode facts` uses no LLM at all. `--llm-sql always` adds 1–3 calls of about 2–4K tokens each per question.

### 5. SEC User-Agent (only for `download_xbrl.py`)

The SEC asks for a User-Agent with your name and e-mail. Add a line like this to `.env`:
`SEC_USER_AGENT=Jane Doe jane@example.com`

### 6. Node.js (only to build the web app once)

The web app's UI is built with Node.js (<https://nodejs.org>, tested with Node 24). `start_app.bat` builds it
automatically the first time (`npm install` + `npm run build` in `frontend/`); after that Node isn't needed.

---

## Usage

Every script prints its full options with `--help`.

### Step 1: Parse filings

```bash
python parse_filings.py
```

| Option | Meaning |
|---|---|
| `--tickers AAPL MSFT` | only these companies |
| `--forms 10-K` | only these forms (`10-K`, `10-Q`) |
| `--limit 5` | stop after N filings (quick test) |
| `--overwrite` | re-parse filings that already have output |

Takes about 15–30 min for all 2,719 filings. Already-parsed filings are skipped.

### Step 1b: Extract the XBRL facts

```bash
python extract_facts.py
```

| Option | Meaning |
|---|---|
| `--tickers AAPL MSFT` | only these companies |
| `--forms 10-K` | only these forms |
| `--limit 5` | stop after N filings |
| `--overwrite` | re-extract filings that are already stored |

Writes `data/facts/facts.sqlite` with every filing's contexts, units, dimensions, facts (with their table row
labels and document location), duplicates and footnotes. No LLM, no network. Already-stored filings are
skipped. Run it before Step 2, so `build_index.py` can link chunks to facts.

### Step 1c (optional): Download taxonomy files

```bash
python download_xbrl.py --benchmark
```

| Option | Meaning |
|---|---|
| `--tickers AAPL MSFT` / `--forms 10-K` | only these filings |
| `--benchmark` | only the benchmark's gold filings |
| `--limit 5` | stop after N filings |
| `--no-instance` | skip the SEC's XBRL instance (`*_htm.xml`, the largest file) |

Fetches each filing's own schema, label/presentation/calculation/definition linkbases, `FilingSummary.xml` and
the SEC-extracted instance into `data/xbrl/`. Then run `extract_facts.py` again to load the labels and relationships.
These enable the company's own labels, the statement check and the calculation check. Needs `SEC_USER_AGENT` (Setup 5).
**Not run yet** for this project.

### Step 2: Build the vector index

There are two ways to build it. Both produce the same index in `data/index/chroma` on your machine.

| | How | Time for the full corpus (~430k chunks) |
|---|---|---|
| **A. Colab GPU** *(recommended)* | Embed on a free Colab T4 GPU from VS Code, build the index locally | about 20–30 min in total, including uploads and downloads |
| B. Local CPU | `python build_index.py` | about 6 hours (≈20 chunks/s) |

| Option | Meaning |
|---|---|
| `--tickers AAPL MSFT` | only these companies |
| `--forms 10-K` | only these forms |
| `--limit 10` | stop after N filings |
| `--rebuild` | delete the index and start again (with `--export-chunks`: export all filings; the index isn't touched) |
| `--export-chunks` | A: write the chunks that still need embedding to `data/colab/chunks.jsonl.gz` |
| `--embeddings [PATH]` | A: build the index from the Colab vectors (default `data/colab/embeddings.npz`) instead of embedding on the CPU |
| `--links-only` | only rewrite the chunk ↔ fact links in the fact store (no embedding) |

Every mode skips filings that are already in the index, so any run can be stopped and resumed.
While indexing, each chunk is linked to the XBRL facts it shows (`chunk_facts` in the fact store). The markers are
removed before embedding, so the indexed text is unchanged.

#### A. Colab GPU from VS Code

**One-time setup**

1. In VS Code, install the **Jupyter** extension and the **Google Colab** extension (publisher: Google).
2. Open `colab/embed_chunks.ipynb`, click **Select Kernel → Colab → New Colab Server**, choose a
   **GPU** machine (**T4**), and sign in with your Google account when prompted.
   (**Auto Connect** gives a CPU server, which is too slow.)

**Each time you index**

1. **Export the chunks** after `parse_filings.py` has **finished**. A filing that is being written can't be read.
   ```bash
   python build_index.py --export-chunks
   ```
   This writes `data/colab/chunks.jsonl.gz` (about 150–250 MB for the whole corpus). It takes a minute or two.
2. **Upload through Google Drive:** in My Drive, create a folder `edgar_colab` and upload
   `data/colab/chunks.jsonl.gz` to it (use drive.google.com or Google Drive for desktop).
   *(Some extension versions also have **Upload to Colab** in the Explorer right-click menu, which puts the file
   in `/content/`. The notebook checks there first, so either way works.)*
3. **Mount Drive:** with the notebook connected to the GPU server, open the Command Palette (Ctrl+Shift+P) and run
   **Colab: Mount Google Drive to Server...**. This adds a mount cell to the notebook. Run it and allow access.
4. **Run the remaining cells** of `colab/embed_chunks.ipynb`. The first cell checks for a GPU, and the
   settings cell prints which file it reads. Embedding should take about 5 minutes, and the notebook prints the
   real speed. The result is `My Drive/edgar_colab/embeddings.npz` (about 350 MB).
5. **Download** `embeddings.npz` from the `edgar_colab` folder in Drive into `data/colab/`.
6. **Build the index locally** from the vectors. This takes about 7–10 min, because ChromaDB inserts
   about 1,000 chunks/s:
   ```bash
   python build_index.py --embeddings
   ```
   Filings with no vectors in the file are skipped and listed. This happens when they were parsed
   after the export, or when chunk settings changed. To add them, repeat steps 1–6; only those
   filings will be exported. Replace the old `chunks.jsonl.gz` in Drive with the new one.
7. When you're done, remove the Colab server (**Colab: Remove Server**) so it doesn't use up
   your free GPU time.

To rebuild everything, for example after changing chunking, run `--export-chunks --rebuild` first
and `--embeddings --rebuild` at the end.

The Colab notebook uses the same model (`config.EMBEDDING_MODEL`) in float16. `build_index.py` refuses
vectors made with a different model. Query embedding stays local on the CPU, which takes a few ms per question.

#### B. Local CPU

```bash
python build_index.py
```

This embeds on the CPU at about **20 chunks/second**, so the full corpus takes **about 6 hours**. To get
results sooner, index the 10-Ks first (`--forms 10-K`), then run again without that option to add the 10-Qs.

### Step 3: Ask questions

```bash
python query.py "What was Apple's total net sales in fiscal 2024?"
```

| Option | Meaning |
|---|---|
| `--ticker AAPL` | the company (default: detected from the question, see below) |
| `--mode hybrid / facts / vector` | `hybrid` *(default)*: XBRL facts + the chunks that show them, the LLM explains · `facts`: XBRL facts only, no chunks, no LLM · `vector`: v1 vector search + LLM answer |
| `--form 10-K` | only this form |
| `--year 2024` | only this fiscal year (the company's own fiscal year) |
| `--top-k 10` | number of chunks sent to the LLM (default 10) |
| `--no-llm` | hybrid: skip the LLM explanation when the fact resolves |
| `--llm-planner` | let the LLM pick among the candidate facts when the rules can't decide |
| `--llm-sql always / fallback` | the LLM writes the SQL that finds the facts, for every question (`always`) or only when the rules fail (`fallback`) |
| `--show-sql` | print each LLM-written query and why any attempt was rejected |
| `--related` | show the taxonomy relations of the answer's concept (needs Step 1c) |
| `--show-chunks` | print the retrieved chunks too |
| `--retrieve-only` | stop after retrieval: no answer call (`--llm-planner` / `--llm-sql` still run) |
| `--no-detect` | don't guess the company, form and year from the question |

**Automatic company/form/year detection:** options you don't pass are read from the question.
- **Company:** a ticker in capitals (`MSFT`), the company's name (`Apple's`, `Coca-Cola`, `Lowe's`) or a common alias
  (`Google`, `Disney`, `J&J`). Tickers that are ordinary words (`IT`, `NOW`, `ON`, `C`, `MA`, ...) are found by name only.
  If the question names two companies it stops and lists them. If it names none, the LLM picks from the
  company list (not in facts mode), and its reply must be one of the 138 tickers.
- **Year:** `fiscal 2024` / `FY2024` / `in 2024` / `at December 31, 2024` → 2024.
- **Form:** quarter words (`second quarter`, `Q2`, `six months`) → 10-Q; otherwise a question with a year → 10-K.

Options you pass always win. Details: [METHODOLOGY.md §14](METHODOLOGY.md).

**Output (hybrid / facts):**
- The plan: fact, calculation or narrative, with its period.
- The filing used.
- The structured evidence for each fact: concept, exact value, unit, period, dimensions, the table row it's shown in,
  and the validation checks.
- For calculations, the formula and its inputs.
- Then the answer: a `Final answer:` line rendered from the validated value, plus the LLM's explanation with `[n]`
  citations (hybrid), and the sources.

**`--llm-sql`:** the rules still choose the filing and the period. The LLM gets the fact store's schema, the XBRL rules,
the exact period dates and the best word-matched facts, and writes a read-only `SELECT`. The values it finds are read
from the database and validated like any other fact, so the LLM never writes the answer's number. Details and current
results are in [METHODOLOGY.md §13](METHODOLOGY.md).

### Step 4: Evaluate

Benchmark: 30 companies × one 10-K each, 100 retrieval + 100 answer questions (`data/evaluation/`).
The default is **benchmark v1.1** (`*_v1_1.json`): the provided v1.0 files (`*_verified.json`, kept for
comparison with older results) with every gold value re-checked against its filing. Each record's
`verification` field holds the evidence, and `change_v1_1` explains any correction.

```bash
python evaluate_retrieval.py
```
```bash
python evaluate_answers.py --limit 10
```

| Option | Script | Meaning |
|---|---|---|
| `--mode hybrid / vector` | retrieval | pipeline (default hybrid) |
| `--mode hybrid / facts / vector` | answers | pipeline (default hybrid); `facts` needs no LLM or index |
| `--filter none / ticker / ticker_year / auto / detect` | both | search the whole index (vector only) / the question's company *(default)* / company + form + fiscal year from the benchmark labels / company + form and year **detected from the question text** / company too detected from the question (rules only; adds `company detected`). In hybrid/facts mode, `ticker`, `auto` and `detect` let the pipeline read the year from the question |
| `--k 10` | retrieval | chunks retrieved per question (default 10) |
| `--top-k 10` | answers | chunks sent to the LLM (default 10) |
| `--no-llm` | answers | hybrid: no LLM explanation when the fact resolves |
| `--llm-planner` | answers | let the LLM pick among ambiguous candidate facts |
| `--llm-sql always / fallback` | answers | find facts with LLM-written SQL (1–3 calls per question with `always`) |
| `--judge` | answers | also grade each answer with the LLM judge |
| `--ids ANS_001 ANS_091` | answers | only these question ids |
| `--limit 10` | both | first N questions only |
| `--dataset path.json` | both | use a different benchmark file (e.g. the v1.0 `*_verified.json` files) |

**What the numbers mean**

| Metric | Meaning |
|---|---|
| filing Hit@k | a chunk from the correct filing is in the top k |
| evidence Hit@k | a chunk from the correct filing **that contains the answer number** is in the top k |
| MRR | average of 1/rank of the first correct chunk (1.0 = always rank 1) |
| numeric_accuracy | the answer's final value is within 1% of the gold value |
| judge_accuracy | the LLM judge says the answer matches the gold answer (`--judge`) |
| evidence_in_context | the answer number was in the chunks given to the LLM. If this is high but accuracy is low, the problem is the prompt or model; if it's low, the problem is retrieval |
| facts resolved / fact_accuracy | (hybrid / facts) a validated fact or calculation was found / its value matches the gold within 0.1% |
| template_answers | share of answers whose final value came from a validated fact (not from the LLM) |
| with_unsupported_numbers | answers whose LLM explanation had a number the evidence doesn't support (the explanation is withheld) |
| sql_calls | (with `--llm-sql`) LLM calls spent writing SQL; each result row also keeps the queries |

Results are saved to `results/` as JSON (settings, summary and per-question details).
Questions whose filing isn't indexed (or, in facts mode, not in the fact store) are skipped and listed.
BAC, XOM and NKE are not in `data/raw`, so their questions are always skipped.

**Latest results** (details in [METHODOLOGY.md](METHODOLOGY.md) §16):
- hybrid retrieval, `auto`, v1.1: evidence Hit@1 **0.967**. v1 vector search was 0.189–0.311.
- hybrid retrieval, `detect` (company detected too), v1.1: identical, company detected **1.0**.
- facts mode answers (rules, no LLM): **88/90** on v1.1.
- `--llm-sql always`: 27/27 on the first 30 questions. INTC is fixed, but CVX is now confidently wrong, and the
  SQL step fails for 8 of 9 calculations (their stated figures still give the right answer).

### Step 5: Web app

**Start it:** double-click `start_app.bat` in the project folder (or run it from any cmd window). It uses `.venv`,
builds the UI the first time (needs Node.js, Setup 6), starts the server and opens <http://127.0.0.1:8000> in your
browser. Close its window to stop the app. Running it again while the app is up just opens the browser.

From a terminal instead:

```bash
.venv\Scripts\python serve.py
```

| Option | Meaning |
|---|---|
| `--port 8080` | another port (default 8000) |
| `--no-browser` | don't open the browser |
| `--reload` | restart when Python files change (development) |
| `--host` | address to listen on (default 127.0.0.1: this machine only) |

For UI development, run `npm run dev` in `frontend/` as well and open <http://localhost:5173> (it forwards `/api` to port 8000).

**Using it**
- **Groq API key:** paste it in the sidebar. It stays in that browser tab only and is never saved. **Facts** mode needs no key.
- **Ask** in plain English. Chips show the company, filing and period end used. Pick the company, form or year below the
  question box to override the detection. A question naming two companies asks which one.
- **Answer card:** the number with a badge (*Verified XBRL fact*, *Calculated*, *From filing text (LLM)*), the explanation
  with clickable `[n]` citations, notes, and collapsible **Calculation**, **Trend across filings** (annual/quarterly,
  Q4 derived and marked) and **LLM-written SQL** panels.
- **Show in filing:** opens the filing with the number highlighted.
- **Sources panel:** the filing, the validated facts (with their checks) and the passages.
- **Filings tab:** browse the 138 companies and their filings; *Ask about it* sets the chat filters to that filing.
- **Follow-ups** ("what about fiscal 2023?") are rewritten into a full question, shown as "Interpreted as".
- **Session context:** each conversation keeps at most 25k tokens of history for the LLM; older turns are compacted to
  one-line digests (meter in the sidebar). Conversations are saved in `data/app/sessions.sqlite`.
- **Settings** (sidebar): mode (Hybrid / Facts / Vector), LLM-written SQL (Off / Fallback / Always), LLM explanation.

The first question after starting takes about 30 s (the embedding model and index load); later ones are fast.
Hybrid uses about 4K Groq tokens per question, plus about 1K for a follow-up rewrite.
Details: [METHODOLOGY.md §15](METHODOLOGY.md).

### Tools

```bash
python fact_coverage.py
```
How many benchmark golds exist as an XBRL fact in their gold filing: the ceiling for the fact path (`--show` prints the matches).

```bash
python validate_facts.py --benchmark
```
Compares the extracted facts with the SEC's own XBRL instance (needs Step 1c). Options: `--tickers`, `--forms`,
`--benchmark`, `--show N` (mismatches printed per filing).

---

## Changing settings

All settings live in `edgar_rag/config.py`:
- chunk size/overlap, embedding model, `TOP_K`;
- fact matching thresholds (`FACT_MIN_SCORE`, `FACT_MIN_COVERAGE`, `FACT_AMBIGUITY_MARGIN`, `MAX_FACT_CHUNKS`);
- LLM-SQL limits (`SQL_*`);
- LLM model names, reasoning effort and the token throttle;
- web app: chat context limit and compaction (`CHAT_*`), sessions database path.

After changing the frontend, rebuild it: `npm run build` in `frontend/`.

After changing chunking or the embedding model, rebuild the index (`python build_index.py --rebuild`).
After changing fact extraction, run `python extract_facts.py --overwrite`.

---

## Known limitations

- **One company per question:** comparisons ("Meta vs Google") aren't supported; the app asks which company.
- **Only the 138 companies in the data.** Others (e.g. GM, Ford) aren't recognised, so "compare Tesla with GM and Ford"
  answers for Tesla only.
- **Breakdowns that aren't reported** ("EV cash flow", "cash flow from ads") can be answered with the company-wide total.
- **Long conversational questions** ("can you compare … show me the trend") can fail the fact match even when the plain
  question works.
- The open LLM-SQL problems (METHODOLOGY §13) and the rest of METHODOLOGY §11.

## Roadmap

- **v1 — Basic RAG retrieval:** parse → chunk → embed → dense retrieval with filters → LLM answer → evaluation (`--mode vector`).
- **v2 — XBRL structured retrieval** *(current, final)*: facts from inline XBRL in SQLite, rule-based planning and fact
  lookup, validation, template answers, fact-linked chunks, optional LLM-written SQL, company detection, web app.
- **Next — v3, a separate project:** an agent harness (the LLM leads the conversation, with this pipeline and the
  fact store as tools), reusing this project's data without rebuilding it.
