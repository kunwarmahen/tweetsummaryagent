"""Text embeddings via Ollama (nomic-embed-text by default), as unit vectors.

Pure Python (no numpy): with unit vectors cosine similarity is just a dot product, which is
plenty fast at this volume (hundreds to a few thousand short texts).
"""
from __future__ import annotations

import logging
import math

import ollama

from config import settings

logger = logging.getLogger("embed")
_BATCH = 64
_MAX_CHARS = 1000


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def embed_texts(texts: list[str], model: str = "nomic-embed-text") -> list[list[float] | None]:
    """Embed many texts (batched). A failed batch yields None entries rather than raising."""
    client = ollama.Client(host=settings.ollama_url)
    out: list[list[float] | None] = []
    for start in range(0, len(texts), _BATCH):
        batch = [(t or " ")[:_MAX_CHARS] for t in texts[start:start + _BATCH]]
        try:
            vecs = client.embed(model=model, input=batch)["embeddings"]
            out.extend(_unit(list(v)) for v in vecs)
        except Exception as e:
            logger.warning("Embedding batch failed (%s); skipping %d texts", e, len(batch))
            out.extend([None] * len(batch))
    return out


def dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))
