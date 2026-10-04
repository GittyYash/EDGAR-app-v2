"""Turn an EDGAR inline-XBRL HTML filing into clean plain text.

Main ideas:
  * Hidden XBRL header blocks are removed (they are machine data, not prose).
  * Each table row becomes one line with cells joined by " | ", so a label and
    its numbers stay together, e.g. "Total net sales | $391,035 | 2% | $383,285".
    Empty cells in number columns are kept as empty slots so values stay in their column.
  * Block elements (div, p, li, ...) become line breaks; blank-line runs are collapsed.
  * Every XBRL fact gets an invisible marker in the text, so chunks can later be linked to the
    facts they contain (fact <-> chunk cross-links). Markers use private-use characters and carry
    the fact's document-order number `n`, the same number edgar_rag/ixbrl.py gives it:
        \\ue000<n>\\ue001   before a numeric fact's value
        \\ue002<n>\\ue001   where a non-numeric fact (or one of its continuations) starts
        \\ue003<n>\\ue001   where it ends
    build_index.py removes the markers before embedding, so the indexed text is unchanged.
"""

import re
import warnings
from collections import Counter

from bs4 import BeautifulSoup, NavigableString, XMLParsedAsHTMLWarning

# Filings are XHTML; the lenient HTML parser handles them fine, so silence the warning.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

BLOCK_TAGS = ["div", "p", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"]
VALUE_RE = re.compile(r"^[($\s]*-?[\d,]*\d(\.\d+)?[\s)%]*$")

VALUE_MARK, START_MARK, END_MARK, MARK_CLOSE = "", "", "", ""
MARKER_RE = re.compile(r"([])(\d+)")
# Also removes pieces of a marker cut in two by a hard chunk split.
ANY_MARKER_RE = re.compile(r"[]\d*?|\d*")


def strip_markers(text):
    return ANY_MARKER_RE.sub("", text)


def plain_text(text):
    """Text without markers. A marker between two spaces would leave a double space, which
    clean_text() never produces for unmarked text, so runs of spaces become one."""
    return re.sub(r"[ \t]{2,}", " ", strip_markers(text))


def find_markers(text):
    """[(kind, n)] in text order, kind is 'value', 'start' or 'end'."""
    kinds = {VALUE_MARK: "value", START_MARK: "start", END_MARK: "end"}
    return [(kinds[mark], int(n)) for mark, n in MARKER_RE.findall(text)]


def attach_marker(tag, marker, at_end=False):
    """Glue a marker onto the first (or last) text inside tag, so no extra spaces appear around it."""
    nodes = reversed(list(tag.descendants)) if at_end else tag.descendants
    # The first/last non-blank text (comments skipped), so line-end whitespace stays where it was.
    node = next((n for n in nodes if type(n) is NavigableString and n.strip()), None)
    if node is None:
        tag.append(NavigableString(marker))
    else:
        node.replace_with(NavigableString(node + marker if at_end else marker + node))


def add_fact_markers(soup):
    """Insert markers for every visible ix fact. Returns the number of ix facts in the document
    (hidden ones included), which must match the fact count of edgar_rag/ixbrl.py."""
    facts = soup.find_all(["ix:nonfraction", "ix:nonnumeric"])
    continuations = {c.get("id"): c for c in soup.find_all("ix:continuation")}
    for n, tag in enumerate(facts):
        if tag.find_parent("ix:header"):
            continue
        if tag.name == "ix:nonfraction":
            attach_marker(tag, f"{VALUE_MARK}{n}{MARK_CLOSE}")
            continue
        parts, seen, next_id = [tag], set(), tag.get("continuedat")
        while next_id and next_id in continuations and next_id not in seen:
            seen.add(next_id)
            parts.append(continuations[next_id])
            next_id = continuations[next_id].get("continuedat")
        for part in parts:
            attach_marker(part, f"{START_MARK}{n}{MARK_CLOSE}")
            attach_marker(part, f"{END_MARK}{n}{MARK_CLOSE}", at_end=True)
    return len(facts)


def read_fiscal_info(soup):
    """Read fiscal year / period ("FY", "Q1", ...) from the filing's XBRL cover tags."""
    def dei_value(name):
        tag = soup.find("ix:nonnumeric", attrs={"name": name})
        return tag.get_text(strip=True) if tag else ""

    year = dei_value("dei:DocumentFiscalYearFocus")
    period = dei_value("dei:DocumentFiscalPeriodFocus")
    return (int(year) if year.isdigit() else None), period


def is_value(text):
    """A table number such as '391,035', '$ 1.5', '(37)', '(3' or '12.5 %' (bare years excluded)."""
    text = strip_markers(text)
    if not VALUE_RE.match(text):
        return False
    digits = re.sub(r"\D", "", text)
    return not (len(digits) == 4 and "," not in text and 1990 <= int(digits) <= 2039)


def row_cells(row):
    """[(first_column, last_column, text)] for a table row, using grid columns (colspan-aware).
    A cell's number sits at its last column, because numbers are right-aligned."""
    cells, column = [], 0
    for cell in row.find_all(["td", "th"]):
        span = cell.get("colspan", "1")
        span = int(span) if str(span).isdigit() else 1
        cells.append((column, column + span - 1, cell.get_text(" ", strip=True)))
        column += span
    return cells


def value_column_groups(rows):
    """Find the table's number columns as groups of grid columns.

    A grid column is a value column if at least two rows have a number there. The same logical
    column is sometimes anchored one or two grid columns apart (e.g. rows with and without a
    separate "$" cell), so neighbouring value columns that no row fills together form one group.
    """
    value_counts = Counter(last for cells in rows for _, last, text in cells if is_value(text))
    filled = [{last for _, last, text in cells if strip_markers(text)} for cells in rows]
    groups = []
    for column in sorted(c for c, count in value_counts.items() if count >= 2):
        last = groups[-1] if groups else None
        if last and column - last[-1] <= 2 and not any(column in f and f & set(last) for f in filled):
            last.append(column)
        else:
            groups.append([column])
    return groups


def table_to_text(table):
    """Convert an HTML table into lines of 'cell | cell | cell'.

    Empty cells are dropped, except in number columns: a row that has numbers keeps one empty
    slot for each number column it leaves blank, so a missing value can't shift later values
    into the wrong column. E.g. a segment table row with no "Total" reads
    "Cost of products sold | 14,036 | 13,345 | | 13,715 | ..." instead of losing the gap.
    """
    rows = [row_cells(row) for row in table.find_all("tr")]
    groups = value_column_groups(rows)
    value_columns = {column for group in groups for column in group}

    lines = []
    for cells in rows:
        filled = {last for _, last, text in cells if strip_markers(text)}
        has_value = bool(filled & value_columns)
        parts, loose_markers = [], ""
        for first, last, text in cells:
            if strip_markers(text):
                parts.append(text)
                continue
            loose_markers += text          # a cell holding only fact markers: keep them, not the cell
            if has_value:
                # One empty slot per number column this blank cell covers (a single blank cell
                # can span several columns). Headings and header rows get no slots.
                for group in groups:
                    if first <= group[-1] <= last and not filled & set(group):
                        parts.append("")
        if not any(strip_markers(part) for part in parts):
            if loose_markers.strip():
                lines.append(loose_markers.strip())
            continue
        line = " | ".join(parts) + loose_markers.strip()
        # Glue currency signs, percent signs and closing brackets back onto their numbers.
        line = line.replace("$ | ", "$").replace(" | %", "%").replace(" | )", ")")
        lines.append(line)
    return "\n".join(lines)


MARKER_RUN_AT_END_RE = re.compile(r"\s+((?:[]\d+)+)$")


def clean_text(text):
    text = text.replace("\xa0", " ").replace("​", "")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        # Keep fact markers from changing the visible text: no space before a marker at a line end,
        # and a line holding only markers joins the previous line instead of adding a line.
        line = MARKER_RUN_AT_END_RE.sub(r"\1", line)
        if line and not strip_markers(line).strip():
            previous = next((i for i in range(len(lines) - 1, -1, -1) if lines[i]), None)
            if previous is not None:
                lines[previous] += line
                continue
        lines.append(line)
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_filing(html):
    """Return (text, fiscal_year, fiscal_period, ix_fact_count) for one filing's HTML.
    The text contains fact markers (see the module docstring); use strip_markers() for plain text."""
    soup = BeautifulSoup(html, "lxml")
    fiscal_year, fiscal_period = read_fiscal_info(soup)
    ix_fact_count = add_fact_markers(soup)

    # Remove non-visible content: scripts, styles and the hidden XBRL header.
    for tag in soup.find_all(["script", "style", "ix:header"]):
        tag.decompose()
    for tag in soup.find_all(style=re.compile(r"display:\s*none")):
        tag.decompose()

    # Replace every table with its pipe-separated text version.
    # Nested tables are skipped here; their rows are already included in the outer table.
    for table in soup.find_all("table"):
        if table.find_parent("table"):
            continue
        table.replace_with("\n\n" + table_to_text(table) + "\n\n")

    # Make block elements end with a line break so paragraphs don't run together.
    for tag in soup.find_all(BLOCK_TAGS):
        tag.append("\n")

    body = soup.body or soup
    return clean_text(body.get_text()), fiscal_year, fiscal_period, ix_fact_count
