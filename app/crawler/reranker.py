"""통합 검색 2단계 Cross-Encoder 리랭커 클라이언트 (BAAI/bge-reranker-v2-m3)."""
from __future__ import annotations

from typing import Callable, List, Optional, Sequence

import httpx

from app.core.config import settings

MAX_QUERY_CHARS = 500
MAX_DOC_CHARS = 1200


class CrawlerReranker:
    """AppCenter-AI-Server LiteLLM /rerank 엔드포인트로 (질의, 문서) 쌍 관련도를 채점한다."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        raw_base = (base_url if base_url is not None else settings.CRAWLER_EMBEDDING_BASE_URL) or settings.LLM_BASE_URL
        self.base_url = raw_base.rstrip("/")
        self.api_key = (api_key if api_key is not None else settings.CRAWLER_EMBEDDING_API_KEY) or settings.LLM_API_KEY
        self.model = model or settings.CRAWLER_RERANKER_MODEL
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else settings.CRAWLER_RERANKER_TIMEOUT_SECONDS
        )

    async def rerank(self, query: str, documents: Sequence[str]) -> List[float]:
        if not documents:
            return []
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "inu-agent-core-reranker/0.1.0",
        }
        if self.api_key and self.api_key != "not-set":
            headers["Authorization"] = f"Bearer {self.api_key}"

        url = f"{self.base_url}/rerank"
        payload = {
            "model": self.model,
            "query": (query or "")[:MAX_QUERY_CHARS],
            "documents": [(doc or " ")[:MAX_DOC_CHARS] for doc in documents],
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds)) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code != 200:
                raise RuntimeError(f"Crawler reranker API failed ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()

        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(documents):
            raise RuntimeError(
                f"Crawler reranker response length mismatch: expected {len(documents)}, got {len(results) if isinstance(results, list) else type(results)}"
            )
        scores = [0.0] * len(documents)
        for item in results:
            idx = int(item["index"])
            scores[idx] = float(item["relevance_score"])
        return scores


class MockCrawlerReranker(CrawlerReranker):
    """단위 테스트용 결정적 리랭커."""

    def __init__(self, scorer: Callable[[str, str], float]) -> None:
        self._scorer = scorer
        self.base_url = "mock://"
        self.api_key = ""
        self.model = "mock-reranker"
        self.timeout_seconds = 1.0

    async def rerank(self, query: str, documents: Sequence[str]) -> List[float]:
        return [float(self._scorer(query, doc)) for doc in documents]


_default_reranker: Optional[CrawlerReranker] = None


def default_reranker() -> CrawlerReranker:
    global _default_reranker
    if _default_reranker is None:
        _default_reranker = CrawlerReranker()
    return _default_reranker
