"""Split filing text into overlapping chunks and add a short context header to each.

Splitting order: paragraphs (blank lines) -> lines -> hard character cut.
Paragraphs are packed together until CHUNK_SIZE is reached, so a small table
usually stays in one chunk.

A table too long for one chunk is split by rows, and every part starts with the table's
heading: its caption (the short paragraph just above it, e.g. "CONSOLIDATED BALANCE SHEETS /
(In millions)") and its column-header rows (e.g. "2024 | 2023"). So a chunk from the middle
of a table still says which year each column is and what unit the numbers are in.

The text may contain invisible fact markers (see parsing.py). Sizes are measured without them,
and split_markers() turns a finished chunk into (plain text, fact links).
"""

from edgar_rag.config import CHUNK_OVERLAP, CHUNK_SIZE, TABLE_HEADING_MAX_CHARS
from edgar_rag.parsing import MARKER_RE, find_markers, is_value, plain_text, strip_markers


def size(text):
    """Visible length (fact markers don't count)."""
    return len(strip_markers(text))


def hard_cut(text, limit):
    """Split text into parts of `limit` visible characters; markers are not counted and never split."""
    parts = []
    while size(text) > limit:
        count = i = 0
        while i < len(text) and count < limit:
            marker = MARKER_RE.match(text, i)
            if marker:
                i = marker.end()
                continue
            i += 1
            count += 1
        parts.append(text[:i])
        text = text[i:]
    parts.append(text)
    return parts


def is_table(paragraph):
    """Tables come out of parsing.py as paragraphs whose lines are mostly 'cell | cell'."""
    lines = paragraph.split("\n")
    return len(lines) > 1 and sum(" | " in line for line in lines) >= len(lines) / 2


def table_heading(lines, caption):
    """Caption lines + the table's header rows (the rows before the first row with a number)."""
    header_rows = []
    for line in lines:
        if any(is_value(cell) for cell in line.split(" | ")):
            break
        header_rows.append(line)
    else:
        header_rows = lines[:1]    # a table with no numbers: repeat just its first row
    # Section labels just above the first number ("ASSETS:", "Net sales:") belong to that part only.
    while header_rows and " | " not in header_rows[-1]:
        header_rows.pop()
    heading = (caption.split("\n") if caption else []) + header_rows
    # Too long: drop lines from the top, keeping the unit line and column headers nearest the numbers.
    while heading and size("\n".join(heading)) > TABLE_HEADING_MAX_CHARS:
        heading.pop(0)
    return "\n".join(heading)


def split_table(table, caption, max_chars):
    """Split a long table into parts of up to max_chars, each starting with the table heading."""
    heading = table_heading(table.split("\n"), caption)
    room = max_chars - max(size(heading), size(caption)) - 1
    rows = []
    for line in table.split("\n"):
        rows.extend(hard_cut(line, room) if line else [])      # hard-cut very long rows

    # The first part keeps the caption; its own first rows are the header rows.
    parts, current, rows_in_part = [], [caption] if caption else [], 0
    for row in rows:
        if rows_in_part and size("\n".join(current + [row])) > max_chars:
            parts.append("\n".join(current))
            current, rows_in_part = [heading] if heading else [], 0
        current.append(row)
        rows_in_part += 1
    parts.append("\n".join(current))
    return parts


def split_into_pieces(text, max_chars):
    """Break text into pieces no longer than max_chars, preferring natural boundaries."""
    pieces = []
    paragraphs = text.split("\n\n")
    for i, paragraph in enumerate(paragraphs):
        if size(paragraph) <= max_chars:
            pieces.append(paragraph)
            continue
        if is_table(paragraph):
            previous = paragraphs[i - 1] if i else ""
            caption = previous if size(previous) <= TABLE_HEADING_MAX_CHARS and not is_table(previous) else ""
            if caption and pieces and pieces[-1] == caption:
                pieces.pop()               # the caption moves into the table's first part
            pieces.extend(split_table(paragraph, caption, max_chars))
            continue
        for line in paragraph.split("\n"):
            pieces.extend(hard_cut(line, max_chars))   # a very long line is hard cut
    return [p for p in pieces if strip_markers(p).strip()]


def chunk_text(text, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """Pack pieces into chunks of up to chunk_size chars.

    Each new chunk starts with the last pieces of the previous chunk (up to
    `overlap` chars) so facts sitting on a boundary appear in both chunks.
    """
    chunks, current = [], []

    for piece in split_into_pieces(text, chunk_size):
        if current and size("\n".join(current + [piece])) > chunk_size:
            chunks.append("\n".join(current))
            # Carry trailing pieces into the next chunk as overlap.
            carried = []
            for previous in reversed(current):
                if size("\n".join([previous] + carried)) > overlap:
                    break
                carried.insert(0, previous)
            # Drop the overlap if it would push the new chunk over the size limit.
            current = carried if size("\n".join(carried + [piece])) <= chunk_size else []
        current.append(piece)

    if current:
        chunks.append("\n".join(current))
    return chunks


def split_markers(chunks):
    """Turn marked chunks into (plain_texts, links).

    links is a list of (chunk_index, n, kind):
      'value'       the chunk shows numeric fact n
      'text_start'  first chunk of a non-numeric fact n (or of one of its continuations)
      'text_end'    last chunk of that part; the chunks in between belong to it too
    Overlap repeats markers in the next chunk, so a start/end seen again while already
    open/closed is ignored.
    """
    texts, links, open_parts = [], [], {}
    for index, chunk in enumerate(chunks):
        texts.append(plain_text(chunk))
        seen_values = set()
        for kind, n in find_markers(chunk):
            if kind == "value" and n not in seen_values:
                seen_values.add(n)
                links.append((index, n, "value"))
            elif kind == "start" and n not in open_parts:
                open_parts[n] = index
                links.append((index, n, "text_start"))
            elif kind == "end" and n in open_parts:
                del open_parts[n]
                links.append((index, n, "text_end"))
    for n, start in open_parts.items():       # an end marker lost to a hard cut: close at the last chunk
        links.append((len(chunks) - 1, n, "text_end"))
    return texts, links


def chunk_header(meta):
    """One line that tells the embedder (and the LLM) where a chunk comes from."""
    # e.g. "[Apple Inc. (AAPL) | 10-K | fiscal year 2024 | period ending 2024-09-28]"
    #      "[Apple Inc. (AAPL) | 10-Q | fiscal year 2025 Q2 | period ending 2025-03-29]"
    period = f"fiscal year {meta['fiscal_year']}" if meta.get("fiscal_year") else "fiscal year unknown"
    if meta.get("fiscal_period", "").startswith("Q"):
        period += f" {meta['fiscal_period']}"
    return f"[{meta['company_name']} ({meta['ticker']}) | {meta['form']} | {period} | period ending {meta['report_date']}]"
