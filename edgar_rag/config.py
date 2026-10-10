"""Central settings for the pipeline. Change values here instead of inside scripts."""

from pathlib import Path

# ---------------------------------------------------------------- paths
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
RAW_DIR = DATA_DIR / "raw"                      # downloaded EDGAR HTML filings
MANIFEST_PATH = RAW_DIR / "manifest.jsonl"      # one JSON line per downloaded filing
PROCESSED_DIR = DATA_DIR / "processed"          # clean text written by parse_filings.py
INDEX_DIR = DATA_DIR / "index" / "chroma"       # persistent ChromaDB folder
EVAL_DIR = DATA_DIR / "evaluation"
RESULTS_DIR = PROJECT_ROOT / "results"          # evaluation outputs

# Files exchanged with the Colab GPU notebook (colab/embed_chunks.ipynb).
COLAB_DIR = DATA_DIR / "colab"
COLAB_CHUNKS_PATH = COLAB_DIR / "chunks.jsonl.gz"       # written locally, uploaded to Colab
COLAB_EMBEDDINGS_PATH = COLAB_DIR / "embeddings.npz"    # written by Colab, downloaded here

# Structured XBRL layer (extract_facts.py) and the optional taxonomy files (download_xbrl.py).
FACTS_DB_PATH = DATA_DIR / "facts" / "facts.sqlite"
XBRL_DIR = DATA_DIR / "xbrl"                    # <TICKER>/<FORM>/<ACCESSION>/ linkbases, FilingSummary, SEC instance

# Benchmark v1.1: the provided v1.0 files (*_verified.json, kept alongside) with every gold re-checked against its filing.
RETRIEVAL_EVAL_PATH = EVAL_DIR / "sec_rag_retrieval_eval_100_30_v1_1.json"
ANSWER_EVAL_PATH = EVAL_DIR / "sec_rag_answer_eval_100_30_v1_1.json"

# ---------------------------------------------------------------- chunking
CHUNK_SIZE = 1500      # max characters per chunk (fits the 512-token embedding limit)
CHUNK_OVERLAP = 200    # characters repeated between neighbouring chunks
TABLE_HEADING_MAX_CHARS = 400   # caption + column headers repeated in each chunk of a long table

# ---------------------------------------------------------------- embeddings (local, free)
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
# bge models retrieve better when the *query* (not the documents) gets this prefix.
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
EMBED_BATCH_SIZE = 16   # on CPU, 16 measured ~50% faster than 64 (less padding)

# ---------------------------------------------------------------- vector store
COLLECTION_NAME = "edgar_filings"

# ---------------------------------------------------------------- retrieval + generation
TOP_K = 10                              # chunks passed to the LLM as context (~3.4K prompt tokens)

# ---------------------------------------------------------------- structured (XBRL) retrieval
# A question is answered from an XBRL fact only when the best candidate's match score reaches
# this (0..1, token overlap between the question and the fact's labels); otherwise it's narrative.
FACT_MIN_SCORE = 0.5
# ... and when its description covers at least this share of the question's words. A fact covering half
# ("marketable securities" for "cash, cash equivalents and marketable securities") is only part of the answer.
FACT_MIN_COVERAGE = 0.6
# Two candidates with different values whose scores are this close are reported as ambiguous.
FACT_AMBIGUITY_MARGIN = 0.05
# Chunks sent to the LLM in hybrid mode: fact-linked chunks first, then vector hits up to TOP_K.
MAX_FACT_CHUNKS = 3

# ---------------------------------------------------------------- LLM-written SQL (--llm-sql, sql_retrieval.py)
SQL_MAX_ATTEMPTS = 3        # LLM calls per question: the first query, then repairs of failed roles
SQL_TIMEOUT_SECONDS = 5     # a query running longer is aborted (and reported back to the LLM)
SQL_MAX_ROWS = 50           # rows read from a query's result
SQL_HINTS_PER_ROLE = 12     # word-matched concepts listed in the prompt per role (~40 tokens each)

# ---------------------------------------------------------------- web app (serve.py, api.py, chat.py)
APP_DB_PATH = DATA_DIR / "app" / "sessions.sqlite"          # chat sessions and their turns
FRONTEND_DIST_DIR = PROJECT_ROOT / "frontend" / "dist"      # built by `npm run build` in frontend/
# A chat session's context (the history the LLM may see) is kept under this many tokens: beyond it the
# oldest turns are compacted into one-line digests (question -> final answer), then the oldest digests dropped.
CHAT_CONTEXT_MAX_TOKENS = 25_000
CHAT_KEEP_RECENT_TURNS = 4        # the latest turns are never compacted
# The newest part of that context sent with a follow-up rewrite. Groq's free tier allows 8K tokens/min,
# so one request can't carry the whole 25K; raise this on a paid tier.
CHAT_PROMPT_HISTORY_TOKENS = 2_500
CHARS_PER_TOKEN = 4               # token estimate for English text (no tokenizer for gpt-oss locally)

# ---------------------------------------------------------------- SEC downloads (download_xbrl.py)
SEC_USER_AGENT_ENV = "SEC_USER_AGENT"   # e.g. "Your Name your.email@example.com" (SEC fair-access rule)
SEC_REQUESTS_PER_SECOND = 5             # the SEC allows 10; stay well under

# ---------------------------------------------------------------- LLM (Groq free tier)
# Free tier per model: 30 requests/min, 8K tokens/min, 200K tokens/day. Answer and judge
# use the same model here, so they share one daily token budget.
ANSWER_MODEL = "openai/gpt-oss-20b"     # answers questions from retrieved chunks
JUDGE_MODEL = "openai/gpt-oss-20b"      # grades answers in evaluate_answers.py --judge
REASONING_EFFORT = "low"                # low / medium / high; reasoning tokens count against the limits
LLM_MAX_OUTPUT_TOKENS = 2048            # cap on reasoning + answer tokens per call
TOKENS_PER_MINUTE = 7000                # throttle target, kept just under the 8K/min limit
MAX_RETRIES = 5                         # retries on rate-limit / server errors
