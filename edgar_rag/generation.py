"""LLM calls through Groq: answering questions from retrieved chunks, and grading answers (LLM judge).

The command-line scripts read GROQ_API_KEY from the environment or a .env file at the project root.
The web app passes the key the user typed into the browser instead (generate(..., api_key=...)); it is
used for that request only and never stored by the server.
"""

import time
from functools import lru_cache

import groq
from dotenv import load_dotenv

from edgar_rag.config import (ANSWER_MODEL, JUDGE_MODEL, LLM_MAX_OUTPUT_TOKENS, MAX_RETRIES,
                              REASONING_EFFORT, TOKENS_PER_MINUTE)

ANSWER_PROMPT = """You are a financial analyst answering questions about SEC filings (10-K and 10-Q).
Use ONLY the context below. Each context block starts with a header in square brackets
naming the company, form, fiscal year and period end date.

Rules:
- Take numbers exactly as written in the context. Tables usually state their unit
  (e.g. "in millions"); always include the unit in your answer.
- Make sure the company and fiscal year of the numbers you use match the question.
- If the question needs a calculation, show the formula and the result rounded to 2 decimals.
- Cite the context blocks you used, like [1] or [2][3].
- If the context does not contain the answer, say "Not found in the provided filings."
- Finish with one last line in this exact format:
  Final answer: <value with unit, e.g. $391,035 million, 5,833 million shares, or 2.02%>

Context:
{context}

Question: {question}
"""

JUDGE_PROMPT = """You are grading an answer to a question about an SEC filing.

Question: {question}
Gold answer: {gold_answer}
Candidate answer: {answer}

The candidate is CORRECT if its final value matches the gold answer, allowing for
rounding and unit conversions (e.g. $391,035 million = $391.035 billion; 2.02% = 2.0199%).
It is INCORRECT if the value differs, the answer refuses, or it gives several conflicting values.

Reply with exactly one word on the first line, CORRECT or INCORRECT, then one short sentence explaining why.
"""

_next_call_time = 0.0  # earliest time the next call may start (token-based throttle)


@lru_cache(maxsize=8)
def get_client(api_key=None):
    """A Groq client for this key; None = GROQ_API_KEY from the environment / .env (command-line scripts)."""
    if api_key is None:
        load_dotenv()                  # reads GROQ_API_KEY from .env if present
    return groq.Groq(api_key=api_key, max_retries=0)    # retries are handled in generate() below


def generate(prompt, model=ANSWER_MODEL, api_key=None):
    """Call a Groq chat model with a token-based throttle and retries for rate-limit/server errors.

    The free tier limits tokens per minute (prompt + reasoning + answer), so after each call we
    wait long enough for the tokens it used to fit under TOKENS_PER_MINUTE.
    """
    global _next_call_time
    for attempt in range(MAX_RETRIES):
        wait = _next_call_time - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            response = get_client(api_key).chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
                reasoning_effort=REASONING_EFFORT,
                max_completion_tokens=LLM_MAX_OUTPUT_TOKENS,
            )
        except (groq.RateLimitError, groq.InternalServerError, groq.APIConnectionError) as error:
            if attempt == MAX_RETRIES - 1:
                raise
            backoff = 10 * 2 ** attempt
            print(f"  Groq error ({type(error).__name__}); retrying in {backoff}s ...")
            time.sleep(backoff)
            continue
        _next_call_time = time.time() + 60 * response.usage.total_tokens / TOKENS_PER_MINUTE
        return response.choices[0].message.content or ""
    return ""


def build_context(hits):
    """Number the retrieved chunks so the model can cite them as [1], [2], ..."""
    return "\n\n".join(f"[{i}] {hit['text']}" for i, hit in enumerate(hits, start=1))


def answer_question(question, hits, generate_fn=generate):
    prompt = ANSWER_PROMPT.format(context=build_context(hits), question=question)
    return generate_fn(prompt, model=ANSWER_MODEL)


def judge_answer(question, gold_answer, answer):
    """Return (is_correct, explanation) from the LLM judge."""
    reply = generate(JUDGE_PROMPT.format(question=question, gold_answer=gold_answer, answer=answer),
                     model=JUDGE_MODEL).strip()
    first_line = reply.split("\n", 1)[0].upper()
    return first_line.startswith("CORRECT"), reply
