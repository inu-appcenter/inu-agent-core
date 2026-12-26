"""범용 데이터 검증 API 요청·응답·콜백 Pydantic 스키마."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SourceSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pathPatterns: List[str] = Field(
        default_factory=list,
        max_length=20,
        description="canonical_url SQL LIKE 패턴 목록 (예: %/inu/642/subview.do)",
    )
    siteIds: List[str] = Field(default_factory=list, max_length=50)
    keywords: List[str] = Field(default_factory=list, max_length=20)
    searchQueries: List[str] = Field(
        default_factory=list,
        max_length=5,
        description="hybrid_search(pg_trgm + pgvector + Reranker) 질의 목록",
    )
    siteHint: Optional[str] = Field(default=None, max_length=100)
    minScore: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description="리랭커/검색 점수 하한 컷오프 (미달 시 결과 제외, 0건 반환 가능)",
    )
    maxAgeDays: Optional[int] = Field(
        default=None,
        ge=1,
        le=3650,
        description="게시일(published_at) 기준 최대 경과 일수",
    )
    maxPages: int = Field(default=5, ge=1, le=20)


class DeepVerifyConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    maxItems: int = Field(default=3, ge=1, le=100)
    maxTurnsPerItem: int = Field(default=5, ge=1, le=8)
    timeoutPerItemSeconds: float = Field(default=90.0, ge=5.0, le=120.0)
    includeUnmentionedCurrentItems: bool = True
    allowBrowserFallback: bool = False
    extraAllowedHosts: List[str] = Field(default_factory=list, max_length=20)


class VerifyJobRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobId: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    domain: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    strategy: Literal["CORPUS_SOURCE", "ENTITY_DRIVEN"] = "CORPUS_SOURCE"
    mode: Literal["VERIFY", "DISCOVER", "BOTH"] = "BOTH"
    callbackUrl: str = Field(..., min_length=1, max_length=1024)
    source: Optional[SourceSpec] = None
    sources: List[SourceSpec] = Field(default_factory=list, max_length=10)
    lastContentHash: Optional[str] = Field(default=None, max_length=128)
    itemSchema: Dict[str, Any]
    instructions: str = Field(..., min_length=1, max_length=6000)
    currentItems: List[Dict[str, Any]] = Field(default_factory=list, max_length=500)
    idField: str = Field(default="id", min_length=1, max_length=64)
    strictQuote: bool = False
    deepVerify: Optional[DeepVerifyConfig] = None

    @model_validator(mode="after")
    def _ensure_source_present(self) -> "VerifyJobRequest":
        if self.strategy == "ENTITY_DRIVEN":
            if not self.currentItems:
                raise ValueError("ENTITY_DRIVEN 전략에서는 currentItems가 최소 1건 이상 필요합니다.")
            return self
        if not self.sources and self.source is None:
            raise ValueError("source 또는 sources 중 하나는 반드시 지정해야 합니다.")
        return self

    def resolved_sources(self) -> List[SourceSpec]:
        if self.sources:
            return list(self.sources)
        return [self.source] if self.source is not None else []


class VerifySubscriptionUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    domain: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    callbackUrl: str = Field(..., min_length=1, max_length=1024)
    mode: Literal["VERIFY", "DISCOVER", "BOTH"] = "BOTH"
    matchTopic: str = Field(..., min_length=2, max_length=500)
    itemSchema: Dict[str, Any]
    instructions: str = Field(..., min_length=1, max_length=6000)
    maxJobsPerDay: int = Field(default=10, ge=1, le=50)
    enabled: bool = True


class VerifyEvidence(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sourceUrl: str
    crawledAt: Optional[str] = None
    contentHash: str
    quote: str
    quoteVerified: bool


class VerifyProposal(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: Literal["CREATE", "UPDATE", "ARCHIVE"]
    targetId: Optional[str] = None
    previousValue: Optional[Dict[str, Any]] = None
    proposedValue: Optional[Dict[str, Any]] = None
    evidence: VerifyEvidence
    reason: str
    uncertaintyNote: Optional[str] = Field(default=None, max_length=500)
    confidence: Literal["HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    dedupKey: str
    deepVerified: bool = False
    deepTraceSteps: int = 0
    deepTrace: List[str] = Field(default_factory=list, max_length=10)


class VerifyCallbackPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobId: str
    domain: str
    status: Literal["COMPLETED", "SKIPPED_UNCHANGED", "FAILED"]
    latestContentHash: Optional[str] = None
    proposals: List[VerifyProposal] = Field(default_factory=list)
    errorDetail: Optional[str] = None
