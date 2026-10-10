"""Chat sessions for the web app: stored turns, follow-up questions and the session context limit.

A session is a list of turns (question -> answer). For the LLM, a session's *context* is its history as text:
  - recent turns in full ("Q: ... A: ..."),
  - older turns compacted into one-line digests ("Q3: <question> -> <final answer> [AAPL 10-K FY2024]").
The context is kept under CHAT_CONTEXT_MAX_TOKENS: when a new turn pushes it over, the oldest full turns
(except the last CHAT_KEEP_RECENT_TURNS) are compacted, and if that is not enough the oldest digests are
dropped. Compaction is deterministic (no LLM summary), so a digest never changes a number.
The UI still shows every turn; compaction only changes what the LLM may see.

Follow-ups: rewrite_question asks the LLM to make the latest question self-contained using the newest
CHAT_PROMPT_HISTORY_TOKENS of the context ("what about 2023?" -> "What was Apple's net income in fiscal 2023?").
A rewrite that drops a number the user wrote is rejected and the original question is used.
"""

import json
import re
import sqlite3
import uuid
from datetime import datetime

from edgar_rag.config import (APP_DB_PATH, CHARS_PER_TOKEN, CHAT_CONTEXT_MAX_TOKENS, CHAT_KEEP_RECENT_TURNS,
                              CHAT_PROMPT_HISTORY_TOKENS)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS turns (
    session_id TEXT, n INTEGER, created_at TEXT, question TEXT, standalone TEXT, answer TEXT, final_answer TEXT,
    ticker TEXT, form TEXT, fiscal_year INTEGER, payload TEXT,
    context TEXT DEFAULT 'full',     -- full / digest / dropped: how the turn appears in the LLM context
    PRIMARY KEY (session_id, n));
"""

REWRITE_PROMPT = """Rewrite the user's latest question about SEC filings so it can be understood without the conversation.
- If it refers to earlier turns (it, that, the same company, last year, the prior quarter, "what about ..."),
  fill in the company name, metric and period from the conversation.
- If it is already self-contained, return it unchanged.
- Keep every number, name and period the user wrote. Do not answer it.
Reply with the rewritten question only.

Conversation (oldest first):
{history}

Latest question: {question}"""

NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")     # "2024", "383.285", "1,234"; not a trailing full stop


def now():
    return datetime.now().isoformat(timespec="seconds")


def connect(path=APP_DB_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def estimate_tokens(text):
    return len(text or "") // CHARS_PER_TOKEN + 1


# ---------------------------------------------------------------- sessions
def create_session(conn, title="New chat"):
    session_id = uuid.uuid4().hex[:12]
    conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (session_id, title, now(), now()))
    conn.commit()
    return session_id


def list_sessions(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC")]


def get_session(conn, session_id):
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def delete_session(conn, session_id):
    conn.execute("DELETE FROM turns WHERE session_id = ?", (session_id,))
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    conn.commit()


def get_turns(conn, session_id):
    turns = []
    for row in conn.execute("SELECT * FROM turns WHERE session_id = ? ORDER BY n", (session_id,)):
        turn = dict(row)
        turn["payload"] = json.loads(turn["payload"] or "{}")
        turns.append(turn)
    return turns


def add_turn(conn, session_id, question, standalone, result, filters, payload):
    """Store a finished turn, retitle a new session, then compact the context if it is over the limit."""
    n = conn.execute("SELECT COALESCE(MAX(n), 0) + 1 FROM turns WHERE session_id = ?", (session_id,)).fetchone()[0]
    conn.execute("INSERT INTO turns (session_id, n, created_at, question, standalone, answer, final_answer, ticker, "
                 "form, fiscal_year, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (session_id, n, now(), question, standalone, result["answer"], result["final_answer"],
                  filters.get("ticker"), filters.get("form"), filters.get("fiscal_year"),
                  json.dumps(payload, default=str)))
    if n == 1:
        conn.execute("UPDATE sessions SET title = ? WHERE id = ?", (question[:80], session_id))
    conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now(), session_id))
    compact(conn, session_id)
    conn.commit()
    return n


def last_filters(conn, session_id):
    """Company / form / year of the session's latest turn that had a company."""
    row = conn.execute("SELECT ticker, form, fiscal_year FROM turns WHERE session_id = ? AND ticker IS NOT NULL "
                       "ORDER BY n DESC LIMIT 1", (session_id,)).fetchone()
    return dict(row) if row else {}


# ---------------------------------------------------------------- context and compaction
def turn_text(turn):
    question = turn["standalone"] or turn["question"]
    if turn["context"] == "digest":
        tag = " ".join(str(v) for v in (turn["ticker"], turn["form"],
                                        f"FY{turn['fiscal_year']}" if turn["fiscal_year"] else None) if v)
        outcome = turn["final_answer"] or (turn["answer"] or "").strip().split("\n")[-1][:200]
        return f"Q{turn['n']}: {question} -> {outcome}" + (f" [{tag}]" if tag else "")
    return f"Q{turn['n']}: {question}\nA{turn['n']}: {(turn['answer'] or '').strip()}"


def context_turns(conn, session_id):
    return [dict(r) for r in conn.execute("SELECT n, question, standalone, answer, final_answer, ticker, form, "
                                          "fiscal_year, context FROM turns WHERE session_id = ? AND context != "
                                          "'dropped' ORDER BY n", (session_id,))]


def context_usage(conn, session_id):
    turns = context_turns(conn, session_id)
    return {"tokens": sum(estimate_tokens(turn_text(t)) for t in turns), "max_tokens": CHAT_CONTEXT_MAX_TOKENS,
            "full_turns": sum(t["context"] == "full" for t in turns),
            "digest_turns": sum(t["context"] == "digest" for t in turns),
            "dropped_turns": conn.execute("SELECT COUNT(*) FROM turns WHERE session_id = ? AND context = 'dropped'",
                                          (session_id,)).fetchone()[0]}


def compact(conn, session_id, max_tokens=CHAT_CONTEXT_MAX_TOKENS, keep_recent=CHAT_KEEP_RECENT_TURNS):
    """Bring the session's context under max_tokens: oldest full turns -> digests, then drop oldest digests."""
    turns = context_turns(conn, session_id)
    total = sum(estimate_tokens(turn_text(t)) for t in turns)
    for turn in turns[:-keep_recent] if keep_recent else turns:
        if total <= max_tokens:
            break
        if turn["context"] == "full":
            before = estimate_tokens(turn_text(turn))
            turn["context"] = "digest"
            total += estimate_tokens(turn_text(turn)) - before
            conn.execute("UPDATE turns SET context = 'digest' WHERE session_id = ? AND n = ?", (session_id, turn["n"]))
    for turn in turns[:-keep_recent] if keep_recent else turns:
        if total <= max_tokens:
            break
        total -= estimate_tokens(turn_text(turn))
        conn.execute("UPDATE turns SET context = 'dropped' WHERE session_id = ? AND n = ?", (session_id, turn["n"]))


def history_text(conn, session_id, max_tokens=CHAT_PROMPT_HISTORY_TOKENS):
    """The newest part of the session's context that fits in max_tokens, oldest first."""
    lines, used = [], 0
    for turn in reversed(context_turns(conn, session_id)):
        text = turn_text(turn)
        if used + estimate_tokens(text) > max_tokens:
            break
        lines.append(text)
        used += estimate_tokens(text)
    return "\n".join(reversed(lines))


# ---------------------------------------------------------------- follow-up questions
def rewrite_question(question, history, generate):
    """(standalone question, rewritten?). Falls back to the question itself when the rewrite looks wrong."""
    if not history:
        return question, False
    reply = generate(REWRITE_PROMPT.format(history=history, question=question)).strip().strip('"').strip()
    if not reply or len(reply) > 4 * len(question) + 200:
        return question, False
    # Every number the user wrote must survive (a year, a stated amount).
    if not set(NUMBER_RE.findall(question)) <= set(NUMBER_RE.findall(reply)):
        return question, False
    return reply, reply != question
