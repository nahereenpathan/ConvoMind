"""Google Gemini embedding provider (gemini-embedding-001, truncated to the pgvector column size)."""

import logging
import math
from typing import List, Optional

from app.core.config import settings
from app.services import gemini_client
from app.services.embedding.base import (
    BaseEmbeddingProvider,
    EmbeddingPermanentError,
    EmbeddingTransientError,
)
from app.services.gemini_client import GeminiPermanentError, GeminiTransientError

logger = logging.getLogger(__name__)

# batchEmbedContents accepts at most 100 requests per call
_MAX_BATCH = 100


def _normalize(vector: List[float]) -> List[float]:
    # Gemini only normalizes full-size (3072) vectors; cosine search expects unit length
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector] if norm else vector


class GeminiEmbeddingProvider(BaseEmbeddingProvider):
    """Embedding provider backed by the Gemini batchEmbedContents API."""

    def __init__(self, model: Optional[str] = None, dimension: Optional[int] = None):
        if not settings.GEMINI_API_KEY:
            raise EmbeddingPermanentError("GEMINI_API_KEY is not configured in settings.")
        self._model = model or settings.GEMINI_EMBEDDING_MODEL
        self._dimension = dimension or settings.EMBEDDING_DIMENSION

    async def _embed(self, texts: List[str], task_type: str) -> List[List[float]]:
        vectors: List[List[float]] = []
        try:
            for start in range(0, len(texts), _MAX_BATCH):
                vectors.extend(
                    await gemini_client.embed_texts(
                        texts[start:start + _MAX_BATCH],
                        task_type=task_type,
                        model=self._model,
                        dimension=self._dimension,
                    )
                )
        except GeminiTransientError as exc:
            raise EmbeddingTransientError(str(exc)) from exc
        except GeminiPermanentError as exc:
            raise EmbeddingPermanentError(str(exc)) from exc

        if len(vectors) != len(texts):
            raise EmbeddingPermanentError(
                f"Gemini returned {len(vectors)} embeddings for {len(texts)} texts."
            )
        for idx, vec in enumerate(vectors):
            if len(vec) != self._dimension:
                raise EmbeddingPermanentError(
                    f"Dimension mismatch from Gemini: expected {self._dimension}, received {len(vec)} at index {idx}"
                )
        return [_normalize(v) for v in vectors]

    async def generate_embeddings(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return await self._embed(texts, "RETRIEVAL_DOCUMENT")

    async def generate_query_embedding(self, text: str) -> List[float]:
        return (await self._embed([text], "RETRIEVAL_QUERY"))[0]

    def get_dimension(self) -> int:
        return self._dimension

    def get_model_name(self) -> str:
        return self._model

    def get_provider_name(self) -> str:
        return "gemini"
