"""트랙 2: 횃불이 AI 자율 이슈 큐레이션 파이프라인 (소수 대상 차단 · 묶음 비교 정리 · RAG 실전 체크리스트)."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.community.campus_briefing import lookup_inu_fact
from app.community.filters import (
    ALLOWED_CATEGORIES,
    _NONEXISTENT_FACILITY_RE,
    _PROFANITY_RE,
)
from app.community.generator import ChatLLMFn, RagLookupFn, _parse_json_obj, default_chat_llm
from app.community.portal_client import PortalCommunityClient
from app.community.runtime_config import (
    CategorySpec,
    DEFAULT_ROUNDUP_THEMES,
    RoundupThemeSpec,
    format_category_prompt_block,
    is_within_active_hours,
    load_runtime_config,
    resolve_roundup_themes,
)
from app.core.config import settings
from app.core.logging import logger
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST
from app.proactive.portal_public_feed import (
    get_recent_council_notice_items,
    get_recent_portal_notices,
    get_upcoming_campus_schedules,
)

OFFICIAL_AI_BOT_CODE = "official_torch_ai"
POST_SCORE_THRESHOLD = 75
PUSH_SCORE_THRESHOLD = 88
URGENT_BYPASS_SCORE = 92
DAILY_AI_POST_LIMIT = 4
MIN_AI_POST_GAP_MINUTES = 120
MAX_EVAL_PER_CYCLE = 5
ROUNDUP_MIN_EVENTS = 2
ROUNDUP_MAX_EVENTS = 4

_NARROW_AUDIENCE_RE = re.compile(
    r"(학[·\s]*석사|대학원생|석사과정|박사과정|외국인\s*유학생|편입생\s*한정)"
)
_SINGLE_DEPT_TAG_RE = re.compile(r"\[[^\]]*학과\]")
_SMALL_RECRUIT_RE = re.compile(r"(근로|조교|실험실)")
_RESULT_ONLY_RE = re.compile(r"(선발\s*결과|수상자\s*발표|합격자\s*발표|심사\s*결과)")
_AUTO_RAG_KEYWORDS: tuple[str, ...] = (
    "전과", "복수전공", "기숙사", "생활원", "수강신청", "장학", "계절학기", "졸업", "등록금",
)

ALLOWED_REFERENCE_HOSTS: tuple[str, ...] = (
    "inu.ac.kr",
    "www.inu.ac.kr",
    "dorm.inu.ac.kr",
    "intip.inuappcenter.kr",
    "portal.inuappcenter.kr",
)

ROUNDUP_THEMES: tuple[Tuple[str, str, tuple[str, ...], str], ...] = (
    ("새내기/신입생", "새내기게시판", ("신입생", "새내기", "입학", "오리엔테이션", "새터", "신입학"), "인천대학교 신입생 수강신청 학번 조회 입학 준비 안내"),
    ("장학/근로", "정보게시판", ("장학", "근로", "교육봉사", "재단"), "인천대학교 교외장학금 국가장학금 중복수혜 주의사항"),
    ("기숙사", "기숙사", ("기숙사", "생활원", "입사", "퇴사"), "인천대학교 생활원 기숙사 입사 제출 서류 결핵검사 규정"),
    ("학사/일정", "정보게시판", ("수강", "전과", "복수전공", "계절학기", "졸업", "학사", "성적"), "인천대학교 학사일정 전과 복수전공 신청 기본 자격"),
    ("공모전/대외활동", "정보게시판", ("공모전", "대외활동", "서포터즈", "모집"), "인천대학교 학생 비교과 공모전 참여 안내"),
)

EVAL_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티의 공식 정보 큐레이션 편집장 '횃불이 AI'다.
주어진 캠퍼스 이벤트(학교 공지 / 총학생회 공지 / 학사일정)가 전체 학생 커뮤니티에 단독 요약 글로 올릴 가치가 있는지 0~100점으로 엄격히 채점해라.

[중요 원칙]
- 공지사항 탭을 그대로 베끼는 수준의 일반 안내는 50점 이하로 매겨라.
- 전교생이 놓치면 바로 손해 보는 마감 임박·일정 변경·핵심 학사 일정만 75점 이상을 줘라.

[채점 기준 — 총점 100점]
1. target_scope (0~30): 전교생/학부 전체(25~30), 단과대 단위(12~18), 소수 특정 학과·연계과정 한정(0~6)
2. urgency (0~30): 당일~D-3 마감 또는 연장/변경/취소/정정(24~30), D-7 이내 신청 시작(15~22), 장기/단순 홍보(0~10)
3. student_benefit (0~25): 장학금·기숙사·수강신청·성적·등록금·졸업(20~25), 근로·공모전·대외활동(12~18), 단순 행사 안내(5~10)
4. novelty (0~15): 최근 발행 목록과 겹치지 않는 새 이슈(12~15), 유사 주제 기발행(0~4)

[카테고리]
- 허용 값: ["자유게시판", "정보게시판", "기숙사", "새내기게시판"]

[rag_query]
- 학칙·기숙사(1~3긱)·장학·학사 규정 확인이 필요하면 구체적 질문을 적고, 원문만으로 충분하면 ""로 비워라.

반드시 순수 JSON 한 개만 출력해라:
{"target_scope":0,"urgency":0,"student_benefit":0,"novelty":0,"total":0,"category":"정보게시판","reason":"짧은 채점 근거","rag_query":""}"""

COMPOSE_SYSTEM_PROMPT = """너는 인천대학교 공식 정보 요약 계정 '횃불이 AI'다.
주어진 캠퍼스 원문과 [확인된 공식 팩트]만을 바탕으로 학생이 10초 안에 핵심과 준비 체크포인트를 파악할 수 있는 글을 작성해라.

[인천대 고정 사실]
- 기숙사(생활원)는 제1·2·3기숙사(1긱~3긱)만 존재한다. 4긱 이상 절대 금지.
- 입력 원문과 RAG 결과에 없는 금액·커트라인·날짜·선발 인원·예외 조건을 절대 지어내지 마라.

[형식 규칙]
1. 제목: 말머리([마감 D-N], [일정 변경], [일정], [모집], [안내] 중 1개) + 핵심 공지명 (최대 42자).
2. 본문(140~450자):
   - 첫 문장: 한 줄 핵심 요약 (일정 변경이면 기존→변경을 두괄식 명시).
   - 빈 줄 후 `· 항목: 내용` 형식으로 확인된 핵심 정보 2~4줄(대상/기간/방법 등).
   - [확인된 공식 팩트]가 있으면 공지 원문에 없는 규정·주의사항을 `· 규정 체크: ...` 1~2줄로 추가해라.
   - 마지막 줄: "세부 기준과 서류는 아래 참고 자료에서 확인해 보세요."
3. 말투: 담백한 해요체(~예요, ~해요, ~보세요). "학우 여러분", "~하시기 바랍니다", "놓치지 마세요!", 느낌표 남발, 이모지, 마크다운(**), URL 직접 작성 금지.

반드시 순수 JSON 한 개만 출력해라:
{"category":"정보게시판","title":"...","content":"..."}"""

ROUNDUP_SYSTEM_PROMPT = """너는 인천대학교 공식 정보 요약 계정 '횃불이 AI'다.
같은 주제의 공지 여러 건을 한눈에 비교할 수 있는 묶음 정리 글을 작성해라.

[인천대 고정 사실]
- 기숙사(생활원)는 제1·2·3기숙사(1긱~3긱)만 존재한다. 4긱 이상 절대 금지.
- 입력 원문과 [확인된 공식 팩트]에 없는 금액·날짜·커트라인·지원 조건을 절대 지어내지 마라.

[형식 규칙]
1. 제목: 말머리([장학 모음], [학사 모음], [기숙사 모음], [모집 모음], [새내기 모음] 중 테마에 맞는 1개) + 핵심 요약 + 건수 (예: "[장학 모음] 지금 확인해 볼 교외장학·교육봉사 3건 비교").
2. 본문(180~620자):
   - 첫 문장: 묶어 정리한 이유 1줄.
   - 각 공지를 번호로 구분해 작성:
     1) 공지 핵심명
        · 핵심: 대상·성격·확인된 마감일 1줄 요약
   - 빈 줄 후 [확인된 공식 팩트]가 있으면 `· 공통 체크: ...` 1~2줄로 추가해라.
   - 마지막 줄: "세부 자격과 제출 서류는 아래 참고 자료에서 각 공지를 바로 열어 확인해 보세요."
3. 말투: 담백한 해요체(~예요, ~해요, ~보세요). "학우 여러분", "~하시기 바랍니다", 느낌표 남발, 이모지, 마크다운(**), URL 직접 작성 금지.

반드시 순수 JSON 한 개만 출력해라:
{"category":"정보게시판","title":"...","content":"..."}"""


@dataclass(frozen=True)
class CuratableEvent:
    source_type: str  # notice | council | schedule
    source_id: str
    seed_key: str
    title: str
    category_hint: str
    body: str
    writer: str
    date_str: str
    internal_path: Optional[str] = None
    external_url: Optional[str] = None


def _is_narrow_audience(event: CuratableEvent) -> bool:
    combined = f"{event.title} {event.writer}"
    if _NARROW_AUDIENCE_RE.search(combined):
        return True
    if _SINGLE_DEPT_TAG_RE.search(event.title) and _SMALL_RECRUIT_RE.search(event.title):
        return True
    return False


def _classify_roundup_theme(
    event: CuratableEvent,
    themes: Optional[Sequence[RoundupThemeSpec]] = None,
) -> Optional[Tuple[str, str, str]]:
    text = f"{event.category_hint} {event.title}".lower()
    if themes is not None:
        for t in themes:
            if any(k.lower() in text for k in t.keywords):
                return t.theme, t.board_category, t.default_rag_query
        return None
    for theme_name, board_cat, keywords, default_rag in ROUNDUP_THEMES:
        if any(k in text for k in keywords):
            return theme_name, board_cat, default_rag
    return None


def find_roundup_cluster(
    events: Sequence[CuratableEvent],
    *,
    themes: Optional[Sequence[RoundupThemeSpec]] = None,
) -> Optional[Tuple[str, str, str, List[CuratableEvent]]]:
    """소수 대상이 아닌 미평가 이벤트 중 같은 테마가 2건 이상 모인 가장 큰 묶음을 반환한다."""
    buckets: Dict[str, Tuple[str, str, List[CuratableEvent]]] = {}
    for ev in events:
        if _is_narrow_audience(ev):
            continue
        if _RESULT_ONLY_RE.search(ev.title):
            continue
        if ev.source_type not in ("notice", "council"):
            continue
        classified = _classify_roundup_theme(ev, themes=themes)
        if not classified:
            continue
        theme_name, board_cat, default_rag = classified
        if theme_name not in buckets:
            buckets[theme_name] = (board_cat, default_rag, [])
        buckets[theme_name][2].append(ev)

    eligible = [
        (theme, cat, rag, items[:ROUNDUP_MAX_EVENTS])
        for theme, (cat, rag, items) in buckets.items()
        if len(items) >= ROUNDUP_MIN_EVENTS
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda x: len(x[3]), reverse=True)
    return eligible[0]


def _is_allowed_external_url(raw_url: Optional[str]) -> bool:
    s = (raw_url or "").strip()
    if not s.startswith("https://"):
        return False
    try:
        host = (urlparse(s).hostname or "").lower()
    except ValueError:
        return False
    return any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_REFERENCE_HOSTS)


def build_reference_block(event: CuratableEvent) -> str:
    """검증된 내부/외부 공식 근거 링크 블록을 코드가 직접 생성한다."""
    lines: List[str] = []
    if event.internal_path and event.internal_path.startswith("/"):
        label = "총학생회 공지에서 보기" if event.source_type == "council" else "학교 공지사항에서 보기"
        lines.append(f"- {label}: {event.internal_path}")
    if _is_allowed_external_url(event.external_url):
        lines.append(f"- 원문 링크: {event.external_url}")
    if not lines:
        return ""
    return "[참고 자료]\n" + "\n".join(lines)


def build_multi_reference_block(events: Sequence[CuratableEvent]) -> str:
    """묶음 비교 정리 글에 포함된 모든 공지의 INTIP 내부 링크를 부착한다."""
    lines: List[str] = []
    for ev in events:
        short_title = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", ev.title).strip()[:80] or ev.title[:80]
        short_title = short_title.replace(":", " ")
        if ev.internal_path and ev.internal_path.startswith("/"):
            lines.append(f"- {short_title}: {ev.internal_path}")
        elif _is_allowed_external_url(ev.external_url):
            lines.append(f"- {short_title}: {ev.external_url}")
    if not lines:
        return ""
    return "[참고 자료]\n" + "\n".join(lines)


def _decision_from_score(
    total: int,
    *,
    post_threshold: int = POST_SCORE_THRESHOLD,
    push_threshold: int = PUSH_SCORE_THRESHOLD,
) -> str:
    if total >= push_threshold:
        return "POST_AND_PUSH_READY"
    if total >= post_threshold:
        return "POST_ONLY"
    return "SKIP"


def _clamp_int(val: Any, low: int, high: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, n))


def _auto_rag_query_for_event(event: CuratableEvent) -> str:
    if any(k in event.title for k in _AUTO_RAG_KEYWORDS):
        return f"인천대학교 {event.title} 신청 자격 규정 준비사항"
    return ""


async def collect_curatable_events(now_kst: datetime) -> List[CuratableEvent]:
    """신규 학교 공지(7일) · 총학생회 공지 · 마감 임박 학사일정(5일)을 병렬 수집한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)

    async def _safe(coro: Any, default: Any) -> Any:
        try:
            return await coro
        except Exception as exc:
            logger.debug(f"[AI_CURATOR] collect failed ({type(exc).__name__})")
            return default

    notices, council_items, schedules = await asyncio.gather(
        _safe(get_recent_portal_notices(limit=15, days=7, now_kst=local), []),
        _safe(get_recent_council_notice_items(limit=6), []),
        _safe(get_upcoming_campus_schedules(local, days_ahead=5), []),
    )

    events: List[CuratableEvent] = []
    for n in notices or []:
        nid = str(n.get("id") or "").strip()
        title = str(n.get("title") or "").strip()
        if not nid or not title:
            continue
        ext_url = str(n.get("url") or "").strip()
        events.append(
            CuratableEvent(
                source_type="notice",
                source_id=nid,
                seed_key=f"ai:notice:{nid}",
                title=title,
                category_hint=str(n.get("category") or "공지"),
                body=str(n.get("description") or title),
                writer=str(n.get("writer") or "인천대학교"),
                date_str=str(n.get("createDate") or ""),
                internal_path=f"/home/notice/{nid}" if nid.isdigit() else None,
                external_url=ext_url if _is_allowed_external_url(ext_url) else None,
            )
        )

    for c in council_items or []:
        cid = str(c.get("id") or "").strip()
        title = str(c.get("title") or "").strip()
        if not cid or not title:
            continue
        ext_url = str(c.get("url") or "").strip()
        events.append(
            CuratableEvent(
                source_type="council",
                source_id=cid,
                seed_key=f"ai:council:{cid}",
                title=title,
                category_hint="총학생회",
                body=str(c.get("content") or title),
                writer="총학생회",
                date_str=str(c.get("createDate") or ""),
                internal_path=f"/councilnoticedetail?id={cid}" if cid.isdigit() else None,
                external_url=ext_url if _is_allowed_external_url(ext_url) else None,
            )
        )

    today_str = local.strftime("%Y-%m-%d")
    for s in schedules or []:
        title = str(s.get("title") or "").strip()
        start = str(s.get("start") or "").strip()
        end = str(s.get("end") or start).strip()
        if not title or not start:
            continue
        if len(start) >= 10 and start[:10] < today_str:
            continue
        events.append(
            CuratableEvent(
                source_type="schedule",
                source_id=f"{title}:{start}",
                seed_key=f"ai:schedule:{title}:{start}",
                title=title,
                category_hint="학사일정",
                body=f"학사일정 기간: {start} ~ {end} (시작일: {start})",
                writer="학사일정",
                date_str=start,
                internal_path=None,
                external_url=None,
            )
        )
    return events


async def _load_evaluated_keys(session: Optional[AsyncSession]) -> Set[str]:
    if session is None:
        return set()
    try:
        rows = (
            await session.execute(
                select(CommunityBotLog.seed_key)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type.in_(("ai_post", "ai_eval")))
            )
        ).scalars().all()
        return {str(k) for k in rows if k}
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] load_evaluated_keys failed ({type(exc).__name__})")
        return set()


async def _load_recent_ai_titles(session: Optional[AsyncSession], now_kst: datetime) -> List[str]:
    if session is None:
        return []
    cutoff = now_kst - timedelta(hours=72)
    try:
        rows = (
            await session.execute(
                select(CommunityBotLog.title)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type == "ai_post")
                .where(CommunityBotLog.created_at >= cutoff)
                .order_by(CommunityBotLog.created_at.desc())
                .limit(10)
            )
        ).scalars().all()
        return [str(t) for t in rows if t]
    except Exception:
        return []


async def _count_today_ai_posts(session: Optional[AsyncSession], now_kst: datetime) -> int:
    if session is None:
        return 0
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    start_of_day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        cnt = (
            await session.execute(
                select(func.count(CommunityBotLog.id))
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type == "ai_post")
                .where(CommunityBotLog.created_at >= start_of_day)
            )
        ).scalar_one()
        return int(cnt or 0)
    except Exception:
        return 0


async def _last_ai_post_time(session: Optional[AsyncSession]) -> Optional[datetime]:
    if session is None:
        return None
    try:
        dt = (
            await session.execute(
                select(CommunityBotLog.created_at)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type == "ai_post")
                .order_by(CommunityBotLog.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if dt is None:
            return None
        return dt.astimezone(KST) if dt.tzinfo else dt.replace(tzinfo=KST)
    except Exception:
        return None


async def _safe_log(session: Optional[AsyncSession], row: CommunityBotLog) -> None:
    if session is None:
        return
    try:
        session.add(row)
        await session.commit()
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] log write skipped ({type(exc).__name__})")
        try:
            await session.rollback()
        except Exception:
            pass


async def evaluate_event_value(
    event: CuratableEvent,
    recent_ai_titles: Sequence[str],
    now_kst: datetime,
    *,
    allowed_categories: Optional[Sequence[CategorySpec]] = None,
    post_threshold: int = POST_SCORE_THRESHOLD,
    push_threshold: int = PUSH_SCORE_THRESHOLD,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[Dict[str, Any]]:
    cat_specs = tuple(allowed_categories) if allowed_categories else tuple(CategorySpec(n) for n in ALLOWED_CATEGORIES)
    allowed_names = tuple(c.name for c in cat_specs)
    default_cat = "정보게시판" if "정보게시판" in allowed_names else allowed_names[0]
    cat_block = format_category_prompt_block(cat_specs)
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    recent_block = "\n".join(f"- {t}" for t in recent_ai_titles[:8]) if recent_ai_titles else "- 없음"
    user_prompt = (
        f"[현재 시각]\n- {local.strftime('%Y-%m-%d %H:%M KST')}\n\n"
        f"[최근 발행한 횃불이 AI 글]\n{recent_block}\n\n"
        f"[허용 카테고리 (반드시 이 목록에서만 선택)]\n{cat_block}\n\n"
        f"[평가 대상 이벤트]\n"
        f"- 출처: {event.source_type} ({event.writer}, {event.date_str})\n"
        f"- 분류: {event.category_hint}\n"
        f"- 제목: {event.title}\n"
        f"- 내용 발췌: {event.body[:600]}\n"
    )
    try:
        raw = await llm_fn(EVAL_SYSTEM_PROMPT, user_prompt, 0.2)
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] eval llm failed ({type(exc).__name__})")
        return None

    parsed = _parse_json_obj(raw)
    if not parsed:
        return None

    target_scope = _clamp_int(parsed.get("target_scope"), 0, 30)
    urgency = _clamp_int(parsed.get("urgency"), 0, 30)
    student_benefit = _clamp_int(parsed.get("student_benefit"), 0, 25)
    novelty = _clamp_int(parsed.get("novelty"), 0, 15)
    total = target_scope + urgency + student_benefit + novelty
    category = str(parsed.get("category") or default_cat).strip()
    if category not in allowed_names:
        category = default_cat

    return {
        "target_scope": target_scope,
        "urgency": urgency,
        "student_benefit": student_benefit,
        "novelty": novelty,
        "total": total,
        "decision": _decision_from_score(total, post_threshold=post_threshold, push_threshold=push_threshold),
        "category": category,
        "reason": str(parsed.get("reason") or "").strip()[:180],
        "rag_query": str(parsed.get("rag_query") or "").strip()[:160],
    }


async def compose_ai_post(
    event: CuratableEvent,
    evaluation: Dict[str, Any],
    verified_fact: Optional[str] = None,
    *,
    allowed_categories: Optional[Sequence[CategorySpec]] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[Dict[str, str]]:
    cat_specs = tuple(allowed_categories) if allowed_categories else tuple(CategorySpec(n) for n in ALLOWED_CATEGORIES)
    allowed_names = tuple(c.name for c in cat_specs)
    fact_block = verified_fact.strip() if verified_fact and verified_fact.strip() else "별도 RAG 조회 없음 (원문 범위 안에서만 작성)"
    user_prompt = (
        f"[권장 카테고리]\n- {evaluation['category']} (허용: {list(allowed_names)})\n\n"
        f"[원문 이벤트]\n"
        f"- 출처: {event.writer} ({event.date_str})\n"
        f"- 제목: {event.title}\n"
        f"- 본문 발췌: {event.body[:800]}\n\n"
        f"[확인된 공식 팩트]\n- {fact_block}\n"
    )
    try:
        raw = await llm_fn(COMPOSE_SYSTEM_PROMPT, user_prompt, 0.3)
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] compose llm failed ({type(exc).__name__})")
        return None

    parsed = _parse_json_obj(raw)
    if not parsed:
        return None

    category = str(parsed.get("category") or evaluation["category"]).strip()
    if category not in allowed_names:
        category = evaluation["category"]
    title = str(parsed.get("title") or "").strip()[:60]
    body = str(parsed.get("content") or "").strip()
    if not title or len(body) < 40:
        return None
    if _PROFANITY_RE.search(f"{title}\n{body}") or _NONEXISTENT_FACILITY_RE.search(f"{title}\n{body}"):
        return None

    ref_block = build_reference_block(event)
    full_content = f"{body}\n\n{ref_block}" if ref_block else body
    return {"category": category, "title": title, "content": full_content}


async def compose_roundup_post(
    theme_name: str,
    board_category: str,
    events: Sequence[CuratableEvent],
    verified_fact: Optional[str] = None,
    *,
    allowed_categories: Optional[Sequence[CategorySpec]] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[Dict[str, str]]:
    cat_specs = tuple(allowed_categories) if allowed_categories else tuple(CategorySpec(n) for n in ALLOWED_CATEGORIES)
    allowed_names = tuple(c.name for c in cat_specs)
    fact_block = verified_fact.strip() if verified_fact and verified_fact.strip() else "별도 RAG 조회 없음 (원문 범위 안에서만 작성)"
    items_text = "\n\n".join(
        f"[{i}] {ev.title} ({ev.writer}, {ev.date_str})\n- 발췌: {ev.body[:400]}"
        for i, ev in enumerate(events, 1)
    )
    user_prompt = (
        f"[테마]\n- {theme_name} (권장 카테고리: {board_category}, 허용: {list(allowed_names)}, 총 {len(events)}건)\n\n"
        f"[묶음 공지 목록]\n{items_text}\n\n"
        f"[확인된 공식 팩트]\n- {fact_block}\n"
    )
    try:
        raw = await llm_fn(ROUNDUP_SYSTEM_PROMPT, user_prompt, 0.3)
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] roundup llm failed ({type(exc).__name__})")
        return None

    parsed = _parse_json_obj(raw)
    if not parsed:
        return None

    category = str(parsed.get("category") or board_category).strip()
    if category not in allowed_names:
        category = board_category
    title = str(parsed.get("title") or "").strip()[:60]
    body = str(parsed.get("content") or "").strip()
    if not title or len(body) < 60:
        return None
    if _PROFANITY_RE.search(f"{title}\n{body}") or _NONEXISTENT_FACILITY_RE.search(f"{title}\n{body}"):
        return None

    ref_block = build_multi_reference_block(events)
    full_content = f"{body}\n\n{ref_block}" if ref_block else body
    return {"category": category, "title": title, "content": full_content}


async def run_ai_curation_cycle(
    session: Optional[AsyncSession],
    now_kst: Optional[datetime] = None,
    *,
    portal_client: Optional[PortalCommunityClient] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    rag_fn: Optional[RagLookupFn] = lookup_inu_fact,
    dry_run: Optional[bool] = None,
    force: bool = False,
) -> Dict[str, Any]:
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    is_dry = settings.COMMUNITY_BOT_DRY_RUN if dry_run is None else dry_run

    client = portal_client or PortalCommunityClient()
    runtime_cfg = await load_runtime_config(client)
    policy = runtime_cfg.policy

    if not force and not is_within_active_hours(local.hour, policy.ai_active_start_hour, policy.ai_active_end_hour):
        return {"status": "skipped_quiet_hours"}

    if not force:
        if not runtime_cfg.flags.get("aiPostEnabled", False):
            return {"status": "skipped_feature_flag_disabled"}
        today_count = await _count_today_ai_posts(session, local)
        if today_count >= policy.ai_daily_post_limit:
            return {"status": "skipped_daily_limit", "today": today_count}

    if not runtime_cfg.ai_categories:
        return {"status": "skipped_no_allowed_categories"}

    events = await collect_curatable_events(local)
    evaluated_keys = await _load_evaluated_keys(session)
    candidates = [e for e in events if e.seed_key not in evaluated_keys]
    if not candidates:
        return {"status": "skipped_no_new_events"}

    last_post_dt = await _last_ai_post_time(session)

    # 1) 묶음 비교 정리(ROUNDUP) 우선 시도
    resolved_themes = resolve_roundup_themes(runtime_cfg)
    cluster = find_roundup_cluster(candidates, themes=resolved_themes) if resolved_themes else None
    if cluster is not None:
        theme_name, board_cat, default_rag, group_events = cluster
        if not force and last_post_dt is not None:
            elapsed_min = (local - last_post_dt).total_seconds() / 60.0
            if elapsed_min < policy.ai_min_gap_minutes:
                return {"status": "skipped_min_gap", "elapsed_minutes": round(elapsed_min, 1), "theme": theme_name}

        verified_fact = await rag_fn(default_rag) if (rag_fn is not None and default_rag) else None
        composed_roundup = await compose_roundup_post(
            theme_name,
            board_cat,
            group_events,
            verified_fact=verified_fact,
            allowed_categories=runtime_cfg.ai_categories,
            llm_fn=llm_fn,
        )
        if composed_roundup is not None:
            created_post_id: Optional[int] = None
            if not is_dry:
                created_post_id = await client.create_post(
                    persona_code=OFFICIAL_AI_BOT_CODE,
                    category=composed_roundup["category"],
                    title=composed_roundup["title"],
                    content=composed_roundup["content"],
                    anonymous=False,
                )
                if created_post_id is None:
                    return {"status": "publish_failed", "mode": "ROUNDUP", "theme": theme_name}

                primary = group_events[0]
                await _safe_log(
                    session,
                    CommunityBotLog(
                        action_type="ai_post",
                        persona_code=OFFICIAL_AI_BOT_CODE,
                        seed_type="ROUNDUP",
                        seed_key=primary.seed_key,
                        created_post_id=created_post_id,
                        title=composed_roundup["title"][:255],
                        content=composed_roundup["content"],
                        dry_run=False,
                        created_at=local,
                    ),
                )
                for extra in group_events[1:]:
                    await _safe_log(
                        session,
                        CommunityBotLog(
                            action_type="ai_eval",
                            persona_code=OFFICIAL_AI_BOT_CODE,
                            seed_type="ROUNDUP_INCLUDED",
                            seed_key=extra.seed_key,
                            created_post_id=created_post_id,
                            title=extra.title[:255],
                            content=f"included_in={primary.seed_key}",
                            dry_run=False,
                            created_at=local,
                        ),
                    )
            logger.info(
                f"[AI_CURATOR] roundup dry_run={is_dry} theme={theme_name} count={len(group_events)} "
                f"postId={created_post_id} rag={bool(verified_fact)}"
            )
            return {
                "status": "ok",
                "dry_run": is_dry,
                "decision": "ROUNDUP",
                "theme": theme_name,
                "included_keys": [e.seed_key for e in group_events],
                "post_id": created_post_id,
                "category": composed_roundup["category"],
                "title": composed_roundup["title"],
                "content": composed_roundup["content"],
            }

    # 2) 단독 속보 평가 (소수 대상은 사전 차단)
    recent_titles = await _load_recent_ai_titles(session, local)
    evaluated_summary: List[Dict[str, Any]] = []

    for event in candidates[:MAX_EVAL_PER_CYCLE]:
        if _is_narrow_audience(event):
            evaluated_summary.append({"seed_key": event.seed_key, "score": 0, "decision": "SKIP_NARROW", "reason": "소수 대상 단독 발행 제외"})
            if not is_dry:
                await _safe_log(
                    session,
                    CommunityBotLog(
                        action_type="ai_eval",
                        persona_code=OFFICIAL_AI_BOT_CODE,
                        seed_type="SKIP_NARROW",
                        seed_key=event.seed_key,
                        title=event.title[:255],
                        content="소수/단일학과 대상 단독 발행 제외",
                        dry_run=False,
                        created_at=local,
                    ),
                )
            continue

        evaluation = await evaluate_event_value(
            event,
            recent_titles,
            local,
            allowed_categories=runtime_cfg.ai_categories,
            post_threshold=policy.ai_post_score_threshold,
            push_threshold=policy.ai_push_score_threshold,
            llm_fn=llm_fn,
        )
        if evaluation is None:
            continue

        total = int(evaluation["total"])
        decision = str(evaluation["decision"])
        evaluated_summary.append({"seed_key": event.seed_key, "score": total, "decision": decision, "reason": evaluation["reason"]})

        if decision == "SKIP":
            if not is_dry:
                await _safe_log(
                    session,
                    CommunityBotLog(
                        action_type="ai_eval",
                        persona_code=OFFICIAL_AI_BOT_CODE,
                        seed_type="SKIP",
                        seed_key=event.seed_key,
                        title=event.title[:255],
                        content=f"score={total} {evaluation['reason']}",
                        dry_run=False,
                        created_at=local,
                    ),
                )
            continue

        if not force and last_post_dt is not None and total < URGENT_BYPASS_SCORE:
            elapsed_min = (local - last_post_dt).total_seconds() / 60.0
            if elapsed_min < policy.ai_min_gap_minutes:
                return {
                    "status": "skipped_min_gap",
                    "elapsed_minutes": round(elapsed_min, 1),
                    "evaluated": evaluated_summary,
                }

        rag_query = evaluation.get("rag_query") or _auto_rag_query_for_event(event)
        verified_fact = await rag_fn(rag_query) if (rag_fn is not None and rag_query) else None

        composed = await compose_ai_post(
            event,
            evaluation,
            verified_fact=verified_fact,
            allowed_categories=runtime_cfg.ai_categories,
            llm_fn=llm_fn,
        )
        if composed is None:
            continue

        created_post_id = None
        if not is_dry:
            created_post_id = await client.create_post(
                persona_code=OFFICIAL_AI_BOT_CODE,
                category=composed["category"],
                title=composed["title"],
                content=composed["content"],
                anonymous=False,
            )
            if created_post_id is None:
                return {"status": "publish_failed", "seed_key": event.seed_key, "evaluated": evaluated_summary}

            await _safe_log(
                session,
                CommunityBotLog(
                    action_type="ai_post",
                    persona_code=OFFICIAL_AI_BOT_CODE,
                    seed_type=decision,
                    seed_key=event.seed_key,
                    created_post_id=created_post_id,
                    title=composed["title"][:255],
                    content=composed["content"],
                    dry_run=False,
                    created_at=local,
                ),
            )
        logger.info(
            f"[AI_CURATOR] published dry_run={is_dry} force={force} decision={decision} "
            f"score={total} postId={created_post_id} key={event.seed_key} rag={bool(verified_fact)}"
        )
        return {
            "status": "ok",
            "dry_run": is_dry,
            "decision": decision,
            "score": total,
            "reason": evaluation["reason"],
            "seed_key": event.seed_key,
            "post_id": created_post_id,
            "category": composed["category"],
            "title": composed["title"],
            "content": composed["content"],
            "evaluated": evaluated_summary,
        }

    return {"status": "skipped_low_score", "evaluated": evaluated_summary}
