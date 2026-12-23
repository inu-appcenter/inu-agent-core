"""공지 1회 구조화 추출 및 캐시 (전교생 팬아웃 시 공지당 LLM 1회만 호출)."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.dates import latest_deadline
from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.db.models import NoticeStructuredCache

KST = timezone(timedelta(hours=9))
VALID_CATEGORIES = {"SCHOLARSHIP", "ACADEMIC", "EXTRACURRICULAR", "JOB", "DORM", "GENERAL"}
VALID_URGENCIES = {"HIGH", "MEDIUM", "LOW"}

LLMExtractFn = Callable[[str], Awaitable[str]]

_CATEGORY_KEYWORDS = (
    ("SCHOLARSHIP", ("장학", "근로장학", "국가장학", "등록금")),
    ("DORM", ("생활원", "기숙사", "입사", "퇴사", "외박")),
    ("JOB", ("채용", "취업", "인턴", "현장실습", "면접")),
    ("EXTRACURRICULAR", ("비교과", "starinu", "스타인유", "특강", "공모전", "모집")),
    ("ACADEMIC", ("학사", "수강", "계절학기", "졸업", "휴학", "복학", "전과", "복수전공", "성적")),
)
_HIGH_URGENCY_KEYWORDS = ("마감", "긴급", "필독", "필수", "연장", "최종", "변경", "취소")
_ACTIONABLE_KEYWORDS = (
    "신청", "제출", "납부", "수강", "등록", "변경", "취소", "필독", "긴급", "모집", "접수", "선발", "예약",
)
_NON_ACTIONABLE_KEYWORDS = (
    "설문", "만족도", "결과발표", "결과 발표", "선발결과", "선발 결과", "합격자 발표", "행사 후기", "포토갤러리",
)
_GRADE_RE = re.compile(r"([1-4])\s*학년")
_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)


class RawNotice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., min_length=1, max_length=300)
    url: str = Field(default="", max_length=600)
    body: str = Field(default="", max_length=12000)
    source: str = Field(default="inu_main", max_length=40)
    department: Optional[str] = Field(default=None, max_length=80)
    category: Optional[str] = Field(default=None, max_length=40)


def compute_notice_key(url: str, title: str) -> str:
    canonical = (url or "").strip().lower().rstrip("/")
    if not canonical:
        canonical = re.sub(r"\s+", " ", (title or "").strip().lower())
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=KST)
    except ValueError:
        return None


def _heuristic_extract(raw: RawNotice) -> Dict[str, Any]:
    text = f"{raw.title}\n{raw.body}"
    low = text.lower()
    category = "GENERAL"
    for cat, kws in _CATEGORY_KEYWORDS:
        if any(k in low for k in kws):
            category = cat
            break

    target_departments: List[str] = []
    if raw.department and raw.department.strip():
        target_departments.append(raw.department.strip()[:60])

    grades = sorted({int(m.group(1)) for m in _GRADE_RE.finditer(text)})

    deadline_dt: Optional[datetime] = None
    try:
        d = latest_deadline(text)
        if d is not None:
            deadline_dt = datetime(d.year, d.month, d.day, 23, 59, tzinfo=KST)
    except Exception:
        deadline_dt = None

    is_noise = any(k in raw.title for k in _NON_ACTIONABLE_KEYWORDS)
    actionable = (not is_noise) and (
        any(k in raw.title for k in _ACTIONABLE_KEYWORDS)
        or (category == "SCHOLARSHIP" and not is_noise)
    )
    if is_noise:
        urgency = "LOW"
    else:
        urgency = (
            "HIGH"
            if any(k in raw.title for k in _HIGH_URGENCY_KEYWORDS) or (category == "SCHOLARSHIP" and actionable)
            else "MEDIUM"
        )
    summary_body = re.sub(r"\s+", " ", sanitize_text(raw.title)).strip()[:240]
    return {
        "category": category,
        "target_departments": target_departments,
        "target_grades": grades,
        "deadline_at": deadline_dt,
        "required_docs": [],
        "urgency": urgency,
        "actionable": actionable,
        "summary": summary_body,
    }


def _normalize_llm_payload(data: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, Any]:
    cat = str(data.get("category") or fallback["category"]).upper().strip()
    if cat not in VALID_CATEGORIES:
        cat = fallback["category"]
    urg = str(data.get("urgency") or fallback["urgency"]).upper().strip()
    if urg not in VALID_URGENCIES:
        urg = fallback["urgency"]

    depts = data.get("targetDepartments") or data.get("target_departments")
    norm_depts = (
        [str(d).strip()[:60] for d in depts if isinstance(d, str) and d.strip()][:10]
        if isinstance(depts, list)
        else fallback["target_departments"]
    )
    grades = data.get("targetGrades") or data.get("target_grades")
    norm_grades = (
        sorted({int(g) for g in grades if isinstance(g, (int, str)) and str(g).isdigit() and 1 <= int(g) <= 4})
        if isinstance(grades, list)
        else fallback["target_grades"]
    )
    docs = data.get("requiredDocs") or data.get("required_docs")
    norm_docs = (
        [sanitize_text(str(d)).strip()[:60] for d in docs if isinstance(d, str) and d.strip()][:10]
        if isinstance(docs, list)
        else []
    )
    deadline_at = _parse_iso_dt(data.get("deadlineAt") or data.get("deadline_at")) or fallback["deadline_at"]
    raw_actionable = data.get("actionable")
    actionable = bool(raw_actionable) if isinstance(raw_actionable, bool) else fallback["actionable"]
    summary = str(data.get("summary") or "").strip()
    summary = sanitize_text(summary)[:300] if summary else fallback["summary"]

    return {
        "category": cat,
        "target_departments": norm_depts,
        "target_grades": norm_grades,
        "deadline_at": deadline_at,
        "required_docs": norm_docs,
        "urgency": urg,
        "actionable": actionable,
        "summary": summary,
    }


async def default_llm_extract(prompt: str) -> str:
    from app.llm.client import llm_client

    parts: List[str] = []
    async for tok in llm_client.stream_chat(
        messages=[
            {
                "role": "system",
                "content": (
                    "대학 공지사항을 아래 JSON 형식으로만 추출하세요. 설명 문장은 쓰지 마세요.\n"
                    '{"category":"SCHOLARSHIP|ACADEMIC|EXTRACURRICULAR|JOB|DORM|GENERAL",'
                    '"targetDepartments":[],"targetGrades":[],"deadlineAt":"ISO8601 또는 null",'
                    '"requiredDocs":[],"urgency":"HIGH|MEDIUM|LOW","actionable":true,"summary":"한 줄 요약"}'
                ),
            },
            {"role": "user", "content": prompt[:6000]},
        ],
        max_tokens=300,
        temperature=0,
    ):
        parts.append(tok)
    return "".join(parts)


async def extract_and_cache_notice(
    session: AsyncSession,
    raw: RawNotice,
    llm_fn: Optional[LLMExtractFn] = None,
) -> Tuple[NoticeStructuredCache, bool]:
    """공지를 1회만 구조화해 캐시한다. 반환: (NoticeStructuredCache, cache_hit)."""
    key = compute_notice_key(raw.url, raw.title)
    existing = (
        await session.execute(select(NoticeStructuredCache).where(NoticeStructuredCache.notice_key == key))
    ).scalar_one_or_none()
    if existing is not None:
        return existing, True

    fallback = _heuristic_extract(raw)
    extracted = fallback

    if llm_fn is not None:
        safe_title = sanitize_text(raw.title)
        safe_body = sanitize_text(raw.body[:4000])
        prompt = f"제목: {safe_title}\n작성부서: {raw.department or ''}\n본문:\n{safe_body}"
        try:
            llm_text = await llm_fn(prompt)
            match = _JSON_BLOCK_RE.search(llm_text or "")
            if match:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    extracted = _normalize_llm_payload(parsed, fallback)
        except Exception as exc:
            logger.warning(f"[PROACTIVE] notice LLM extract fallback ({type(exc).__name__})")

    row = NoticeStructuredCache(
        notice_key=key,
        source=(raw.source or "inu_main")[:40],
        title=sanitize_text(raw.title)[:300],
        url=(raw.url or "").strip()[:600],
        category=extracted["category"],
        target_departments=extracted["target_departments"],
        target_grades=extracted["target_grades"],
        deadline_at=extracted["deadline_at"],
        required_docs=extracted["required_docs"],
        urgency=extracted["urgency"],
        actionable=bool(extracted.get("actionable", False)),
        summary=extracted["summary"],
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row, False
