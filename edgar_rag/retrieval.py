"""Semantic search over the Chroma index, with optional metadata filters."""

from edgar_rag.embeddings import embed_query
from edgar_rag.vector_store import get_collection


def build_filter(ticker=None, form=None, fiscal_year=None):
    """Build a Chroma `where` filter. Returns None when no filter is requested."""
    conditions = []
    if ticker:
        conditions.append({"ticker": ticker.upper()})
    if form:
        conditions.append({"form": form.upper()})
    if fiscal_year:
        conditions.append({"fiscal_year": int(fiscal_year)})

    if not conditions:
        return None
    if len(conditions) == 1:
        return conditions[0]
    return {"$and": conditions}


def search(question, k, ticker=None, form=None, fiscal_year=None, collection=None):
    """Return the top-k chunks as dicts: {id, text, metadata, score}. Higher score = more similar."""
    collection = collection or get_collection()
    result = collection.query(
        query_embeddings=[embed_query(question)],
        n_results=k,
        where=build_filter(ticker, form, fiscal_year),
        include=["documents", "metadatas", "distances"],
    )
    hits = []
    for chunk_id, text, meta, distance in zip(
        result["ids"][0], result["documents"][0], result["metadatas"][0], result["distances"][0]
    ):
        hits.append({"id": chunk_id, "text": text, "metadata": meta, "score": 1 - distance})
    return hits
