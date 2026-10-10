"""SQLite store for the normalized filing model (data/facts/facts.sqlite).

One database holds every layer, keyed by accession (dash-free):
  filings        one row per filing, with its dei cover data (period end, fiscal year focus, ...)
  contexts       entity + period + dims_key ('' = no dimensions) ; context_dims holds each axis/member
  units          normalized measures, e.g. 'iso4217:USD', 'iso4217:USD/xbrli:shares'
  facts          one row per ix element (an occurrence); semantic_key groups occurrences of the same fact
  footnotes, fact_footnotes
  chunk_facts    which index chunks contain which fact (written by build_index.py)
  concepts, labels, roles, relationships   the taxonomy layer (from downloaded linkbases, if any)

Numeric values are stored twice: `value` as exact decimal text and `value_num` as a float for sorting.
Long non-numeric values (text blocks) are stored zlib-compressed in `text_zlib`; `value` keeps a preview.
"""

import json
import sqlite3
import zlib
from datetime import datetime

from edgar_rag.config import FACTS_DB_PATH

PREVIEW_CHARS = 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS filings (
    accession TEXT PRIMARY KEY, ticker TEXT, cik TEXT, company_name TEXT, form TEXT, filing_date TEXT,
    report_date TEXT, document_type TEXT, period_end_date TEXT, fiscal_year_focus INTEGER,
    fiscal_period_focus TEXT, fiscal_year_end TEXT, amendment_flag TEXT, n_facts INTEGER,
    n_unresolved INTEGER, parser_version TEXT, extracted_at TEXT, taxonomy_loaded INTEGER DEFAULT 0,
    source_path TEXT, source_url TEXT);
CREATE TABLE IF NOT EXISTS contexts (
    accession TEXT, context_id TEXT, entity_scheme TEXT, entity_id TEXT, period_type TEXT,
    start_date TEXT, end_date TEXT, duration_days INTEGER, dims_key TEXT, parse_status TEXT, reason TEXT,
    PRIMARY KEY (accession, context_id));
CREATE TABLE IF NOT EXISTS context_dims (
    accession TEXT, context_id TEXT, axis TEXT, member TEXT, dim_type TEXT, typed_value TEXT);
CREATE TABLE IF NOT EXISTS units (
    accession TEXT, unit_id TEXT, measure TEXT, parse_status TEXT, reason TEXT, PRIMARY KEY (accession, unit_id));
CREATE TABLE IF NOT EXISTS facts (
    accession TEXT, n INTEGER, element_id TEXT, kind TEXT, concept TEXT, concept_ns TEXT, context_id TEXT,
    unit_id TEXT, value TEXT, value_num REAL, text_zlib BLOB, display_text TEXT, decimals TEXT, scale TEXT,
    sign TEXT, format TEXT, format_ns TEXT, escaped INTEGER, is_nil INTEGER, lang TEXT, hidden INTEGER, parent_n INTEGER,
    continuation_ids TEXT, section TEXT, table_n INTEGER, row_n INTEGER, col_n INTEGER, row_label TEXT,
    row_group TEXT, dom_path TEXT, visible_path TEXT, semantic_key TEXT, duplicate_status TEXT,
    is_canonical INTEGER, parse_status TEXT, reason TEXT, PRIMARY KEY (accession, n));
CREATE INDEX IF NOT EXISTS facts_concept ON facts (accession, concept);
CREATE INDEX IF NOT EXISTS facts_key ON facts (accession, semantic_key);
CREATE INDEX IF NOT EXISTS facts_context ON facts (accession, context_id);
CREATE TABLE IF NOT EXISTS footnotes (accession TEXT, footnote_id TEXT, text TEXT, PRIMARY KEY (accession, footnote_id));
CREATE TABLE IF NOT EXISTS fact_footnotes (accession TEXT, n INTEGER, footnote_id TEXT, arcrole TEXT);
CREATE TABLE IF NOT EXISTS chunk_facts (chunk_id TEXT, accession TEXT, n INTEGER, link TEXT);
CREATE INDEX IF NOT EXISTS chunk_facts_fact ON chunk_facts (accession, n);
CREATE INDEX IF NOT EXISTS chunk_facts_chunk ON chunk_facts (chunk_id);
CREATE TABLE IF NOT EXISTS concepts (
    accession TEXT, concept TEXT, data_type TEXT, period_type TEXT, balance TEXT, abstract INTEGER,
    substitution_group TEXT, PRIMARY KEY (accession, concept));
CREATE TABLE IF NOT EXISTS labels (accession TEXT, concept TEXT, role TEXT, lang TEXT, label TEXT);
CREATE INDEX IF NOT EXISTS labels_concept ON labels (accession, concept);
CREATE TABLE IF NOT EXISTS roles (accession TEXT, role_uri TEXT, definition TEXT, category TEXT,
    PRIMARY KEY (accession, role_uri));
CREATE TABLE IF NOT EXISTS relationships (
    accession TEXT, kind TEXT, role_uri TEXT, arcrole TEXT, parent TEXT, child TEXT, ord REAL,
    weight REAL, preferred_label TEXT);
CREATE INDEX IF NOT EXISTS rel_parent ON relationships (accession, kind, parent);
CREATE INDEX IF NOT EXISTS rel_child ON relationships (accession, kind, child);
"""

FACT_TABLES = ["filings", "contexts", "context_dims", "units", "facts", "footnotes", "fact_footnotes"]
TAXONOMY_TABLES = ["concepts", "labels", "roles", "relationships"]


def connect(path=None):
    path = path or FACTS_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def filing_row(conn, accession):
    return conn.execute("SELECT * FROM filings WHERE accession = ?", (accession,)).fetchone()


def delete_rows(conn, accession, tables):
    for table in tables:
        conn.execute(f"DELETE FROM {table} WHERE accession = ?", (accession,))


def full_text(fact):
    """The complete value of a fact row (text blocks are stored compressed)."""
    if fact["text_zlib"] is not None:
        return zlib.decompress(fact["text_zlib"]).decode("utf-8")
    return fact["value"]


def save_extraction(conn, accession, manifest_row, extraction, source_path):
    """Replace everything stored for this filing with a fresh extraction (taxonomy rows are kept)."""
    delete_rows(conn, accession, FACT_TABLES)
    dei = extraction["dei"]
    facts = extraction["facts"]
    year = dei.get("DocumentFiscalYearFocus")
    conn.execute(
        "INSERT INTO filings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (accession, manifest_row["ticker"].upper(), manifest_row["cik"], manifest_row["company_name"],
         manifest_row["form"].upper(), manifest_row["filing_date"], manifest_row["report_date"],
         dei.get("DocumentType"), dei.get("DocumentPeriodEndDate"),
         int(year) if year and year.isdigit() else None, dei.get("DocumentFiscalPeriodFocus"),
         dei.get("CurrentFiscalYearEndDate"), dei.get("AmendmentFlag"), len(facts),
         sum(f["parse_status"] == "unresolved" for f in facts), extraction["parser_version"],
         datetime.now().isoformat(timespec="seconds"), 0, str(source_path), manifest_row.get("url")))

    for c in extraction["contexts"].values():
        conn.execute("INSERT INTO contexts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (accession, c["context_id"], c["entity_scheme"], c["entity_id"], c["period_type"],
                      c["start_date"], c["end_date"], c["duration_days"], c["dims_key"], c["parse_status"],
                      c["reason"]))
        conn.executemany("INSERT INTO context_dims VALUES (?,?,?,?,?,?)",
                         [(accession, c["context_id"], d["axis"], d["member"], d["dim_type"], d["typed_value"])
                          for d in c["dimensions"]])
    conn.executemany("INSERT INTO units VALUES (?,?,?,?,?)",
                     [(accession, u["unit_id"], u["measure"], u["parse_status"], u["reason"])
                      for u in extraction["units"].values()])

    rows = []
    for f in facts:
        value, compressed, value_num = f["value"], None, None
        if f["kind"] == "numeric" and value is not None:
            value_num = float(value)
        elif value and len(value) > PREVIEW_CHARS:
            compressed = zlib.compress(value.encode("utf-8"))
            value = value[:PREVIEW_CHARS] + " …"
        # Non-numeric display text is only interesting when a transform changed it (dates, booleans ...).
        display = f["display_text"] if f["kind"] == "numeric" or f["format"] else None
        rows.append((accession, f["n"], f["element_id"], f["kind"], f["concept"], f["concept_ns"],
                     f["context_id"], f["unit_id"], value, value_num, compressed,
                     display[:PREVIEW_CHARS] if display else display, f["decimals"], f["scale"], f["sign"],
                     f["format"], f["format_ns"], int(f["escape"]), int(f["is_nil"]), f["lang"], int(f["hidden"]),
                     f["parent_n"], json.dumps(f["continuation_ids"]) if f["continuation_ids"] else None,
                     f["section"], f.get("table_n"), f.get("row_n"), f.get("col_n"), f.get("row_label"),
                     f.get("row_group"), f["dom_path"], f.get("visible_path"), f["semantic_key"],
                     f["duplicate_status"], int(f["is_canonical"]), f["parse_status"], f["reason"]))
    conn.executemany(f"INSERT INTO facts VALUES ({','.join('?' * 36)})", rows)

    conn.executemany("INSERT INTO footnotes VALUES (?,?,?)",
                     [(accession, fid, text) for fid, text in extraction["footnotes"].items()])
    conn.executemany("INSERT INTO fact_footnotes VALUES (?,?,?,?)",
                     [(accession, n, fid, arcrole) for n, fid, arcrole in extraction["fact_footnotes"]])
    conn.commit()


def save_chunk_links(conn, accession, links):
    """links: [(chunk_id, n, 'value' | 'text')]. Replaces the filing's previous links."""
    conn.execute("DELETE FROM chunk_facts WHERE accession = ?", (accession,))
    conn.executemany("INSERT INTO chunk_facts VALUES (?,?,?,?)",
                     [(chunk_id, accession, n, link) for chunk_id, n, link in links])
    conn.commit()


# ---------------------------------------------------------------- reads
def companies(conn):
    """(ticker, company name) rows of every company in the store (a renamed company has several rows)."""
    return [tuple(r) for r in conn.execute("SELECT DISTINCT ticker, company_name FROM filings ORDER BY ticker")]


def find_filings(conn, ticker, form=None, fiscal_year=None):
    """Filings of a company, newest period first, optionally narrowed by form and fiscal year focus."""
    sql, params = "SELECT * FROM filings WHERE ticker = ?", [ticker.upper()]
    if form:
        sql += " AND form = ?"
        params.append(form.upper())
    if fiscal_year:
        sql += " AND fiscal_year_focus = ?"
        params.append(int(fiscal_year))
    return conn.execute(sql + " ORDER BY period_end_date DESC, filing_date DESC", params).fetchall()


def context_rows(conn, accession):
    return {r["context_id"]: r for r in conn.execute("SELECT * FROM contexts WHERE accession = ?", (accession,))}


def context_dimensions(conn, accession):
    dims = {}
    for r in conn.execute("SELECT * FROM context_dims WHERE accession = ?", (accession,)):
        dims.setdefault(r["context_id"], []).append(dict(r))
    return dims


def unit_rows(conn, accession):
    return {r["unit_id"]: r for r in conn.execute("SELECT * FROM units WHERE accession = ?", (accession,))}


def facts_for_contexts(conn, accession, context_ids, kind="numeric"):
    marks = ",".join("?" * len(context_ids))
    return conn.execute(f"SELECT * FROM facts WHERE accession = ? AND kind = ? AND context_id IN ({marks})",
                        [accession, kind, *context_ids]).fetchall()


def occurrences(conn, accession, semantic_key):
    return conn.execute("SELECT * FROM facts WHERE accession = ? AND semantic_key = ? ORDER BY n",
                        (accession, semantic_key)).fetchall()


def chunks_for_facts(conn, accession, numbers):
    """{n: [chunk_id, ...]} for the given fact numbers."""
    if not numbers:
        return {}
    marks = ",".join("?" * len(numbers))
    result = {}
    for r in conn.execute(f"SELECT chunk_id, n FROM chunk_facts WHERE accession = ? AND n IN ({marks}) "
                          "ORDER BY chunk_id", [accession, *numbers]):
        result.setdefault(r["n"], []).append(r["chunk_id"])
    return result


def labels_for(conn, accession):
    """{concept: [label, ...]} from the filing's label linkbase (empty when not downloaded)."""
    labels = {}
    for r in conn.execute("SELECT concept, label FROM labels WHERE accession = ? AND (lang IS NULL OR lang LIKE 'en%')",
                          (accession,)):
        labels.setdefault(r["concept"], []).append(r["label"])
    return labels
