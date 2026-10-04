from edgar_rag import fact_store

conn = fact_store.connect()
try:
    tables = conn.execute("""
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
    """).fetchall()
    print([row["name"] for row in tables])

    # rows = conn.execute("""
    #     SELECT ticker, form, report_date, fiscal_year_focus, accession, n_facts
    #     FROM filings
    #     WHERE ticker = ?
    #     ORDER BY report_date DESC
    #     LIMIT 10
    # """, ("AAPL",)).fetchall()

    # for row in rows:
    #     print(dict(row))
finally:
    conn.close()