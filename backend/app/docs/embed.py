"""OpenAI embeddings (text-embedding-3-large, shortened to 1024 dimensions).

text-embedding-3 models are trained so the leading dimensions carry most of the
signal (Matryoshka representation learning); 1024 of 3072 keeps almost all the
retrieval quality at a third of the storage and compute.
"""

from typing import Protocol

import numpy as np
import openai

EMBED_MODEL = "text-embedding-3-large"
EMBED_DIMS = 1024
BATCH = 64
MAX_CHARS = 24_000  # comfortably below the 8,191-token input limit


class Embedder(Protocol):
    model: str

    async def embed(self, texts: list[str]) -> np.ndarray:
        """Return an (n, dims) float32 array of L2-normalised vectors."""
        ...


class EmbeddingError(Exception):
    pass


class OpenAIEmbedder:
    def __init__(self, api_key: str, base_url: str | None = None, model: str = EMBED_MODEL, dims: int = EMBED_DIMS):
        self.model, self.dims = model, dims
        self.client = openai.AsyncOpenAI(api_key=api_key, base_url=base_url or None, timeout=60, max_retries=3)

    async def embed(self, texts: list[str]) -> np.ndarray:
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH):
            batch = [t[:MAX_CHARS] or " " for t in texts[i : i + BATCH]]
            try:
                res = await self.client.embeddings.create(model=self.model, input=batch, dimensions=self.dims)
            except openai.APIError as exc:
                raise EmbeddingError(f"OpenAI embeddings failed: {getattr(exc, 'message', exc)}") from exc
            out.extend(d.embedding for d in sorted(res.data, key=lambda d: d.index))
        return normalize(np.asarray(out, dtype=np.float32))

    async def aclose(self) -> None:
        await self.client.close()


def normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.maximum(norms, 1e-12)
