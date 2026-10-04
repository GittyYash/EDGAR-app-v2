"""Step 2 - Chunk parsed filings, embed them and store them in ChromaDB.

Reads data/processed/**.json (from parse_filings.py). Each chunk is stored with a
context header ("[Apple Inc. (AAPL) | 10-K | fiscal year 2024 | ...]") and metadata
(ticker, form, fiscal_year, accession, ...) that can be used as search filters.
The index is saved on disk in data/index/chroma.

Embeddings can be computed in two ways:
  - locally on the CPU (default; slow, ~20 chunks/s), or
  - on a free Colab GPU (minutes): export the chunks, run colab/embed_chunks.ipynb,
    then build the index here from the downloaded vectors. See README "Step 2".

Usage:
    python build_index.py                         # index every parsed filing (embeds on CPU)
    python build_index.py --tickers AAPL MSFT     # only these companies
    python build_index.py --forms 10-K            # only 10-K filings
    python build_index.py --limit 10              # stop after 10 filings (quick test)
    python build_index.py --rebuild               # delete the existing index first, then index

    python build_index.py --export-chunks         # Colab step 1: write data/colab/chunks.jsonl.gz
    python build_index.py --embeddings            # Colab step 3: index using data/colab/embeddings.npz
    python build_index.py --embeddings my.npz     # ... or a vectors file at another path
    python build_index.py --links-only            # only rewrite chunk <-> fact links (no embedding)

--export-chunks and --embeddings take the same --tickers/--forms/--limit/--rebuild options.
With --export-chunks, --rebuild exports every filing and leaves the current index untouched;
the index is only deleted by the later --embeddings --rebuild run.
Filings that are already in the index are skipped, so an interrupted run can be resumed
by running the same command again.

While indexing, the chunk <-> XBRL fact links (from the markers parse_filings.py put in the text)
are written to the fact database (data/facts/facts.sqlite, table chunk_facts). Run
extract_facts.py first so the fact counts can be cross-checked; a filing whose marker count
doesn't match its extracted facts gets no links (and a warning).
"""

import argparse
import gzip
import json

import numpy as np
from tqdm import tqdm

from edgar_rag import fact_store
from edgar_rag.chunking import chunk_header, chunk_text, split_markers
from edgar_rag.config import COLAB_CHUNKS_PATH, COLAB_EMBEDDINGS_PATH, EMBEDDING_MODEL, PROCESSED_DIR
from edgar_rag.vector_store import delete_collection, get_collection, is_filing_indexed

ADD_BATCH_SIZE = 500  # chunks written to Chroma per call


def find_parsed_filings(tickers=None, forms=None):
    tickers = {t.upper() for t in tickers} if tickers else None
    forms = {f.upper() for f in forms} if forms else None
    paths = []
    for path in sorted(PROCESSED_DIR.glob("*/*/*.json")):
        ticker, form = path.parent.parent.name, path.parent.name
        if (tickers and ticker not in tickers) or (forms and form not in forms):
            continue
        paths.append(path)
    return paths


def build_chunks(filing):
    """Chunk one filing. Returns (ids, documents, metadatas, links); IDs are the same on every run.
    links are (chunk_id, fact n, kind) from the fact markers, which are removed from the documents."""
    meta = filing["metadata"]
    header = chunk_header(meta)
    chunks, marker_links = split_markers(chunk_text(filing["text"]))
    documents = [f"{header}\n{chunk}" for chunk in chunks]
    ids = [f"{meta['accession']}-{i:04d}" for i in range(len(chunks))]
    metadatas = [{**meta, "chunk_index": i} for i in range(len(chunks))]
    links = [(ids[index], n, kind) for index, n, kind in marker_links]
    return ids, documents, metadatas, links


def save_links(facts_db, filing, links, warnings):
    """Store the filing's chunk <-> fact links, if its marker count matches the extracted facts."""
    accession = filing["metadata"]["accession"]
    stored = fact_store.filing_row(facts_db, accession)
    marked = filing.get("ix_fact_count")
    if marked is None:
        warnings.append(f"{accession}: parsed before fact markers existed (re-run parse_filings.py --overwrite)")
        return
    if stored is not None and stored["n_facts"] != marked:
        warnings.append(f"{accession}: {marked} fact markers but {stored['n_facts']} extracted facts; links skipped")
        return
    fact_store.save_chunk_links(facts_db, accession, links)


def add_to_collection(collection, ids, embeddings, documents, metadatas):
    for start in range(0, len(ids), ADD_BATCH_SIZE):
        end = start + ADD_BATCH_SIZE
        collection.add(ids=ids[start:end], embeddings=embeddings[start:end],
                       documents=documents[start:end], metadatas=metadatas[start:end])


def filings_to_index(collection, paths, limit):
    """Yield parsed filings that are not in the index yet (at most `limit`).
    With collection=None every filing is yielded."""
    count = 0
    for path in tqdm(paths, desc="Filings"):
        if limit and count >= limit:
            return
        filing = json.loads(path.read_text(encoding="utf-8"))
        if collection is not None and is_filing_indexed(collection, filing["metadata"]["accession"]):
            continue
        count += 1
        yield filing


def export_chunks(collection, paths, limit):
    """Write every chunk that still needs embedding to a gzipped JSONL file for Colab."""
    COLAB_CHUNKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    filings, chunks = 0, 0
    with gzip.open(COLAB_CHUNKS_PATH, "wt", encoding="utf-8") as out:
        for filing in filings_to_index(collection, paths, limit):
            ids, documents, _, _ = build_chunks(filing)
            for chunk_id, document in zip(ids, documents):
                out.write(json.dumps({"id": chunk_id, "text": document}, ensure_ascii=False) + "\n")
            filings += 1
            chunks += len(ids)
    size_mb = COLAB_CHUNKS_PATH.stat().st_size / 1e6
    print(f"Wrote {chunks} chunks from {filings} filings to {COLAB_CHUNKS_PATH} ({size_mb:.0f} MB).")
    print("Next: upload that file to Colab and run colab/embed_chunks.ipynb (see README, Step 2).")


def load_precomputed(path):
    """Load vectors made by colab/embed_chunks.ipynb. Returns {chunk_id: row} and the vector matrix."""
    data = np.load(path)
    model = str(data["model"])
    if model != EMBEDDING_MODEL:
        # Query vectors come from EMBEDDING_MODEL; mixing models would make search meaningless.
        raise SystemExit(f"{path} was embedded with {model}, but config.EMBEDDING_MODEL is {EMBEDDING_MODEL}.")
    rows = {chunk_id: i for i, chunk_id in enumerate(data["ids"].tolist())}
    print(f"Loaded {len(rows)} precomputed vectors from {path}.")
    return rows, data["vectors"]


def print_link_warnings(warnings):
    if warnings:
        print(f"Chunk <-> fact links missing for {len(warnings)} filings, e.g.:")
        for warning in warnings[:5]:
            print(f"  {warning}")


def index_precomputed(collection, paths, limit, vectors_path):
    rows, vectors = load_precomputed(vectors_path)
    facts_db, warnings = fact_store.connect(), []
    filings, chunks, missing = 0, 0, []
    for filing in filings_to_index(collection, paths, limit):
        ids, documents, metadatas, links = build_chunks(filing)
        if not all(chunk_id in rows for chunk_id in ids):
            # Parsed after the export, or chunking settings changed since then.
            missing.append(filing["metadata"]["accession"])
            continue
        # Stored as float16 to halve the download; Chroma works in float32.
        embeddings = vectors[[rows[chunk_id] for chunk_id in ids]].astype(np.float32).tolist()
        add_to_collection(collection, ids, embeddings, documents, metadatas)
        save_links(facts_db, filing, links, warnings)
        filings += 1
        chunks += len(ids)
    print(f"Indexed {filings} new filings ({chunks} chunks) from precomputed vectors.")
    print_link_warnings(warnings)
    if missing:
        print(f"Skipped {len(missing)} filings with no (or outdated) vectors in {vectors_path}, e.g. "
              f"{', '.join(missing[:5])}. Run --export-chunks and the Colab notebook again to add them.")


def index_locally(collection, paths, limit):
    from edgar_rag.embeddings import embed_documents  # loads the model only when needed

    facts_db, warnings = fact_store.connect(), []
    filings, chunks = 0, 0
    for filing in filings_to_index(collection, paths, limit):
        ids, documents, metadatas, links = build_chunks(filing)
        add_to_collection(collection, ids, embed_documents(documents), documents, metadatas)
        save_links(facts_db, filing, links, warnings)
        filings += 1
        chunks += len(ids)
    print(f"Indexed {filings} new filings ({chunks} chunks).")
    print_link_warnings(warnings)


def relink(paths, limit):
    """Rewrite chunk <-> fact links for filings already in the index, without embedding anything.
    Chunking is deterministic, so the chunk IDs match the ones in the index."""
    facts_db, warnings, filings = fact_store.connect(), [], 0
    for filing in filings_to_index(None, paths, limit):
        _, _, _, links = build_chunks(filing)
        save_links(facts_db, filing, links, warnings)
        filings += 1
    print(f"Linked chunks to facts for {filings - len(warnings)} of {filings} filings.")
    print_link_warnings(warnings)


def main():
    parser = argparse.ArgumentParser(description="Chunk, embed and index parsed filings into ChromaDB.")
    parser.add_argument("--tickers", nargs="+", help="only index these tickers, e.g. AAPL MSFT")
    parser.add_argument("--forms", nargs="+", help="only index these forms, e.g. 10-K")
    parser.add_argument("--limit", type=int, help="maximum number of filings to index")
    parser.add_argument("--rebuild", action="store_true", help="delete the existing index before indexing")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export-chunks", action="store_true",
                      help="write the chunks to embed on Colab to data/colab/chunks.jsonl.gz "
                           "(with --rebuild: all filings; the index is not touched)")
    mode.add_argument("--embeddings", nargs="?", const=COLAB_EMBEDDINGS_PATH, metavar="PATH",
                      help="index using vectors from the Colab notebook (default: data/colab/embeddings.npz)")
    mode.add_argument("--links-only", action="store_true",
                      help="only (re)write chunk <-> fact links for already-indexed filings; no embedding")
    args = parser.parse_args()

    paths = find_parsed_filings(args.tickers, args.forms)
    if not paths:
        print("No parsed filings found. Run parse_filings.py first.")
        return

    if args.links_only:
        relink(paths, args.limit)
        return

    if args.export_chunks:
        # Export never deletes anything; --rebuild only means "export every filing".
        export_chunks(None if args.rebuild else get_collection(), paths, args.limit)
        return

    if args.rebuild:
        print("Deleting existing index ...")
        delete_collection()
    collection = get_collection()
    if args.embeddings:
        index_precomputed(collection, paths, args.limit, args.embeddings)
    else:
        index_locally(collection, paths, args.limit)
    print(f"Index now holds {collection.count()} chunks.")


if __name__ == "__main__":
    main()
