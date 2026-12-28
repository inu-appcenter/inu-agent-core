"""공지 1회 구조화 추출 및 캐시 (전교생 팬아웃 시 공지당 LLM 1회만 호출)."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.dates import latest_deadline
from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.crawler.extractor import clean_notice_title
from app.crawler.k2web_registry import is_grad_or_ipsi_url, resolve_k2web_department
from app.crawler.url_utils import canonicalize_url
from app.db.models import NoticeStructuredCache, utcnow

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
_K2_ARTCL_KEY_RE = re.compile(r"/bbs/([a-zA-Z][a-zA-Z0-9_-]*)/(\d+)/(\d+)/artclview\.do", re.IGNORECASE)
_GENERIC_DEPT_TOKENS = frozenset({"전체", "전학과", "전학부", "학부생", "전체학생", "모든학생", "전교생", "공통", "all"})


class RawNotice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., min_length=1, max_length=300)
    url: str = Field(default="", max_length=600)
    body: str = Field(default="", max_length=12000)
    source: str = Field(default="inu_main", max_length=40)
    department: Optional[str] = Field(default=None, max_length=80)
    category: Optional[str] = Field(default=None, max_length=40)
    content_hash: str = Field(default="", max_length=64)
    is_result_notice: bool = False


def compute_notice_key(url: str, title: str) -> str:
    raw_url = (url or "").strip()
    m = _K2_ARTCL_KEY_RE.search(raw_url)
    if m:
        # K2Web 공유 WAS 특성상 호스트가 달라도 동일 게시글이면 같은 해시를 생성한다.
        canonical = f"k2bbs:{m.group(1).lower()}:{m.group(2)}:{m.group(3)}"
    else:
        canon_url = canonicalize_url(raw_url) if raw_url else None
        canonical = (canon_url or raw_url.lower().rstrip("/")).strip()
    if not canonical:
        canonical = clean_notice_title(title).lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_notice_source(raw: RawNotice) -> str:
    url_kind = is_grad_or_ipsi_url(raw.url)
    if raw.source == "grad" or url_kind == "grad":
        return "grad"
    if raw.source == "family_ipsi" or url_kind == "ipsi":
        return "family_ipsi"
    return (raw.source or "inu_main")[:40]


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if len(s) == 10 and "T" not in s and " " not in s:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt if dt.tzinfo else dt.replace(tzinfo=KST)
    except ValueError:
        return None


def _heuristic_extract(raw: RawNotice) -> Dict[str, Any]:
    clean_title = clean_notice_title(sanitize_text(raw.title))[:300]
    text = f"{clean_title}\n{raw.body}"
    low = text.lower()
    category = "GENERAL"
    for cat, kws in _CATEGORY_KEYWORDS:
        if any(k in low for k in kws):
            category = cat
            break

    effective_source = _resolve_notice_source(raw)
    target_departments: List[str] = []
    if effective_source not in ("grad", "family_ipsi"):
        if raw.department and raw.department.strip():
            target_departments.append(raw.department.strip()[:60])
        else:
            url_dept = resolve_k2web_department(raw.url)
            if url_dept:
                target_departments.append(url_dept[:60])

    grades = sorted({int(m.group(1)) for m in _GRADE_RE.finditer(text)})

    deadline_dt: Optional[datetime] = None
    try:
        d = latest_deadline(text)
        if d is not None:
            deadline_dt = datetime(d.year, d.month, d.day, 23, 59, tzinfo=KST)
    except Exception:
        deadline_dt = None

    is_noise = any(k in clean_title for k in _NON_ACTIONABLE_KEYWORDS)
    actionable = (not is_noise) and (
        any(k in clean_title for k in _ACTIONABLE_KEYWORDS)
        or (category == "SCHOLARSHIP" and not is_noise)
    )
    if is_noise:
        urgency = "LOW"
    else:
        near_deadline = False
        if deadline_dt is not None:
            now_kst = datetime.now(KST)
            near_deadline = deadline_dt <= now_kst + timedelta(days=7)
        urgency = (
            "HIGH"
            if any(k in clean_title for k in _HIGH_URGENCY_KEYWORDS) or (category == "SCHOLARSHIP" and actionable and near_deadline)
            else "MEDIUM"
        )
    summary_body = clean_title[:240]
    return {
        "category": category,
        "target_departments": target_departments,
        "target_grades": grades,
        "deadline_at": deadline_dt,
        "required_docs": [],
        "events_json": (
            [{"kind": "APPLY_END", "at": deadline_dt.isoformat(), "label": "마감"}]
            if deadline_dt is not None
            else []
        ),
        "eligibility_json": {},
        "apply_url": "",
        "is_result_notice": bool(raw.is_result_notice),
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

    fallback_depts = list(fallback.get("target_departments") or [])
    depts = data.get("targetDepartments") or data.get("target_departments")
    if isinstance(depts, list):
        llm_depts = [str(d).strip()[:60] for d in depts if isinstance(d, str) and d.strip()]
        if fallback_depts:
            # 출처 학과가 명확한 공지는 LLM이 빈 배열이나 '전체'를 반환해도 원본 학과를 보존한다.
            filtered_llm = [d for d in llm_depts if d.replace(" ", "").lower() not in _GENERIC_DEPT_TOKENS]
            norm_depts = list(dict.fromkeys([*fallback_depts, *filtered_llm]))[:10]
        else:
            norm_depts = llm_depts[:10]
    else:
        norm_depts = fallback_depts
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

    raw_events = data.get("events")
    norm_events: List[Dict[str, str]] = []
    if isinstance(raw_events, list):
        for ev in raw_events[:8]:
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("kind") or "EVENT").upper().strip()
            if kind not in ("APPLY_START", "APPLY_END", "EVENT", "RESULT"):
                kind = "EVENT"
            at = str(ev.get("at") or "").strip()[:32]
            label = sanitize_text(str(ev.get("label") or kind)).strip()[:60]
            if at:
                norm_events.append({"kind": kind, "at": at, "label": label})
    if not norm_events:
        norm_events = list(fallback.get("events_json") or [])

    raw_elig = data.get("eligibility")
    norm_elig: Dict[str, Any] = {}
    if isinstance(raw_elig, dict):
        for k in ("minGpa", "incomeBracket", "enrollmentStatus", "raw"):
            if k in raw_elig and raw_elig[k] is not None:
                val = raw_elig[k]
                norm_elig[k] = sanitize_text(str(val))[:120] if isinstance(val, str) else val

    raw_apply_url = str(data.get("applyUrl") or data.get("apply_url") or "").strip()[:600]
    apply_url = raw_apply_url if raw_apply_url.startswith(("https://", "http://")) else ""
    raw_is_result = data.get("isResultNotice")
    is_result_notice = bool(raw_is_result) if isinstance(raw_is_result, bool) else bool(fallback.get("is_result_notice", False))

    return {
        "category": cat,
        "target_departments": norm_depts,
        "target_grades": norm_grades,
        "deadline_at": deadline_at,
        "required_docs": norm_docs,
        "events_json": norm_events,
        "eligibility_json": norm_elig,
        "apply_url": apply_url,
        "is_result_notice": is_result_notice,
        "urgency": urg,
        "actionable": actionable,
        "summary": summary,
    }


async def default_llm_extract(prompt: str) -> str:
    from app.llm.client import llm_client
    from app.proactive.gpu_gate import batch_llm_slot

    parts: List[str] = []
    async with batch_llm_slot():
        async for tok in llm_client.stream_chat(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "대학 공지사항(본문 및 첨부문서)을 아래 JSON 형식으로만 추출하세요. 설명 문장은 쓰지 마세요.\n"
                        '{"category":"SCHOLARSHIP|ACADEMIC|EXTRACURRICULAR|JOB|DORM|GENERAL",'
                        '"targetDepartments":[],"targetGrades":[],"deadlineAt":"ISO8601 또는 null",'
                        '"requiredDocs":[],"events":[{"kind":"APPLY_START|APPLY_END|EVENT|RESULT","at":"ISO8601","label":"라벨"}],'
                        '"eligibility":{"minGpa":null,"incomeBracket":null,"enrollmentStatus":null,"raw":""},'
                        '"applyUrl":"","isResultNotice":false,"urgency":"HIGH|MEDIUM|LOW","actionable":true,"summary":"한 줄 요약"}'
                    ),
                },
                {"role": "user", "content": prompt[:7000]},
            ],
            max_tokens=450,
            temperature=0,
        ):
            parts.append(tok)
    return "".join(parts)


async def extract_and_cache_notice(
    session: AsyncSession,
    raw: RawNotice,
    llm_fn: Optional[LLMExtractFn] = None,
    embedder=None,
) -> Tuple[NoticeStructuredCache, bool]:
    """공지를 1회 구조화해 캐시한다. content_hash가 달라졌으면 재추출·갱신하고 cache_hit=False를 반환한다."""
    key = compute_notice_key(raw.url, raw.title)
    existing = (
        await session.execute(select(NoticeStructuredCache).where(NoticeStructuredCache.notice_key == key))
    ).scalar_one_or_none()
    if existing is not None:
        incoming_hash = (raw.content_hash or "").strip()
        if not incoming_hash or incoming_hash == (existing.content_hash or ""):
            if existing.embedding is None and embedder is not None:
                try:
                    vecs = await embedder.embed([f"{sanitize_text(existing.title)}\n{existing.summary or ''}"])
                    if vecs and isinstance(vecs[0], list):
                        existing.embedding = vecs[0]
                        await session.commit()
                        await session.refresh(existing)
                except Exception as exc:
                    logger.debug(f"[PROACTIVE] notice embedding backfill skipped ({type(exc).__name__})")
            return existing, True

    clean_title = clean_notice_title(sanitize_text(raw.title))[:300]
    effective_source = _resolve_notice_source(raw)
    canonical_raw_url = (canonicalize_url(raw.url) if raw.url else None) or (raw.url or "").strip()

    fallback = _heuristic_extract(raw)
    extracted = fallback

    llm_ok = llm_fn is None
    if llm_fn is not None:
        safe_body = sanitize_text(raw.body[:6000])
        prompt = f"제목: {clean_title}\n작성부서: {raw.department or ''}\n본문:\n{safe_body}"
        try:
            llm_text = await llm_fn(prompt)
            match = _JSON_BLOCK_RE.search(llm_text or "")
            if match:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    extracted = _normalize_llm_payload(parsed, fallback)
                    llm_ok = True
        except Exception as exc:
            logger.warning(f"[PROACTIVE] notice LLM extract fallback ({type(exc).__name__})")

    embedding_vec: Optional[List[float]] = None
    if embedder is not None:
        try:
            vecs = await embedder.embed([f"{clean_title}\n{extracted['summary']}"])
            if vecs and isinstance(vecs[0], list):
                embedding_vec = vecs[0]
        except Exception as exc:
            logger.debug(f"[PROACTIVE] notice embedding skipped ({type(exc).__name__})")

    if existing is not None:
        existing.source = effective_source
        existing.title = clean_title
        existing.url = (canonical_raw_url or existing.url or "").strip()[:600]
        existing.category = extracted["category"]
        existing.target_departments = extracted["target_departments"]
        existing.target_grades = extracted["target_grades"]
        existing.deadline_at = extracted["deadline_at"]
        existing.required_docs = extracted["required_docs"]
        existing.events_json = extracted["events_json"]
        existing.eligibility_json = extracted["eligibility_json"]
        existing.apply_url = extracted["apply_url"]
        if llm_ok:
            existing.content_hash = (raw.content_hash or "")[:64]
        existing.is_result_notice = bool(extracted["is_result_notice"])
        if embedding_vec is not None:
            existing.embedding = embedding_vec
        existing.urgency = extracted["urgency"]
        existing.actionable = bool(extracted.get("actionable", False))
        existing.summary = extracted["summary"]
        existing.extracted_at = utcnow()
        await session.commit()
        await session.refresh(existing)
        return existing, False

    row = NoticeStructuredCache(
        notice_key=key,
        source=effective_source,
        title=clean_title,
        url=canonical_raw_url[:600],
        category=extracted["category"],
        target_departments=extracted["target_departments"],
        target_grades=extracted["target_grades"],
        deadline_at=extracted["deadline_at"],
        required_docs=extracted["required_docs"],
        events_json=extracted["events_json"],
        eligibility_json=extracted["eligibility_json"],
        apply_url=extracted["apply_url"],
        content_hash=(raw.content_hash or "")[:64] if llm_ok else "",
        is_result_notice=bool(extracted["is_result_notice"]),
        embedding=embedding_vec,
        urgency=extracted["urgency"],
        actionable=bool(extracted.get("actionable", False)),
        summary=extracted["summary"],
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
        await session.commit()
        await session.refresh(row)
        return row, False
    except IntegrityError:
        winner = (
            await session.execute(select(NoticeStructuredCache).where(NoticeStructuredCache.notice_key == key))
        ).scalar_one()
        return winner, True
