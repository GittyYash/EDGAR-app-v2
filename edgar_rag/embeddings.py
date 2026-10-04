"""Local embedding model (sentence-transformers). Free, no API key, runs on CPU or GPU.

If torch can't be loaded (e.g. Windows Smart App Control blocks its DLLs), the same model runs in
plain numpy instead (edgar_rag/numpy_bert.py): same weights, same vectors, fine for queries but slow
for embedding a whole corpus (use the Colab notebook for that).
"""

from functools import lru_cache

from edgar_rag.config import EMBED_BATCH_SIZE, EMBEDDING_MODEL, QUERY_PREFIX


@lru_cache(maxsize=1)
def get_model():
    try:
        from sentence_transformers import SentenceTransformer
        # The model downloads from Hugging Face on first use (~130 MB), then loads from cache.
        return SentenceTransformer(EMBEDDING_MODEL)
    except (ImportError, OSError) as error:
        from edgar_rag.numpy_bert import NumpyBert
        print(f"sentence-transformers unavailable ({type(error).__name__}: {str(error)[:80]}...); "
              "using the numpy encoder.")
        return NumpyBert(EMBEDDING_MODEL)


def embed_documents(texts):
    """Embed chunk texts. Returns a list of float lists (normalized for cosine similarity)."""
    vectors = get_model().encode(texts, batch_size=EMBED_BATCH_SIZE, normalize_embeddings=True)
    return vectors.tolist()


def embed_query(question):
    """Embed a user question, with the bge query prefix."""
    vector = get_model().encode(QUERY_PREFIX + question, normalize_embeddings=True)
    return vector.tolist()
