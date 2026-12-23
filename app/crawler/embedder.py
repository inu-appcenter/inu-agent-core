"""크롤러·통합 검색용 임베딩 클라이언트 (AppCenter-AI-Server LiteLLM KURE-v1)."""
from __future__ import annotations

import hashlib
from typing import List, Optional

import httpx
import numpy as np

from app.core.config import settings
from app.core.logging import logger

DEFAULT_BATCH_SIZE = 32


class CrawlerEmbedder:
    """AppCenter-AI-Server OpenAI 호환 /embeddings 엔드포인트로 nlpai-lab/KURE-v1(1024d) 벡터를 생성한다."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        raw_base = (base_url if base_url is not None else settings.CRAWLER_EMBEDDING_BASE_URL) or settings.LLM_BASE_URL
        self.base_url = raw_base.rstrip("/")
        self.api_key = (api_key if api_key is not None else settings.CRAWLER_EMBEDDING_API_KEY) or settings.LLM_API_KEY
        self.model = model or settings.CRAWLER_EMBEDDING_MODEL
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else settings.CRAWLER_EMBEDDING_TIMEOUT_SECONDS
        self.batch_size = max(1, int(batch_size))

    async def embed(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "inu-agent-core-crawler/0.1.0",
        }
        if self.api_key and self.api_key != "not-set":
            headers["Authorization"] = f"Bearer {self.api_key}"

        url = f"{self.base_url}/embeddings"
        results: List[List[float]] = []

        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            for i in range(0, len(texts), self.batch_size):
                batch = [t[:2000] if t else " " for t in texts[i : i + self.batch_size]]
                payload = {"model": self.model, "input": batch}
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code != 200:
                    raise RuntimeError(f"Crawler embedding API failed ({resp.status_code}): {resp.text[:300]}")
                data = resp.json()
                items = sorted(data.get("data", []), key=lambda x: x.get("index", 0))
                if len(items) != len(batch):
                    raise RuntimeError(
                        f"Crawler embedding response length mismatch: expected {len(batch)}, got {len(items)}"
                    )
                for item in items:
                    vec = item.get("embedding")
                    if not isinstance(vec, list) or not vec:
                        raise RuntimeError("Crawler embedding response missing vector")
                    results.append([float(x) for x in vec])
        return results


class MockCrawlerEmbedder(CrawlerEmbedder):
    """단위 테스트용 결정적 1024차원 정규화 벡터 생성기."""

    def __init__(self, dim: int = 1024) -> None:
        self.dim = dim
        self.base_url = "mock://"
        self.api_key = ""
        self.model = "mock-kure"
        self.timeout_seconds = 1.0
        self.batch_size = DEFAULT_BATCH_SIZE

    async def embed(self, texts: List[str]) -> List[List[float]]:
        vectors: List[List[float]] = []
        for text in texts:
            vec = np.zeros(self.dim, dtype=np.float32)
            raw = (text or "").lower()
            tokens = raw.split()
            for idx, tok in enumerate(tokens):
                digest = hashlib.sha256(tok.encode("utf-8")).digest()
                pos = int.from_bytes(digest[:4], "big") % self.dim
                vec[pos] += 1.0 / (idx + 1)
                for j in range(len(tok) - 1):
                    bg = hashlib.sha256(tok[j : j + 2].encode("utf-8")).digest()
                    bpos = int.from_bytes(bg[:4], "big") % self.dim
                    vec[bpos] += 0.5
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                vec /= norm
            else:
                vec[0] = 1.0
            vectors.append(vec.tolist())
        return vectors


def default_embedder() -> CrawlerEmbedder:
    """운영 환경에서는 AI 서버 LiteLLM KURE-v1 클라이언트를 반환한다."""
    embedder = CrawlerEmbedder()
    logger.debug(f"[CRAWLER] embedder model={embedder.model} base={embedder.base_url}")
    return embedder
