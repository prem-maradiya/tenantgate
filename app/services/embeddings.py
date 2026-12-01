"""Text embeddings for the semantic cache and heuristic evals.

EMBEDDING_MODEL=hash (default) uses a small offline feature-hashing embedder:
no API key, no model download, deterministic. It captures word overlap, not
deep meaning, so "What is RLS in Postgres?" and "what's Postgres RLS" match but
true paraphrases with different words may not. Point EMBEDDING_MODEL at any
LiteLLM embedding model (e.g. text-embedding-3-small) for real semantics.
"""

import hashlib
import re

import numpy as np

from app.config import get_settings

_TOKEN = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "a an the is are was were be been of to in on for and or with what whats how why "
    "do does did can could please me my i you your it its this that s".split()
)


def _features(text: str) -> list[tuple[str, float]]:
    words = [w for w in _TOKEN.findall(text.lower()) if w not in _STOPWORDS]
    feats = [(w, 1.0) for w in words]
    # Bigrams add word order, weighted low so reordered paraphrases still match.
    feats += [(f"{a} {b}", 0.35) for a, b in zip(words, words[1:], strict=False)]
    return feats


def hash_embed(text: str, dim: int | None = None) -> np.ndarray:
    dim = dim or get_settings().embedding_dim
    vec = np.zeros(dim, dtype=np.float32)
    for feat, weight in _features(text):
        digest = hashlib.blake2b(feat.encode(), digest_size=8).digest()
        h = int.from_bytes(digest, "little")
        sign = 1.0 if (h >> 63) & 1 else -1.0
        vec[h % dim] += sign * weight
    norm = np.linalg.norm(vec)
    return vec / norm if norm > 0 else vec


async def embed(text: str) -> np.ndarray:
    s = get_settings()
    if s.embedding_model == "hash":
        return hash_embed(text, s.embedding_dim)

    import litellm

    resp = await litellm.aembedding(
        model=s.embedding_model, input=[text], dimensions=s.embedding_dim
    )
    vec = np.asarray(resp.data[0]["embedding"], dtype=np.float32)
    if vec.shape[0] != s.embedding_dim:
        raise ValueError(
            f"{s.embedding_model} returned {vec.shape[0]} dims; EMBEDDING_DIM is {s.embedding_dim}"
        )
    return vec / (np.linalg.norm(vec) or 1.0)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0
