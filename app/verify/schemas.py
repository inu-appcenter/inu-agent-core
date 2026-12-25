"""범용 데이터 검증 API 요청·응답·콜백 Pydantic 스키마."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class SourceSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pathPatterns: List[str] = Field(
        default_factory=list,
        max_length=20,
        description="canonical_url SQL LIKE 패턴 목록 (예: %/inu/642/subview.do)",
    )
    siteIds: List[str] = Field(default_factory=list, max_length=50)
    keywords: List[str] = Field(default_factory=list, max_length=20)
    maxPages: int = Field(default=5, ge=1, le=20)


class VerifyJobRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobId: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    domain: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    mode: Literal["VERIFY", "DISCOVER", "BOTH"] = "BOTH"
    callbackUrl: str = Field(..., min_length=1, max_length=1024)
    source: SourceSpec
    lastContentHash: Optional[str] = Field(default=None, max_length=128)
    itemSchema: Dict[str, Any]
    instructions: str = Field(..., min_length=1, max_length=6000)
    currentItems: List[Dict[str, Any]] = Field(default_factory=list, max_length=500)
    idField: str = Field(default="id", min_length=1, max_length=64)
    strictQuote: bool = False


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
    confidence: Literal["HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    dedupKey: str


class VerifyCallbackPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobId: str
    domain: str
    status: Literal["COMPLETED", "SKIPPED_UNCHANGED", "FAILED"]
    latestContentHash: Optional[str] = None
    proposals: List[VerifyProposal] = Field(default_factory=list)
    errorDetail: Optional[str] = None
