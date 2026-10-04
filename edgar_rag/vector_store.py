"""ChromaDB with persistent storage on disk (data/index/chroma).

PersistentClient saves everything to disk automatically: build the index once,
then every later script run reopens it without re-embedding.
"""

import chromadb

from edgar_rag.config import COLLECTION_NAME, INDEX_DIR


def get_client():
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(INDEX_DIR))


def get_collection():
    """Open (or create) the filings collection. We supply our own embeddings,
    so no Chroma embedding function is attached."""
    return get_client().get_or_create_collection(
        name=COLLECTION_NAME,
        embedding_function=None,
        metadata={"hnsw:space": "cosine"},   # cosine distance; score = 1 - distance
    )


def delete_collection():
    client = get_client()
    if COLLECTION_NAME in [c.name for c in client.list_collections()]:
        client.delete_collection(COLLECTION_NAME)


def is_filing_indexed(collection, accession):
    """True if at least one chunk of this filing is already in the collection."""
    found = collection.get(where={"accession": accession}, limit=1, include=[])
    return len(found["ids"]) > 0
