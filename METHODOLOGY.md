# Methodology

> Maintained by Claude. This file documents **how** the pipeline is implemented and
> **why**, and keeps a change log of every implementation change across versions.
> For setup and usage see [README.md](README.md); for project context see [CLAUDE.md](CLAUDE.md).

**Current version:** v2 — XBRL structured retrieval (developed on branch `xbrl-structured-retrieval`, merged into `main`
on 2026-10-04), plus company detection and a web app (2026-10-10). v1 (basic RAG retrieval) is kept as `--mode vector`.

---

## 1. Pipeline overview

```
data/raw/*.htm ─┬─parse_filings.py──> data/processed/*.json ──build_index.py──> data/index/chroma
 (EDGAR iXBRL)  │   text + fact markers                        chunk + embed      (ChromaDB)
                │                                                   │ chunk <-> fact links
                └─extract_facts.py──> data/facts/facts.sqlite <─────┘
                    contexts, units, dimensions, facts (+ optional taxonomy from download_xbrl.py)

question ──query.py──> plan (rules) ──> filing + period (rules) ──> fact(s): rules, or LLM-written SQL
                                                                      │ validate, calculate in code
                         chunks that show the fact + vector hits <────┤
                                                                      ▼
                         Final answer: rendered from the fact by a template (the LLM only explains)
```

| Stage | Code | Output |
|---|---|---|
| Parse | `parse_filings.py`, `edgar_rag/parsing.py` | `data/processed/<TICKER>/<FORM>/<ACCESSION>.json` |
| Extract XBRL facts | `extract_facts.py`, `edgar_rag/ixbrl.py`, `ixt.py`, `fact_store.py` | `data/facts/facts.sqlite` |
| Taxonomy (optional) | `download_xbrl.py`, `edgar_rag/taxonomy.py` | `data/xbrl/...`, taxonomy tables in the fact store |
| Chunk | `edgar_rag/chunking.py` (called by `build_index.py`) | chunks with context header; `chunk_facts` links |
| Embed | `edgar_rag/embeddings.py` (`numpy_bert.py` fallback) | 384-dim normalized vectors |
| Store | `edgar_rag/vector_store.py` | persistent Chroma collection `edgar_filings` |
| Detect company, form, year | `edgar_rag/question_filters.py` (§14) | ticker (or candidates), form, fiscal year |
| Plan | `edgar_rag/planner.py`, `question_filters.py` | fact / calculation / narrative, period, operands |
| Find facts | `edgar_rag/fact_retrieval.py` (rules), `sql_retrieval.py` (LLM-written SQL) | candidate facts |
| Validate, calculate | `edgar_rag/validation.py`, `calculations.py` | validated facts, derived values |
| Retrieve chunks | `edgar_rag/pipeline.py`, `retrieval.py` | fact-linked chunks + vector hits |
| Generate | `edgar_rag/pipeline.py`, `generation.py` | template `Final answer:` + LLM explanation |
| Evaluate | `evaluate_retrieval.py`, `evaluate_answers.py`, `fact_coverage.py`, `validate_facts.py`, `metrics.py` | `results/*.json` |
| Web app | `serve.py`, `edgar_rag/api.py`, `chat.py`, `frontend/` (§15) | chat UI with sources, filing viewer, trends |

All tunable values live in `edgar_rag/config.py`.

---

## 2. Data

- **Source:** 10-K and 10-Q filings from SEC EDGAR, already downloaded to `data/raw/`
  (primary HTML document per filing only; no exhibits).
- **Coverage:** 138 tickers (top S&P 500 companies), 2,719 filings — 679 10-K and 2,040 10-Q,
  fiscal years ~2021–2026.
- **Manifest:** `data/raw/manifest.jsonl`, one line per filing: `ticker, cik, company_name, form,
  accession, filing_date, report_date, primary_document, url, local_path`.
- Filings are inline-XBRL XHTML documents.

---

## 3. Parsing (HTML → text)

Implemented in `edgar_rag/parsing.py` using BeautifulSoup + lxml.

1. **Fiscal info** is read from the XBRL cover tags `dei:DocumentFiscalYearFocus` and
   `dei:DocumentFiscalPeriodFocus` (`FY`, `Q1`–`Q3`). This is the company's *own* fiscal year,
   which matters for non-calendar fiscal years (e.g. NVDA's FY2025 ends Jan 2025; HD's fiscal
   2024 ends Feb 2025). If the tag is missing, the period-end year from the manifest is used.
2. **Hidden content removed:** `<script>`, `<style>`, `<ix:header>` and any `display:none` element.
3. **Tables → pipe rows.** Every table row becomes one line with non-empty cells joined by
   `" | "`. Separate `$`, `%` and `)` cells are glued back onto their numbers:
   ```
   2024 | Change | 2023 | Change | 2022
   Total net sales | $391,035 | 2% | $383,285 | (3)% | $394,328
   ```
   *Why:* financial facts live in tables. Keeping a row's label and values on one line keeps
   them together in the same chunk and readable by the LLM.
   **Empty slots in number columns** (since 2026-09-25; applies after a re-parse). Dropping every empty
   cell would move later values into the wrong column whenever a row leaves a number column blank. So
   a row that has numbers keeps an empty slot (`| |`) for each number column it leaves blank:
   ```
   (Dollars in Millions) | 2024 (3) | 2023 (4) | 2022 (5)
   Innovative Medicine | MedTech | Total | Innovative Medicine | MedTech | Total | ...
   Cost of products sold | 14,036 | 13,345 | | 13,715 | 12,722 | | 14,066 | 10,397 |
   ```
   - *Number columns:* grid columns (colspan-aware; a cell's number sits at its last column) where
     at least 2 rows have a number (`parsing.is_value`, bare years excluded).
   - *Merging:* the same logical column can be anchored one or two grid columns apart in different
     rows (rows with and without a separate `$` cell). Neighbouring number columns that no row fills
     together are merged into one group (`value_column_groups`), so they produce at most one slot.
   - *Wide blanks:* one blank cell spanning several number columns (common in equity statements)
     produces one slot per column it covers.
   - Heading rows and header rows (no numbers) get no slots.
   - The slot is empty rather than "—", because filings already use "—" to mean zero.
4. **Block elements** (`div, p, li, h1–h6, tr, br`) end with a newline; whitespace is normalised
   and runs of blank lines collapse to one blank line (= paragraph boundary).

Output JSON per filing: `{"metadata": {...}, "text": "..."}` with metadata
`ticker, company_name, cik, form, accession (no dashes), filing_date, report_date,
fiscal_year, fiscal_period, source_url`.

Parsing takes about 0.2–0.7 s per filing.

---

## 4. Chunking

Implemented in `edgar_rag/chunking.py`.

- **Size:** `CHUNK_SIZE = 1500` characters, `CHUNK_OVERLAP = 200` characters.
- **Splitting:** paragraphs (blank lines) → lines → hard character cut, used only for a
  single line longer than the chunk size.
- **Packing:** pieces are packed into a chunk until the next one would exceed the size. The next
  chunk starts with the trailing pieces of the previous chunk, up to 200 chars of overlap. Overlap
  is dropped if it would push a chunk over the size limit.
- **Long tables** (a paragraph that is mostly `cell | cell` lines and longer than the chunk size) are split
  by rows. Every part starts with the table's **heading**, so a chunk from the middle of a table still says
  what each column is and what unit the numbers are in. The heading is made of:
  - the caption: the paragraph just above the table if it's short, e.g. `CONSOLIDATED BALANCE SHEETS / (In millions)`.
    It moves into the table's first part.
  - the header rows: rows before the first row with a number, e.g. `September 28, 2024 | September 30, 2023`.
    Trailing section labels without cells, such as `ASSETS:`, are left out.
  - capped at `TABLE_HEADING_MAX_CHARS = 400` by dropping lines from the top.
  *Why:* chunks that started mid-table used to lose the years and units (added 2026-09-26).
- **Context header:** each stored chunk starts with a header line such as
  `[Apple Inc. (AAPL) | 10-K | fiscal year 2024 | period ending 2024-09-28]`.
  *Why:* chunk text alone often doesn't name the company or year (e.g. "Total net sales | $391,035").
  The header is embedded with the chunk, so a question like "Apple … fiscal 2024" matches it, and
  the LLM can tell which filing a number comes from.
- **Chunk ID:** `<accession>-<chunk_index:04d>`, so IDs are the same on every run.

A typical 10-K gives about 150–300 chunks; a 10-Q about 80–150.

---

## 5. Embeddings

- **Model:** `BAAI/bge-small-en-v1.5` (sentence-transformers). 384 dimensions, 512-token input limit,
  runs locally on CPU.
- **Why local instead of API embeddings:** the corpus is roughly 0.5M chunks, and Gemini's
  free-tier embedding quota (about 1,000 requests a day) would take weeks. A local model is free,
  has no rate limits and gives the same result on every run.
- **Query prefix:** bge models expect queries to be prefixed with
  `"Represent this sentence for searching relevant passages: "`; documents are embedded without it.
- Vectors are L2-normalised, so cosine similarity = dot product.
- **Batch size 16:** measured ~22 chunks/s on CPU (Intel Core Ultra 9 285H) vs ~15 chunks/s at
  batch 64, because larger batches pad more to the longest chunk. Chunks average ~280 tokens.
  The full corpus (~430k chunks) takes about 6 hours.
- **Bulk embedding on a Colab GPU** (`colab/embed_chunks.ipynb`). Indexing is split into three steps:
  1. `build_index.py --export-chunks` chunks every filing that isn't indexed yet and writes
     `{id, text}` lines to `data/colab/chunks.jsonl.gz`. The text is the header plus the chunk, exactly what gets embedded.
  2. The notebook embeds them on a T4 with the same model and settings (`normalize_embeddings=True`,
     no prefix for documents). It runs in **float16**, which is about 2–3× faster than fp32 on a T4.
     It saves `ids`, `vectors` (float16) and `model` to `embeddings.npz`.
  3. `build_index.py --embeddings` re-chunks each filing locally and looks up its vectors by chunk ID.
     *Why re-chunk rather than ship metadata:* chunk IDs are deterministic, so only the text has to go
     to Colab. A filing whose IDs aren't all in the file is skipped and listed. This catches filings
     parsed after the export and changed chunk settings. A file made with a different model is refused.

  *Why only embeddings run on Colab:* the ChromaDB index is built by the same local ChromaDB version
  that later reads it, and the download is smaller than a whole Chroma folder. Queries are still
  embedded locally in fp32. On a test set of 2 filings (383 chunks), fp32 vectors stored as float16
  gave the **same top-10** as the CPU-built index, with scores differing by at most 2e-5. The GPU
  fp16 encode itself hasn't been compared with fp32 yet.
  Local ChromaDB inserts run at about 1,000 chunks/s, so the index build takes about 7–10 min for 430k chunks.
- **Torch-free fallback** (`edgar_rag/numpy_bert.py`, since 2026-09-29). Windows Smart App Control can block torch's
  DLLs. When `sentence-transformers` can't load, `embeddings.get_model` runs the same bge-small weights from the
  Hugging Face cache in plain numpy: same tokenizer, CLS pooling and normalization, with BLAS limited to 1 thread.
  It takes about 30 ms per query, and its vectors match the stored ones (cosine 1.000000). Bulk embedding at about 1 s
  per chunk is far too slow, so indexing has to use Colab on such a machine.

---

## 6. Vector store

- **ChromaDB `PersistentClient`** writing to `data/index/chroma`, collection `edgar_filings`,
  distance `cosine`. Everything is saved to disk automatically; no custom class is needed.
- We pass our own embeddings (`embedding_function=None`), so Chroma never downloads its own model.
- Each chunk stores its document text (header + chunk) and the filing metadata plus `chunk_index`.
- **Resumable indexing:** before indexing a filing, `build_index.py` checks whether any chunk with
  that `accession` exists and skips it if so. `--rebuild` deletes the collection first.

---

## 7. Retrieval (vector search)

This is the v1 path (`--mode vector`). In v2 it also supplies the document chunks for hybrid mode,
after the chunks linked to the retrieved facts (§12.6).

- The question is embedded (with the query prefix), and Chroma returns the top-k chunks by cosine
  similarity. The score shown is `1 − cosine distance`.
- **Metadata filters** (`edgar_rag/retrieval.py → build_filter`): `ticker`, `form`, `fiscal_year`,
  combined with `$and`. `--ticker` is always explicit. When `--form` / `--year` are not given,
  `query.py` detects them from the question with simple rules (`edgar_rag/question_filters.py`):
  - year, in order: `fiscal 2024` / `FY2024`, then bare years, then the year of a date; the latest year mentioned wins
  - form: `10-K`/`10-Q` in the text, then quarter words → 10-Q (`Q4`/fourth quarter → 10-K), then a year → 10-K
  - explicit options always win; `--no-detect` turns detection off
  - the evaluation's `--filter auto` = benchmark ticker + detected form/year
- Default `TOP_K = 10` chunks go to the LLM (8 until 2026-09-26, see change log).

---

## 8. Generation

- **Model:** `openai/gpt-oss-20b` on Groq (free tier) through the `groq` SDK, `temperature = 0`,
  `reasoning_effort = "low"`, `max_completion_tokens = 2048` (reasoning + answer). Replaced Gemini on
  2026-09-25 (see change log).
- **Prompt rules** (`ANSWER_PROMPT` in `edgar_rag/generation.py`): answer only from the context;
  include units; check that company and fiscal year match; show the formula for calculations;
  cite blocks `[n]`; say "Not found in the provided filings." when the answer isn't there; and end
  with `Final answer: <value with unit>`.
  *Why the final line:* it gives evaluation one fixed place to read the answer's value from.
- **Rate limiting:** the Groq free tier allows 30 requests/min, 8K tokens/min and 200K tokens/day per
  model. Tokens are the binding limit. After each call the next call waits
  `60 × tokens_used / TOKENS_PER_MINUTE` seconds (`TOKENS_PER_MINUTE = 7000`). Up to `MAX_RETRIES = 5`
  retries on rate-limit, server and connection errors, with backoff of 10, 20, 40 and 80 s.
- **Token budget:** the answer prompt averages about 2.7K tokens for top-8 (max 3.8K), measured with the
  bge tokenizer on 30 benchmark questions under `ticker_year`. Top-10 averages about 3.4K (max 4.8K).
  A judged question costs about 4–5K tokens in total, so about 40 judged questions fit in the daily budget,
  which the answer model and judge share.

---

## 9. Evaluation

### 9.1 Benchmark

Two files are provided by the project owner in `data/evaluation/` (v1.0, `*_verified.json`). Since
2026-09-30 the evals default to **v1.1** (`*_v1_1.json`): the same questions with every gold re-verified (§16, 2026-09-30).

| File | Records | Question types |
|---|---|---|
| `sec_rag_retrieval_eval_100_30_v1_1.json` | 100 | fact_extraction 82, table_retrieval 18 |
| `sec_rag_answer_eval_100_30_v1_1.json` | 100 | fact_extraction 78, table_retrieval 12, calculation 10 |

- 30 issuers, one fixed 10-K per issuer. Every record has `ticker, form, fiscal_period (FYxxxx),
  accession_number, question, gold_answer, gold_numeric_value, gold_unit`
  (`USD_millions | USD_billions | million_shares | percent`).
- **No gold chunk IDs** (they depend on each pipeline's chunking), so evidence is found by matching
  numbers (below).
- **Coverage gaps:** the gold filings for **BAC, XOM, NKE** are not in `data/raw` (those tickers
  were not downloaded). Their questions are **skipped and listed** by both eval scripts. The same
  applies to any gold filing that isn't indexed yet.
- **Fiscal-year label (fixed in v1.1):** v1.0 labelled LOW's 10-K (period ending 2025-01-31) `FY2025` and
  asked about "fiscal 2025". Lowe's own text and XBRL call that year fiscal 2024. v1.1 says FY2024 / "fiscal 2024".
  Unrelated to the benchmark: CRM's 10-K for the year ending 2026-01-31 is tagged fiscal year 2025 in its own
  XBRL, so two CRM 10-Ks have `fiscal_year = 2025`.
- **Wrong gold value (fixed in v1.1):** Visa FY2024 operating income (RET_050 / ANS_050). v1.0 said "approximately
  $24.3 billion", but the filing reports `Operating income | 23,595 | 21,000 | 18,813`. Under v1.0 the evidence
  could never match, and a correct answer scored as wrong.
- **v1.1 record fields:** `verification` holds the evidence for each gold (XBRL concept, period, dimensions,
  the number as shown, the row label and the printed filing row). `change_v1_1` is present on corrected records.

### 9.2 Filter modes (both eval scripts)

| `--filter` | Search restricted to | Purpose |
|---|---|---|
| `none` | whole index | hardest; tests pure semantic retrieval |
| `ticker` *(default)* | the question's company | realistic: user picks the company (`query.py --ticker`) |
| `ticker_year` | company + form + fiscal year | upper bound: user also picks the year |
| `auto` | company + form/year detected from the question | user picks only the company (`query.py --ticker`) |
| `detect` | company, form and year all detected from the question (rules only, §14) | user picks nothing (`query.py` with no filters); adds `company detected` |

In hybrid / facts mode, `ticker`, `auto` and `detect` pass only the company; the pipeline reads the form, year or date
from the question itself.

### 9.3 Retrieval metrics (`evaluate_retrieval.py`)

For each question, retrieve the top-k chunks (default k = 10) and record:

- **filing rank:** rank of the first chunk from the gold filing (`metadata.accession == accession_number`).
- **evidence rank:** rank of the first chunk from the gold filing that **contains the gold number**.

Reported, overall and per `question_type`: **Hit@1/3/5/10** (share of questions with rank ≤ k)
and **MRR** (mean of 1/rank, 0 if not found within k).

In hybrid mode (the default since v2) it also records the structured result. No LLM is called, so `--llm-sql` and
`--llm-planner` are not available here.
- **facts resolved:** share of questions with status resolved, ambiguous or partial.
- **facts correct:** the fact's value, or the computed value for calculations, matches the gold (`metrics.fact_matches_gold`, 0.1%).
- **facts gold_filing:** the facts came from the gold filing.

**Number matching in chunks** (`metrics.chunk_contains_value`): every number in the chunk is
multiplied by ×1, ×1e3, ×1e6 and ×1e9 (tables report in units, thousands, millions or billions)
and compared with the gold value converted to plain units, allowing 0.1% relative difference.
The tolerance is widened to half a unit of the gold's last digit for rounded golds: "6.8" billion
allows ±0.05B (v1.1 replaced the rounded dollar golds with exact figures, so this now matters mainly for v1.0). Values are compared by **magnitude**, because losses are printed `(19,233)` while
some gold values are negative (INTC: −19.233). Answers are also compared by magnitude.
Percent golds are compared ×1 only. Bare four-digit numbers from 1990–2039 are ignored, since they
are usually years. This is a **proxy**: a chunk that happens to contain the same number in
another context would count as evidence.

### 9.4 Answer metrics (`evaluate_answers.py`)

- **numeric_accuracy:** share of answers where some number on the `Final answer:` line (or the
  whole answer if that line is missing) is within **1%** of the gold value. Scale words are
  understood (`million, billion, bn, B, M, thousand, K, trillion`). A number with no unit is taken
  as-is.
- **judge_accuracy** (only with `--judge`): the judge model (`config.JUDGE_MODEL`, currently the same
  `gpt-oss-20b` as the answer model) is given the question, gold answer and candidate answer and replies
  CORRECT/INCORRECT. It accepts rounding and unit conversions. Costs one extra LLM call per question.
  Because the same model answers and judges, the judge may be lenient toward its own answers.
  `numeric_accuracy` is the objective check.
- **evidence_in_context:** share of questions where at least one chunk sent to the LLM contains
  the gold number (from any filing). This separates the two failure types:
  - evidence missing → retrieval problem
  - evidence present but answer wrong → generation or prompt problem.

  Not computed for `calculation` questions, because their gold value (e.g. a growth %) is derived
  and never appears in the filing.
- **fact_accuracy** (hybrid / facts): the structured value matches the gold within 0.1%.
- **template_answers:** share of answers whose final line came from a validated fact or calculation (not from the LLM).
- **with_unsupported_numbers:** answers whose LLM explanation contained a number no evidence supports (§12.7).
- **sql_calls** (with `--llm-sql`): LLM calls spent writing SQL. Each row also keeps the SQL log, with every attempt and its problem.

`--mode`, `--no-llm`, `--llm-planner` and `--llm-sql` choose the pipeline (§12.8, §13).

Results (settings, summary, per-question rows) are saved to `results/<retrieval|answers>_<timestamp>.json`.

---

## 10. Parameters

| Parameter | Value | Where |
|---|---|---|
| Chunk size / overlap | 1500 / 200 chars | `config.CHUNK_SIZE`, `config.CHUNK_OVERLAP` |
| Table heading repeated per part | up to 400 chars | `config.TABLE_HEADING_MAX_CHARS` |
| Embedding model | `BAAI/bge-small-en-v1.5` | `config.EMBEDDING_MODEL` |
| Embedding batch size | 16 | `config.EMBED_BATCH_SIZE` |
| Distance | cosine | `vector_store.get_collection` |
| Top-k to LLM | 10 | `config.TOP_K` |
| Retrieval eval k | 10 | `evaluate_retrieval.py --k` |
| Answer model / judge | `openai/gpt-oss-20b` (Groq) | `config.ANSWER_MODEL`, `config.JUDGE_MODEL` |
| Reasoning effort / max output | low / 2048 tokens | `config.REASONING_EFFORT`, `config.LLM_MAX_OUTPUT_TOKENS` |
| Temperature | 0 | `generation.generate` |
| Throttle | 7,000 tokens/min | `config.TOKENS_PER_MINUTE` |
| Chunk-evidence tolerance | 0.1% relative, or gold rounding if wider; magnitudes | `metrics.chunk_contains_value` |
| Answer tolerance | 1% relative; magnitudes | `metrics.answer_is_numerically_correct` |
| Fact match: min score / min coverage | 0.5 / 0.6 | `config.FACT_MIN_SCORE`, `config.FACT_MIN_COVERAGE` |
| Fact ambiguity margin | 0.05 | `config.FACT_AMBIGUITY_MARGIN` |
| Fact-linked chunks first in hybrid | 3 | `config.MAX_FACT_CHUNKS` |
| LLM SQL: calls / timeout / rows / hints per role | 3 / 5 s / 50 / 12 | `config.SQL_MAX_ATTEMPTS`, `SQL_TIMEOUT_SECONDS`, `SQL_MAX_ROWS`, `SQL_HINTS_PER_ROLE` |
| Fact value vs gold | 0.1% relative; magnitudes | `metrics.fact_matches_gold` |
| SEC download rate | 5 requests/s | `config.SEC_REQUESTS_PER_SECOND` |
| Chat session context / never-compacted turns | 25,000 tokens / last 4 turns | `config.CHAT_CONTEXT_MAX_TOKENS`, `CHAT_KEEP_RECENT_TURNS` |
| History sent with a follow-up rewrite | 2,500 tokens | `config.CHAT_PROMPT_HISTORY_TOKENS` |
| Token estimate | 4 characters per token | `config.CHARS_PER_TOKEN` |

---

## 11. Known limitations

- Company, form and year detection is rule-based (§14). A date is read as its calendar year, which is wrong for dates
  just after a fiscal year end (e.g. a cover-page share count "on January 28, 2025" belongs to the FY2024 10-K), and
  2-digit years (`FY24`) aren't recognised.
- **One company per question.** A question naming two companies in the store stops and asks which one; comparisons
  are not supported.
- **Silent narrowing (found in the web app, not fixed).** A question can be answered more narrowly than it was asked,
  with a "Verified XBRL fact" badge:
  - companies outside the 138 (e.g. GM, Ford) are not recognised, so "compare Tesla with GM and Ford" answers for Tesla only;
  - a breakdown that isn't reported ("EV cash flow", "operating cash flow from ads") can match the company-wide total
    once the other words match well enough.
- **Conversational wording lowers the match score.** Words such as "can you", "compare", "show me", "trend", "infer"
  and other companies' names count as question words, so a long chatty question can fall below `FACT_MIN_SCORE`
  even when the plain question resolves. The benchmark only asks plain questions.
- Dense retrieval only (no keyword/BM25, no reranker).
- Very large tables are split across chunks by row. Since 2026-09-26, each part repeats the caption and
  header rows, but a heading longer than 400 characters is cut from the top.
- A 10-K also contains prior-year comparative figures, so a question about FY2023 may be answered
  correctly from the FY2024 10-K. The filing-level retrieval metric counts that as a miss.
- Exhibits (e.g. EX-21, EX-13) are not included.

**Structured layer (v2)**
- **The taxonomy is not loaded:** `taxonomy_loaded = 0` for every filing, because `download_xbrl.py` hasn't been run.
  So company labels, the statement-concept tie-breaker and the calculation check are dormant, and `validate_facts.py` has never run.
- **Unresolved facts:** 228 of 4,535,784 facts (in 50 filings).
  - APH and CB 10-Ks show "nil" under `ixt-sec:numwordsen`; `ixt.NUMBER_WORDS` has no "nil" (whether the SEC maps it to 0 is unconfirmed).
  - The WFC FY2025 10-K's primary document has no `ix:header`, probably because it's a multi-document iXBRL set.
    All 54 of its facts are unresolved and its `fiscal_year_focus` is NULL.
- **Only reported numbers:** a question whose answer isn't a single tagged fact can't be answered from facts.
  Examples: an untagged total such as MCD franchised margins, or a sum such as CVX "cash, cash equivalents and
  marketable securities". It falls back to chunks (hybrid) or is not resolved (facts).
- **Fourth quarters** are not derived by the question pipeline (10-K year − nine-month 10-Q); the planner says so instead.
  Only the web app's trend chart derives them, and marks them as derived (§15).
- **Rule planner coverage:** growth %, margins and single facts only; other calculations need new rules or formulas.
- **LLM-written SQL** has known problems listed in §13.

---

## 12. Structured XBRL layer (v2)

*Why:* in v1 the answer was capped by vector ranking. MD&A prose outranked the statement tables (evidence Hit@1
0.31 under `ticker_year`), and the LLM had to read the right number out of 10 chunks. Every filing is inline XBRL, so
the numbers already exist as typed facts with periods, units and dimensions. v2 looks them up deterministically
wherever possible, and the LLM never chooses or writes the answer's number.

### 12.1 Extraction (`extract_facts.py`, `edgar_rag/ixbrl.py`, `edgar_rag/ixt.py`)
- The primary document is parsed as XML with lxml, so namespaces are kept. Contexts (entity, period, explicit/typed
  dimensions), units (normalized measures such as `iso4217:USD/xbrli:shares`), facts, continuations and footnotes are read.
- **Values** follow the iXBRL rules: displayed text → transform (`format`) → × 10^`scale` → negated when `sign="-"`.
  Parentheses never make a value negative.
  - Transforms are looked up by namespace + local name (TR 1–5 and the SEC registry).
  - An unknown transform raises an error and leaves the fact `unresolved` instead of guessing.
- **Location** per fact:
  - document-order number `n`, element id, DOM path;
  - section (the "Item N." heading in force);
  - table / row / column, row label and its group header;
  - hidden facts point to their visible stand-in.
- **Duplicates:** `semantic_key` = hash of concept, entity, period, dims, unit and language. Occurrences sharing a key
  are `single`, `complete`, `consistent` or `inconsistent`. The canonical occurrence is the most precise one
  (ties: visible first, then the earliest). Inconsistent duplicates are flagged and never resolved silently.
- `PARSER_VERSION = "ixbrl-1"`. No LLM and no network; resumable, `--overwrite` to redo.

### 12.2 Fact store (`edgar_rag/fact_store.py`, `data/facts/facts.sqlite`)
- One SQLite file, every table keyed by the dash-free accession:
  - `filings`: dei cover data, e.g. `period_end_date`, `fiscal_year_focus`, `fiscal_period_focus`
  - `contexts` + `context_dims`: `dims_key = ''` means no dimensions
  - `units`, `facts`
  - `footnotes`, `fact_footnotes`
  - `chunk_facts`
  - taxonomy tables: `concepts`, `labels`, `roles`, `relationships`
- `value` is exact decimal text and `value_num` a float. Long text blocks are stored zlib-compressed.
- Contents (2026-10-04): 2,719 filings, 4,535,784 facts, 228 unresolved.

### 12.3 Taxonomy (optional: `download_xbrl.py`, `edgar_rag/taxonomy.py`)
- `download_xbrl.py` fetches each filing's own `.xsd`, label, presentation, calculation and definition linkbases,
  `FilingSummary.xml` and the SEC-extracted instance (`*_htm.xml`). The SEC requires a User-Agent (`SEC_USER_AGENT`),
  and requests are throttled to 5/s.
- `extract_facts.py` then loads labels, roles and relationships.
- `validate_facts.py` compares the extracted facts with the SEC instance (numeric values exactly, text after whitespace
  normalization), which tests the whole ingestion.
- Not run yet (§11).

### 12.4 Chunk ↔ fact links (`parsing.py`, `build_index.py`)
- `parse_filings.py` puts an invisible private-use-character marker in the text for every ix fact, carrying the same
  `n` as the extractor. A numeric fact gets a marker before its value; a text fact gets start and end markers.
- `build_index.py` reads the markers per chunk, writes `chunk_facts` (`value`, `text_start`, `text_end`), and strips
  the markers before embedding. **The embedded text is byte-identical to v1.**
- A filing whose marker count doesn't match its extracted fact count gets no links (and a warning).
  `--links-only` rewrites links without embedding.

### 12.5 Planning (`edgar_rag/planner.py`)
- The rules always produce the same plan for the same question:
  - **kind:** `fact`, `calculation` (margin → `ratio_percent`; percent change / growth → `percent_change`) or
    `narrative` (how / why / describe / risks / policies, unless the question also asks for an amount).
  - **period:** fiscal year (`question_filters`), explicit dates (unless "fiscal" / "FY" is written),
    quarter kind (`quarter` / `ytd`), fiscal quarter (Q1–Q4).
  - **operands:** metric words and the figure the question states (`$62.360B of net income`).
- `--llm-planner` lets the LLM pick one candidate from a numbered list (values hidden) when the rules end
  ambiguous or not found.

### 12.6 Finding the fact with rules (`edgar_rag/fact_retrieval.py`)
1. **Filing:** the company's filing for the form and `fiscal_year_focus` (a 10-Q also needs its fiscal quarter). If two
   filings share a mis-tagged year, the one whose period ends in that calendar year wins. A dated question uses the
   filing whose period ends on, or whose cover date covers, that date.
2. **Period:** counted back from the filing's own period end. A 10-K takes the ~12-month duration (350–380 days) plus
   the instant at its end. A 10-Q takes ~3 months (80–100 days) or year-to-date.
3. **Candidates:** numeric facts in those contexts, with the expected unit kind (USD, shares, per share, pure),
   grouped by semantic key. Cover-page `dei:` facts carry their own dates.
4. **Score:** token F1 between the question (company words dropped) and each description of a fact: row labels (with
   their group header), company labels, the concept name, dimension members, and accounting synonyms (`SYNONYMS`).
   Ties are broken, in order, by:
   - the score with company words kept
   - row-label score, then concept score
   - whether the question names every dimension member
   - synonym priority
   - statement presence, then table presence
   - number of occurrences, then document order
5. **Decide:**
   - **resolved:** best score ≥ 0.5 and the matched words cover ≥ 60% of the question's.
   - **ambiguous:** an indistinguishable rival has a different value; still answered, with a note.
   - **not found:** otherwise. Also not found when the best-matching concept over all periods isn't reported
     for the asked period, rather than settling for a weaker concept.
   - A figure stated in the question selects the fact equal to it, to one unit of its last digit.
6. **Chunks (hybrid):** up to `MAX_FACT_CHUNKS = 3` chunks linked to the fact come first, in document order; vector
   hits from the same filing fill up to `TOP_K`. A narrative question whose topic matches a note's text block is
   searched inside that note first.

### 12.7 Validation and answering (`validation.py`, `calculations.py`, `pipeline.py`)
- **`validate_fact` errors** (make the fact invalid):
  - parse status, concept namespace, context, unit;
  - the value re-derives from its displayed text;
  - the period is the planned one;
  - an inconsistent duplicate.
- **Warnings:**
  - the entity isn't the filer;
  - the fact has dimension members the question doesn't name;
  - a hidden fact with no visible occurrence;
  - (with a taxonomy) the calculation children don't add up.
- **Calculations** run in code with exact decimals (`percent_change`, `ratio_percent`, `difference`, `sum`). When an
  operand isn't found, the question's own figure is used and flagged (status `partial`).
- The **`Final answer:` line is rendered by a template** from the validated value (e.g. `$391,035 million
  ($391.035 billion)`).
- In hybrid mode the LLM writes a 2–4 sentence explanation from the structured evidence and the chunks.
  `check_answer_numbers` then looks for numbers in it that no evidence supports:
  - dates, form names and citations are excluded;
  - a number is supported if it matches an evidence value to one unit of its own last digit, at any common scale.
  - An explanation with an unsupported number is withheld.
- Narrative and unresolved questions are answered by the LLM from chunks, as in v1.

### 12.8 Modes (`--mode`)
| Mode | Facts | Chunks | LLM |
|---|---|---|---|
| `hybrid` *(default)* | yes | fact-linked + vector | explanation only (and narrative answers) |
| `facts` | yes | none | none (unless `--llm-planner` / `--llm-sql`) |
| `vector` | no | vector | answers from chunks (v1) |

---

## 13. LLM-written SQL for fact retrieval (`--llm-sql`, `edgar_rag/sql_retrieval.py`)

*Why:* the rule matcher finds facts by word overlap, so it can confidently pick a neighbouring line. For example, INTC
"net loss, including non-controlling interests" matched the NCI-only line (−$477M) instead of `us-gaap:ProfitLoss`.
An LLM that knows XBRL concepts and the store's schema can write a precise query. The rest stays deterministic.

- **Fixed by the rules:** the plan, the filing and the period. The LLM is told the exact start and end dates.
- **The prompt:**
  - `SCHEMA_GUIDE`: the tables and columns, plus the XBRL rules:
    - a fact = concept + context + unit; `is_canonical`;
    - durations vs instants; `dims_key = ''` is the company total;
    - values are already scaled and signed;
    - NetIncomeLoss vs ProfitLoss vs the NCI share;
    - "find one reported fact, never parts to add up";
    - `section` is often NULL.
  - The filing (accession, form, fiscal year, period end).
  - Per role (`answer`, or the calculation's operands): the metric words, the period, the question's stated figure,
    and up to 12 hints. Hints are the filing's facts in that period ranked by the rule scorer
    (concept, `dims_key`, row label, unit; **no values**).
- **The reply:** one ```sql block per role, each selecting exactly one fact with columns `accession` and `n`.
- **Execution:**
  - read-only connection (`mode=ro`);
  - an authorizer that allows only reads;
  - a single `SELECT`/`WITH` statement;
  - a 5 s limit (progress handler) and at most 50 rows.
- **Checks per role:** the rows come from the chosen filing, the first row is numeric, and its value is the only one
  selected. The fact is then mapped to its canonical occurrence and passed through `validate_fact`.
  Any failure goes back to the LLM with the problem (the facts are described without values), up to 3 calls.
  - If the query still selects several values on the last call, the result is `ambiguous`.
  - If no call succeeds, `not_found`. For a calculation the question's stated figures are then used (`partial`).
- **Modes:**
  - `always`: every fact question uses the SQL search.
  - `fallback`: only facts the rules leave unresolved. A failed SQL search keeps the rules' result.
- **Cost:** about 1.6K prompt tokens for a fact question and 2.4K for a calculation, plus reasoning. Repairs repeat the prompt.

**Measured** (`--mode facts --llm-sql always`, benchmark v1.1; see change log 2026-10-04):
- **First 30 questions (27 evaluated):** 27/27, 31 calls. The rules alone also score 27/27 with the same concepts.
- **INTC ANS_074:** correct (ProfitLoss, −$19,233M); the rules get it wrong.
- **CVX ANS_048:** wrong. It returned `CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents` ($8,262M);
  the gold is $6,781M, and the rules return nothing.
- **9 calculation questions:** 9/9 numeric, but 8 of them **only because the question states its figures**. In those 8,
  the model put both roles' SELECTs in one ```sql block on every call. The executor rejects multiple statements and the
  parser found no block for the second role, so all 3 calls failed (status `partial`, no facts).
  ANS_092 resolved both operands on its second call.

**Known problems (open):**
1. Several roles written in one block (above). The fix: split a block at its `-- role:` comment lines.
2. A confident wrong fact passes validation when it is the right period and type but the wrong concept (CVX).
   Validation can't catch a concept mix-up.
3. With only 1/90 questions unresolved by the rules, `fallback` almost never runs on this benchmark.

---

## 14. Company detection (`question_filters.detect_ticker`)

*Why:* `--ticker` was the last filter a user had to give by hand; the web app has no command line at all.

The candidates are the companies in the fact store (`fact_store.companies`, 138). The rules, in order:
1. **Ticker in capitals** ("MSFT", "BRK-B"). Tickers that are also words or common abbreviations
   (`WORD_TICKERS`: "IT", "NOW", "ON", "C", "T", "V", "MA", "MS", ...) are only found by name.
2. **Company name**, matched as whole words, case-insensitive, with an optional plural/possessive "s"
   ("Lowe's" → "lowes", "Apple's"):
   - the store's name without what follows a "/" and without trailing legal suffixes (`LEGAL_SUFFIXES`: inc, corp, co,
     plc, group, N.V., ...): "COCA COLA CO" → "coca cola";
   - the same with generic trailing words removed (`GENERIC_NAME_WORDS`: systems, technologies, platforms, ...):
     "Cisco Systems" → "cisco". "holdings" is not generic, so "Booking Holdings" doesn't become "booking" (which would
     match "bookings");
   - `COMPANY_ALIASES` for common names the legal name doesn't give ("Google" → GOOGL, "Disney" → DIS, "J&J" → JNJ).
3. A match inside a longer match of another company is dropped ("GE" inside "GE Vernova").
4. One company → that ticker. Two or more → no guess; the candidates are returned (query.py stops with a message,
   the web app asks "Which company?").
5. Nothing found and an LLM is allowed → the LLM gets the question and the list "TICKER: name" (about 900 tokens) and
   must reply with one ticker or NONE. The **whole reply** must be a known ticker, so a ticker can't be picked out of a
   sentence ("I think IT is none" would otherwise read as Gartner).

`query.py` uses it when `--ticker` is missing (the LLM fallback is off in facts mode unless `--llm-sql` / `--llm-planner`
is on; `--no-detect` turns detection off). The evaluations' `--filter detect` uses the rules only.

**Measured:** on the 110 unique benchmark questions the rules find the gold company for all 102 whose company is in the
store; the 8 others (BAC, NKE) correctly find none. `evaluate_retrieval.py --filter detect` (v1.1, hybrid) is identical
to `--filter auto` question by question (change log 2026-10-10).

---

## 15. Web app (`serve.py`, `edgar_rag/api.py`, `edgar_rag/chat.py`, `frontend/`)

*Why:* a chat interface in which every number can be traced to the filing that reports it.

**Answering.** The API runs the same `pipeline.retrieve` + `pipeline.compose_answer` as `query.py` (`answer()` was split
in two so the verified number can be shown before the LLM explanation arrives). The answer streams as Server-Sent
Events: `query` (company and how it was found), `need_company`, `evidence` (filing, validated facts with `dims_key`,
calculation, LLM SQL, passages, the template answer), `answer`, `done`, `error`. If the LLM explanation fails, the
template answer is still shown.

**Company.** In order: the company the user picked, the rules (§14), the company of the session's last turn, then the
LLM fallback.

**Follow-ups** (`chat.rewrite_question`). With earlier turns in the session (and an LLM allowed), the LLM rewrites the
question to stand alone ("what about fiscal 2023?" → "What was Apple's net income in fiscal 2023?"), from the newest
`CHAT_PROMPT_HISTORY_TOKENS` of the session context. A rewrite is rejected (the original is used) when it is empty, much
longer than the question, or drops a number the user wrote. The UI shows "Interpreted as".

**Session context limit** (`chat.compact`). A session's context is its turns as text: recent turns in full, older ones as
one-line digests (`Q3: <question> -> <final answer> [AAPL 10-K FY2024]`). After each turn, if the context is over
`CHAT_CONTEXT_MAX_TOKENS` (25,000; estimated at 4 characters per token), the oldest full turns (except the last
`CHAT_KEEP_RECENT_TURNS`) become digests, then the oldest digests are dropped. Compaction is deterministic (no LLM
summary), so a digest can't change a number. The UI still shows every turn. Only the newest 2,500 tokens go to Groq per
request, because the free tier allows 8K tokens per minute.

**Filing viewer.** `/api/filings/{accession}/document` serves the filing's HTML from `data/raw` (only paths from the fact
store, inside `data/raw`) with a script that highlights the fact's inline-XBRL element (`facts.element_id`) and reports
whether it is visible (facts in `ix:hidden` are not). The page is shown in a sandboxed iframe.

**Trend chart** (`api.trend_points`). One concept (and `dims_key`) at each filing's period end, read per filing through the
`(accession, concept)` index (about 40 ms for 20 filings; one joined query took 28 s). Annual: 10-K years of 350–380
days, or year-end balances. Quarterly: three-month 10-Q periods, and **Q4 derived** as the 10-K year minus the
nine-month 10-Q with the same start date (marked "derived" in the chart).

**Groq API key.** The user types the key into the app; the browser keeps it in `sessionStorage` (that tab only, gone when
it closes) and sends it with each question in the `X-Groq-Api-Key` header. The server builds the `generate` call with
that key for the request (`generation.get_client(api_key)`) and never stores or logs it. The web app doesn't read `.env`;
the command-line scripts still do. Modes that need the LLM stop with a message when no key was sent; facts mode needs none.

**Storage.** Sessions and turns (with the full evidence, for redisplay) are in `data/app/sessions.sqlite`.

---

## 16. Change log

Newest first. Each entry: date, version, what changed, why, effect on evaluation (if measured).

### 2026-10-10 — v2 — Company detection, web app, "cashflow" spelling
- **Company detection** (§14): `question_filters.detect_ticker`, `fact_store.companies`. `query.py --ticker` is optional;
  `--no-detect` also turns off company detection. New `--filter detect` in both evaluations, with `company detected` /
  `company_detected` in the summary. `pipeline.structured_evidence` reports "no company" instead of failing when the
  ticker is None.
  - *Why:* the project owner asked whether the LLM could remove the need for `--ticker`. Rules first (deterministic,
    no tokens), the LLM only as a checked fallback.
  - **Measured** (the project owner's run, `evaluate_retrieval.py --filter detect`, hybrid, v1.1,
    `results/retrieval_20261010_210527.json`): evidence Hit@1 **0.967**, facts correct 0.967, company detected **1.0**.
    Compared row by row with the `auto` run `retrieval_20260930_123332`: no differences. The 3 misses are unchanged
    (RET_035 and RET_036 PepsiCo, RET_100 McDonald's).
- **Web app** (§15): `serve.py`, `start_app.bat` (double-click launcher), `edgar_rag/api.py`, `edgar_rag/chat.py`,
  `frontend/` (React + Vite + Tailwind). `pipeline.answer` split into `retrieve` + `compose_answer` (same results in all
  modes, checked in-process with a stubbed LLM). `generation.generate` / `get_client` take an optional `api_key`, and
  `answer_question` an optional `generate_fn`, so the app can use the key the user typed into the browser.
  New config: `APP_DB_PATH`, `FRONTEND_DIST_DIR`, `CHAT_*`, `CHARS_PER_TOKEN`.
  - *Why:* the project owner asked for a frontend, with each chat session's context kept under 25k tokens and
    compacted after that, and a Groq key that lives only in the browser tab.
  - Checked by Claude in the browser pane with a stubbed LLM and a throwaway sessions database; the real Groq path in
    the app was not run by Claude.
- **"cashflow" spelling:** `text_match.ABBREVIATIONS` maps "cashflow(s)" to "cash flow(s)". "operating cashflow" had
  matched only "operate" (OperatingIncomeLoss, rejected by coverage); it now resolves to
  `NetCashProvidedByUsedInOperatingActivities`. No benchmark question uses the spelling.
- **Found and not fixed** (§11): one company per question, silent narrowing (GM/Ford, EV / ads breakdowns), conversational
  wording. These motivated the next project (an agent harness with this pipeline as a tool), started separately.
- `requirements.txt` now pins the exact tested versions (chromadb 1.5.9 for the on-disk index).

### 2026-10-04 — v2 — LLM-written SQL for fact retrieval (`--llm-sql always|fallback`)
- New `edgar_rag/sql_retrieval.py` (design in §13).
  - `pipeline.resolve_operands` chooses rules, SQL, or rules then SQL; `operand_period` was split out of `resolve_operand`.
  - `retrieve` / `answer` take `generate`, `llm_planner` and `llm_sql`.
  - New `SQL_*` settings in config.
- New options:
  - `query.py`: `--llm-sql`, `--show-sql`. `--llm-planner` and `--llm-sql` now also run with `--retrieve-only`.
  - `evaluate_answers.py`: `--llm-sql`, with new per-row `fact_concepts` and `sql` fields and a `sql_calls` summary.
- *Why:* the project owner asked for query enhancement in which the LLM uses the XBRL rules and the schema to write the
  fact query. Values still come from the database and pass the same validation.
- **Fixes made after the first runs:**
  - INTC: the LLM selected two facts (Intel's loss and the NCI share), and the first row was taken. A result with
    several different values is now sent back for repair. The guide explains the NetIncomeLoss / ProfitLoss / NCI
    concepts, says "one reported fact, never parts", and notes that `section` is often NULL (Intel's facts have none).
  - The `-- role:` comment line had failed the SELECT-only check.
  - Replies without a labelled block are now accepted for a single role, and the raw reply is logged when
    parsing fails.
- **Rules path unchanged:** `facts` mode without `--llm-sql` on v1.1 gives 88/90 (answer set) and 87/90 (retrieval set),
  measured in-process by Claude. The answer-set misses are INTC ANS_074 (confident wrong NCI line) and CVX ANS_048 (unresolved).
- **Measured** (the project owner's runs, `--mode facts --llm-sql always`, v1.1, `openai/gpt-oss-20b` low):

  | Run | n | numeric / fact accuracy | LLM calls | Result file |
  |---|---|---|---|---|
  | `--limit 30` | 27 | 1.000 / 1.000 | 31 | `results/answers_20261004_191454.json` |
  | `--ids` ANS_048, 074, 091–095, 097–100 | 11 | 0.909 / 0.909 | 28 | `results/answers_20261004_214621.json` |

  - **Limit-30 run:** identical concepts to the rules on all 27. Of the 4 repairs, one was real (ANS_007: the first query
    returned no rows); 3 were "no labelled block", before the lenient parser.
  - **Ids run:**
    - INTC correct, CVX wrong (§13).
    - Calculations 9/9, but 8 of them only through the stated figures: they failed every call because both roles were in one block.
      That issue is open (§13); the parser fix doesn't cover it.

### 2026-09-29 — v2 — Evaluation on the re-indexed data; torch-free query encoder; three resolver fixes
- The project owner re-parsed and re-indexed (step 1 table slots + step 4 table headings + fact markers) and ran the
  evals on benchmark **v1.0** with `k = 10`. Retrieval:

  | Mode / filter | filing Hit@1 | ev Hit@1 | ev Hit@10 | ev MRR | facts correct | Result file |
  |---|---|---|---|---|---|---|
  | vector / ticker | 0.611 | 0.189 | 0.633 | 0.326 | — | `retrieval_20260929_105722` |
  | vector / ticker_year | 0.956 | 0.311 | 0.856 | 0.497 | — | `retrieval_20260929_105950` |
  | hybrid / ticker | 0.944 | 0.922 | 0.922 | 0.922 | 0.922 | `retrieval_20260927_195253` |
  | hybrid / ticker_year | 0.967 | 0.944 | 0.944 | 0.944 | 0.922 | `retrieval_20260929_110417` |
  | hybrid / auto (**v1.1**) | 0.978 | 0.967 | 0.967 | 0.967 | 0.967 | `retrieval_20260930_123332` |

  - The vector rows are the steps 1 + 4 result that was pending: under `ticker`, ev Hit@10 0.578 → 0.633 and MRR 0.308 → 0.326;
    under `ticker_year`, ev Hit@3 0.589 → 0.644 and MRR 0.487 → 0.497.
  - Hybrid lifts evidence Hit@1 from 0.19–0.31 to 0.92–0.97, because the chunk that shows the fact comes first.
- Answers (v1.0):
  - **facts mode:** 90 questions, numeric 0.944, fact accuracy 0.933, calculations 9/9 (`answers_20260929_110543`).
  - **hybrid `--judge`:** stopped at ANS_051 on the Groq daily budget. On 45 questions: numeric 0.956, judge 0.933,
    evidence_in_context 0.978 (`answers_20260929_114153`).
  - The unsupported-number check flagged 33/45 explanations, mostly dates (fixed below).
- **Fixes after those runs** (code only):
  - "consolidated" was a stopword, so KO picked NetIncomeLoss over ProfitLoss. Fixed with a "consolidated net income"
    synonym, and synonym phrases now count in `concept_score` for the phrase's first concept.
  - New `FACT_MIN_COVERAGE = 0.6`: a CVX half-match (MarketableSecurities = 0) is no longer "resolved"; it falls back to chunks.
  - The unsupported-number check:
    - skips dates, form names and citations;
    - compares to one unit of the written number's last digit (it had missed PFE's 8,062);
    - withholds a flagged explanation.
  - Scratch facts-mode regression: 167 → 169/180 with no regressions.
- New `edgar_rag/numpy_bert.py` (§5): Windows Smart App Control started blocking torch's DLLs, so query embedding falls
  back to a numpy encoder with identical vectors.

### 2026-09-27 — v2 — XBRL structured retrieval (new pipeline; branch `xbrl-structured-retrieval`)
- New:
  - extraction: `ixbrl.py` / `ixt.py` → SQLite `fact_store.py`;
  - fact markers in `parsing.py` → `chunk_facts` in `build_index.py`;
  - retrieval and answering: `planner.py`, `fact_retrieval.py`, `calculations.py`, `validation.py`, `pipeline.py`;
  - taxonomy: `taxonomy.py`, `download_xbrl.py`;
  - scripts: `extract_facts.py`, `fact_coverage.py`, `validate_facts.py`.
  - Design in §12.
- Changed:
  - `query.py` and both eval scripts gained `--mode hybrid|facts|vector` (default hybrid). `query.py` also gained
    `--no-llm`, `--llm-planner` and `--related`.
  - `evaluate_answers.py` gained `--no-llm`, `--llm-planner` and the fact metrics.
- *Why:* the v1 answer was capped by vector ranking (2026-09-24 failure analysis: MD&A prose outranks the statement table).
  The filings already carry every reported number as a typed XBRL fact, which can be looked up exactly.
- **Fact coverage** (`fact_coverage.py`, v1.0, `fact_coverage_20260927_164643`):
  - 89/90 golds exist as a fact in the gold filing (0.989). The exception is MCD franchised margins, an untagged printed total.
  - 0.889 exist as a fact with no dimensions. table_retrieval golds are mostly dimensional (0.364).
- Claude's scratch tests (6-company scratch index, not the full corpus):
  - facts mode 85/90 on the answer set and 84/90 on the retrieval set;
  - hybrid evidence Hit@1 0.19 → 1.0 on 21 questions;
  - chunks byte-identical to v1.

### 2026-09-30 — Benchmark v1.1 — every gold answer re-verified (evaluation data only, no pipeline change)
- New files `data/evaluation/sec_rag_{retrieval,answer}_eval_100_30_v1_1.json`, now the default in
  `config.RETRIEVAL_EVAL_PATH` / `ANSWER_EVAL_PATH`. The v1.0 files are unchanged and can still be used with `--dataset`.
  Same 200 records, ids, issuers and accessions. Each file has a top-level `changelog`.
- **How each gold was checked:**
  - 27 filings in `data/raw`: the matching inline XBRL fact in the gold filing (value, period, dimensions) **and**
    an independent check that a printed table row of the raw HTML shows the same number next to the same label.
  - GOOGL share counts: the cover-page sentence.
  - MCD franchised margins (not XBRL-tagged as a total): the printed MD&A row.
  - BAC, XOM, NKE (not in the corpus): read from the filings on sec.gov.
  - Calculations: recomputed from their operands, and every operand found in the filing.
  All 200 records pass.
- **Corrections** (20 answer + 18 retrieval records; `verification.status = "corrected"`, reason in `change_v1_1`):
  - **Wrong value:** Visa operating income ≈$24.3B → **$23,595M** (the $24.3B figure does not appear in the filing).
  - **Wrong period label:** LOW ×3, "fiscal 2025" / FY2025 → "fiscal 2024" / FY2024; values unchanged.
    The gold filing is Lowe's fiscal 2024, and Lowe's fiscal 2025 is a different 10-K. The `issuers` entry is also relabelled.
  - **Ambiguous question:** INTC net loss now says "including non-controlling interests". Gold unchanged at 19,233;
    the filing also shows 18,756 attributable to Intel.
  - **Rounded → exact figures:**
    - MSFT: operating cash flow 136,162, financing 51,699
    - CVX: operating cash flow 31,492, capex 16,448, cash + marketable securities 6,781
    - DIS: revenue 91,361, services 81,841
    - TSLA: operating cash flow 14,923
    - INTC: capex 23,944
    - Visa: revenue and net income text
  - **Calculation text** (numeric values were already right): NVDA 114.20%, MA 55.32%.
  - **Sections:** PFE asset write-offs are on the cash-flow statement; MSFT net income is in the Income Statements.
- Confirmed correct despite looking suspicious: MCD franchised margins 13,178 (the printed MD&A total; the tagged
  parts give 13,179), CVX $6.8B cash (marketable securities were $0), the three PEP prior-year values.
- *Why:* v1.0 had one wrong value, one mislabelled issuer and rounded golds that loosened evidence matching.
  All three distort the metrics we tune against.
- **Expected eval effect (not yet measured):**
  - Visa RET/ANS_050 becomes matchable.
  - LOW ×3 stop being filing misses under `ticker_year` and `auto`.
  - Evidence matching is stricter where only rounded text existed: an MD&A "$16.4 billion" no longer counts for CVX capex,
    though the statement row does.
  - v1.0 and v1.1 results are not directly comparable on about 9 questions.

### 2026-09-26 — v1.1 — Form/year detected from the question (step 3 of the improvement plan)
- New `edgar_rag/question_filters.py` (`detect_fiscal_year`, `detect_form`, `filters_from_question`), rules in §7.
  `query.py` uses it when `--form`/`--year` are missing, prints the filters it used, and has a new `--no-detect` option.
  New eval filter mode `auto` in `metrics.search_filters`, used by both eval scripts.
- *Why:* `ticker_year` uses benchmark labels a real user doesn't pass. `auto` measures what query.py actually does.
- **Detector check against the benchmark labels:** 96/100 match in both the retrieval and answer sets.
  The first draft picked the earliest of two fiscal years; changed to the latest, which fixed ANS_091 and ANS_094.
  The 4 remaining mismatches:
  - RET/ANS_011–012 (GOOGL, "outstanding on January 28, 2025"): detected 2025. The cover-page date comes after the FY2024 year end. Known limitation (§11).
  - RET/ANS_035–036 (PEP, "in 2023" / "in 2022"): detected 2023 / 2022. That is a sensible reading of the question.
    The benchmark's gold filing is the FY2024 10-K (which also reports those years), so the filing metric will count them as misses.
- **Retrieval eval** (same index as the baseline, k = 10, 90 questions). Result file: `results/retrieval_*.json` from 2026-09-26.

  | Filter | filing Hit@1 | ev Hit@1 | ev Hit@3 | ev Hit@5 | ev Hit@10 | ev MRR | table_retrieval ev Hit@1 / MRR |
  |---|---|---|---|---|---|---|---|
  | ticker | 0.600 | 0.200 | 0.344 | 0.489 | 0.578 | 0.308 | 0.118 / 0.194 |
  | **auto** | **0.911** | **0.278** | **0.544** | **0.644** | **0.811** | **0.442** | 0.118 / 0.355 |
  | ticker_year | 0.956 | 0.322 | 0.589 | 0.689 | 0.856 | 0.487 | 0.118 / 0.355 |

  auto trails ticker_year by exactly 4 questions on each evidence Hit@k, all from the detector mismatches above.
  Compared with ticker only, auto lifts evidence MRR from 0.308 to 0.442. fact_extraction (auto): ev Hit@1 0.315, Hit@10 0.808, MRR 0.463.

### 2026-09-26 — v1.1 — Table headings repeated in long-table chunks (step 4; needs a re-index)
- `chunking.split_into_pieces` now splits long tables with `split_table`, and every part starts with the table heading
  (`table_heading`: caption + header rows, capped at `TABLE_HEADING_MAX_CHARS`). Details in §4.
- **Check** (read-only, the 27 benchmark 10-Ks, current parsed text):
  - chunks 9,836 → 9,935 (+1.0%), none over 1,500 chars
  - bge tokens per chunk with header: median 277, p95 439; over the 512-token limit 1.6% (1.8% before). Most of these are long prose or number-dense rows, not repeated headings.
  - Example: the AAPL balance-sheet tail chunk now starts `Apple Inc. / CONSOLIDATED BALANCE SHEETS / (In millions, …) / September 28, 2024 | September 30, 2023`.
    Before, it started mid-table with no years or unit.
- Needs a re-parse (step 1 table fix) + a full re-index. Retrieval and answer evals are *pending*.

### 2026-09-26 — v1.1 — TOP_K 8 → 10 (step 2 of the improvement plan)
- `config.TOP_K = 10`. *Why:* both step-0 answer failures were retrieval misses (evidence not in the top 8).
  In the retrieval baseline, evidence Hit@10 is 0.856 vs Hit@5 0.689 (`ticker_year`), so ranks 9–10 still add evidence.
  Prompt cost: about 3.4K tokens on average (max 4.8K), up from 2.7K (max 3.8K), measured with the bge tokenizer on 30 questions.
- Retrieval eval impact: none. `evaluate_retrieval.py` already uses k = 10, so its numbers are unchanged. Answer eval: *pending*.

### 2026-09-26 — v1.1 — Answer baseline (step 0, no code change)
- `evaluate_answers.py --filter ticker_year --judge --limit 30`, `TOP_K = 8`, `openai/gpt-oss-20b` (reasoning low)
  for answers and judge, current index (old parser). 27 evaluated; ANS_022–024 skipped (BAC).
  Result file: `results/answers_20260925_090906.json`.

  | Subset | n | numeric_accuracy | judge_accuracy | evidence_in_context |
  |---|---|---|---|---|
  | all | 27 | 0.926 | 0.926 | 0.926 |
  | fact_extraction | 20 | 0.950 | 0.950 | 0.950 |
  | table_retrieval | 7 | 0.857 | 0.857 | 0.857 |

- **Failure split:** 2 retrieval failures, 0 generation failures. Every question whose evidence was in the context
  was answered correctly (25/25). The judge agreed with numeric scoring on all 27.
  - ANS_026 (WMT, net income attributable to Walmart FY2025, gold $19.436B): answered $20.2B, which matches
    consolidated net income including noncontrolling interest ($20,157M, confirmed in the cash-flow statement).
    It's the neighbouring line of the same table, not a neighbouring year. The gold line wasn't in the top 8.
  - ANS_015 (META, 2024 revenue from US & Canada, gold $63.207B): answered $59.73B "from the United States" and
    said Canada wasn't found. It's a different geographic breakdown, not a neighbouring year. The gold table wasn't in the top 8.
- **No neighbouring-year errors** in this sample. The first 30 questions contain no calculation questions (ANS_091–100),
  so those haven't been measured yet.
- One answer (WMT) used a non-standard citation mark `【2】` instead of `[2]`. Cosmetic.

### 2026-09-25 — v1.1 — Table empty slots (step 1 of the improvement plan; needs a re-parse)
- **Check** (read-only, 27 benchmark 10-Ks, 1,385 tables with ≥2 XBRL-tagged number columns, 13,154 rows with values).
  A row counts as misread when, after empty cells are dropped, some XBRL-tagged value reads under a
  column with a different period, whether the reader aligns values from the left or from the right. **241 rows**
  (1.8%) qualified.
  - A first, position-only heuristic flagged 1,347 rows. Hand review showed most were false positives,
    e.g. "Beginning balance" rows legitimately carry the prior period's date.
  - Real misreads are concentrated in:
    - segment tables with sub-columns, e.g. JNJ's `Innovative Medicine | MedTech | Total` per year: rows without a Total shift the next year left
    - equity statements (PEP, PFE, CSCO), which have component and share/amount columns with many blanks
    - debt tables with amount + rate pairs (ORCL, MSFT)
  - Main statements (income statement, balance sheet, cash flow) were not affected in the rows checked.
    The 16 benchmark gold rows flagged by the check read correctly in left-to-right order.
- **Fix:** `parsing.table_to_text` keeps an empty slot for each number column a row leaves blank
  (details in §3). New helpers: `is_value`, `row_cells`, `value_column_groups`.
  - Verified on the flagged examples:
    - JNJ now `14,036 | 13,345 | | 13,715 | ...`
    - PEP `| 9,578 | | 9,074 | | 8,910` under `Shares | Amount` pairs
    - PFE and CSCO equity rows are aligned
    - TSLA/AAPL main-statement rows are unchanged
  - Table text grows by +0.5% (1,483 of 31,446 rows changed).
  - Parsing 80 random filings gave 0 errors at 0.33 s each.
- **Not yet in the index.** It needs `parse_filings.py --overwrite` plus a re-index, which is planned together with
  step 4 (table-heading repetition) as a single re-index.

### 2026-09-25 — v1.1 — Evidence-matching fix + corrected baseline
- `metrics.is_close` compares magnitudes, so INTC's negative gold (−19.233B vs the filing's `(19,233)`) can match.
  `chunk_contains_value` widens its 0.1% tolerance to the gold's rounding precision (`rounding_tolerance`).
- *Why:* while checking step 1, RET_074 (INTC) turned out never to be matchable. RET_050 (Visa) is still unmatchable,
  because its gold looks wrong (§9.1).
- **Corrected baseline** (same index; k = 10, bge-small, 1500/200, 90 questions). This is the reference for later steps:

  | Filter | ev Hit@1 | ev Hit@3 | ev Hit@5 | ev Hit@10 | ev MRR | table_retrieval ev Hit@1 / MRR |
  |---|---|---|---|---|---|---|
  | ticker (before fix) | 0.200 | 0.333 | 0.478 | 0.578 | 0.306 | 0.118 / 0.194 |
  | ticker | 0.200 | 0.344 | 0.489 | 0.578 | 0.308 | 0.118 / 0.194 |
  | ticker_year (before fix) | 0.311 | 0.589 | 0.689 | 0.856 | 0.481 | 0.118 / 0.355 |
  | ticker_year | 0.322 | 0.589 | 0.689 | 0.856 | 0.487 | 0.118 / 0.355 |

  fact_extraction (ticker_year): ev Hit@1 0.370, Hit@10 0.863, MRR 0.518.

### 2026-09-25 — v1.1 — LLM switched from Gemini to Groq (`openai/gpt-oss-20b`)
- `generation.py` now calls Groq (`groq` SDK). Config: `ANSWER_MODEL`, `JUDGE_MODEL` (both `openai/gpt-oss-20b`),
  `REASONING_EFFORT = "low"`, `LLM_MAX_OUTPUT_TOKENS = 2048`, `TOKENS_PER_MINUTE = 7000`. Removed `GEMINI_MODEL` and
  `SECONDS_BETWEEN_CALLS`. `requirements.txt`: `google-genai` → `groq`. `.env`: `GROQ_API_KEY`.
- The throttle is now token-based: the Groq free tier limits tokens per minute (8K), not just requests.
- *Why:* the project owner moved to Groq. Low reasoning effort keeps more questions within the 200K tokens/day budget.
- Eval impact: no answer evaluation had been run with Gemini, so there is nothing to compare. The first Groq run
  is the answer baseline.

### 2026-09-24 — v1.0 — First full-index retrieval evaluation (baseline)
- No code change. Full index (all parsed 10-K + 10-Q filings); retrieval benchmark, `k = 10`,
  `bge-small-en-v1.5`, chunks 1500/200. 90 questions evaluated; 10 skipped (BAC, XOM, NKE not in corpus).

  | Filter | filing Hit@1 | filing Hit@10 | evidence Hit@1 | evidence Hit@3 | evidence Hit@5 | evidence Hit@10 | evidence MRR |
  |---|---|---|---|---|---|---|---|
  | ticker | 0.600 | 0.989 | 0.200 | 0.333 | 0.478 | 0.578 | 0.306 |
  | ticker_year | 0.956 | 0.967 | 0.311 | 0.589 | 0.689 | 0.856 | 0.481 |

  By type (ticker_year): fact_extraction evidence Hit@10 0.863 / MRR 0.511; table_retrieval
  evidence Hit@10 0.824 / MRR 0.355.
- **Failure analysis:**
  1. *Wrong filing (the main cause under `ticker`).* The company's other filings take up the top 10. The top-1
     chunk came from a 10-Q for 25/90 questions and from another year's 10-K for 11/90. Annual questions
     read like quarterly text ("net income … increased"), and the chunk header's year isn't enough to
     rank the right filing first. Adding form + fiscal year to the filter lifts evidence Hit@10
     from 0.578 to 0.856.
  2. *Right filing, wrong chunk (what remains under `ticker_year`).* Evidence Hit@1 is only 0.311.
     MD&A prose that discusses a metric outranks the financial statement table that states it.
     This is worst for table_retrieval (Hit@1 0.118).
  3. The 3 filing misses under `ticker_year` are LOW: the benchmark says FY2025, the filing says fiscal 2024 (§9.1).
- Implication for answers: `TOP_K = 8` chunks go to Gemini, and evidence is in the top 5 for 69%
  and the top 10 for 86% (`ticker_year`), so answer accuracy is capped by retrieval.

### 2026-09-24 — v1.0 — Colab GPU embedding path
- Added `build_index.py --export-chunks` / `--embeddings [PATH]` and `colab/embed_chunks.ipynb`.
  The same `bge-small` model runs on a free Colab T4 in fp16; the vectors are stored as float16
  and the ChromaDB index is built locally (see §5).
- *Why:* CPU embedding of the full corpus takes about 6 h. The GPU path should take minutes, and the model is unchanged.
- Eval impact: none expected, since it's the same model. The float16 storage round-trip was checked on 383 chunks and gave identical top-10.
  The GPU fp16 encode hasn't been compared with fp32 yet. Compare retrieval eval numbers once the full index is built.

### 2026-09-24 — v1.0 — Basic RAG retrieval (initial implementation)
- Parsing: BeautifulSoup/lxml, XBRL fiscal year/period, tables as pipe rows.
- Chunking: 1500/200 char paragraph-packing, contextual header per chunk.
- Embeddings: local `BAAI/bge-small-en-v1.5`, chosen over Gemini embeddings because of free-tier quota.
- Vector store: ChromaDB `PersistentClient` (on disk), cosine.
- Retrieval: dense top-k with optional ticker/form/fiscal_year filters.
- Generation: `gemini-3.1-flash-lite`, context-only prompt with citations and a `Final answer:` line.
- Evaluation: filing/evidence Hit@k + MRR; numeric accuracy, optional LLM judge, evidence-in-context.
- **Smoke test** (partial index: 5 companies' 10-Ks, 25 filings, 7,065 chunks; 21 retrieval questions
  had their filing indexed). These are **not** v1 results:

  | Filter | filing Hit@1 | evidence Hit@1 | evidence Hit@5 | evidence Hit@10 | evidence MRR |
  |---|---|---|---|---|---|
  | ticker | 0.905 | 0.190 | 0.667 | 0.762 | 0.400 |
  | ticker_year | 1.000 | 0.238 | 0.762 | 0.857 | 0.466 |

  Every gold value was found in 1–8 chunks of its filing, so evidence misses are real ranking
  misses (e.g. MD&A prose ranked above the financial statement tables), not metric errors.
- Full-index evaluation results: see the "First full-index retrieval evaluation" entry above.
