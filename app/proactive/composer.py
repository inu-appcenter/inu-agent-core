"""학과·학년·관심사 매칭 및 학칙 교차 조사 기반 선톡·아침 브리핑 생성기."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.db.models import AgentOpenLoop, AgentProfile, NoticeStructuredCache
from app.proactive.open_loops import format_dday

KST = timezone(timedelta(hours=9))
KnowledgeFn = Callable[[str], Awaitable[Optional[str]]]

_CATEGORY_KO = {
    "SCHOLARSHIP": "장학",
    "ACADEMIC": "학사",
    "EXTRACURRICULAR": "비교과",
    "JOB": "취업",
    "DORM": "기숙사",
    "GENERAL": "일반",
}
_RULE_CHECK_CATEGORIES = {"SCHOLARSHIP", "ACADEMIC", "DORM"}


class ComposedProactive(BaseModel):
    title: str
    body: str
    cards: List[Dict[str, Any]] = Field(default_factory=list)
    actions: List[Dict[str, Any]] = Field(default_factory=list)
    topic_tags: List[str] = Field(default_factory=list)


def estimate_grade(admission_year: Optional[int], current_year: int) -> Optional[int]:
    if not admission_year or admission_year > current_year or admission_year < 1990:
        return None
    return min(4, max(1, current_year - admission_year + 1))


def _dept_matches(target_depts: List[str], user_dept: Optional[str]) -> bool:
    if not target_depts:
        return True
    if not user_dept:
        return False
    u = user_dept.strip().lower().replace(" ", "")
    return any(t.strip().lower().replace(" ", "") in u or u in t.strip().lower().replace(" ", "") for t in target_depts if t.strip())


DeliveryTier = Literal["immediate", "briefing", "ignore"]


def classify_delivery_tier(
    notice: NoticeStructuredCache,
    profile: AgentProfile,
    now_kst: datetime,
) -> DeliveryTier:
    """공지를 3단계 엄격 기준으로 분류한다: immediate(즉시 선톡) | briefing(아침 브리핑 합산) | ignore(미발송)."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)

    if notice.deadline_at is not None:
        dl = notice.deadline_at if notice.deadline_at.tzinfo else notice.deadline_at.replace(tzinfo=KST)
        if dl < local:
            return "ignore"

    target_depts = list(notice.target_departments or [])
    if not _dept_matches(target_depts, profile.department):
        return "ignore"

    grades = list(notice.target_grades or [])
    if grades:
        est = estimate_grade(profile.admission_year, local.year)
        if est is None or est not in grades:
            return "ignore"

    dept_targeted = bool(target_depts)
    cat_ko = _CATEGORY_KO.get(notice.category, "일반")
    interests = {t.strip().lower() for t in (profile.interest_tags or []) if t.strip()}
    interest_hit = (cat_ko.lower() in interests) or (notice.category.lower() in interests)
    near_deadline = False
    if notice.deadline_at is not None:
        dl = notice.deadline_at if notice.deadline_at.tzinfo else notice.deadline_at.replace(tzinfo=KST)
        near_deadline = dl <= local + timedelta(days=7)

    # 1) 즉시 선톡: 학생 행동이 필요하고(actionable), 긴급 또는 7일 내 마감이며, 개인 타깃이 정밀 일치할 때만
    if (
        bool(getattr(notice, "actionable", False))
        and (notice.urgency == "HIGH" or near_deadline)
        and (dept_targeted or interest_hit or (notice.category == "ACADEMIC" and notice.urgency == "HIGH"))
    ):
        return "immediate"

    # 2) 아침 브리핑 합산: 즉시 푸시는 생략하고 캐시해 아침 브리핑에 묶어 전달
    if dept_targeted or interest_hit or (
        notice.category in ("ACADEMIC", "SCHOLARSHIP") and bool(getattr(notice, "actionable", False))
    ):
        return "briefing"

    # 3) 전교생 일반 홍보·설문·비관련 공지 -> 미발송(검색 인덱스에 저장만)
    return "ignore"


def matches_profile(notice: NoticeStructuredCache, profile: AgentProfile, now_kst: datetime) -> bool:
    """하위 호환 헬퍼: 즉시 선톡 또는 아침 브리핑 대상이면 True."""
    return classify_delivery_tier(notice, profile, now_kst) != "ignore"


async def compose_notice_alert(
    notice: NoticeStructuredCache,
    knowledge_fn: Optional[KnowledgeFn] = None,
) -> ComposedProactive:
    """공지 1건에 대한 공통 선톡 초안(학과·학년 단위 팬아웃 가능)을 생성한다."""
    cat_ko = _CATEGORY_KO.get(notice.category, "일반")
    lines = [sanitize_text(notice.summary or notice.title)]

    if notice.deadline_at is not None:
        dl = notice.deadline_at.astimezone(KST) if notice.deadline_at.tzinfo else notice.deadline_at.replace(tzinfo=KST)
        lines.append(f"마감: {dl.month}/{dl.day} {dl.strftime('%H:%M')}")
    if notice.required_docs:
        lines.append("준비물: " + ", ".join(sanitize_text(d) for d in notice.required_docs[:5]))

    if knowledge_fn is not None and notice.category in _RULE_CHECK_CATEGORIES:
        try:
            note = await knowledge_fn(f"{cat_ko} 규정 {notice.title}")
            if note and note.strip():
                lines.append("관련 규정: " + sanitize_text(note.strip())[:180])
        except Exception as exc:
            logger.warning(f"[PROACTIVE] knowledge cross-check skipped ({type(exc).__name__})")

    title = f"[{cat_ko}] {sanitize_text(notice.title)[:38]}"
    body = "\n".join(lines)

    actions: List[Dict[str, Any]] = [
        {"type": "PROMPT", "label": "자격 요건 자세히 묻기", "prompt": f"'{notice.title}' 공지의 자격 요건과 신청 방법 알려줘"},
        {"type": "PROMPT", "label": "마감 리마인더 등록", "prompt": f"'{notice.title}' 마감 전날 알려줘"},
    ]
    if notice.url:
        actions.append({"type": "LINK", "label": "원문 열기", "url": notice.url})

    card_items = [{"title": notice.title, "subtitle": notice.summary or "", "tag": cat_ko, "link": notice.url or None}]
    cards = [{"card_type": "LIST_CARD", "title": f"{cat_ko} 맞춤 공지", "items": card_items}]

    return ComposedProactive(
        title=title,
        body=body,
        cards=cards,
        actions=actions,
        topic_tags=[notice.category, cat_ko],
    )


def compose_morning_briefing(
    profile: AgentProfile,
    notices: List[NoticeStructuredCache],
    schedules: List[Dict[str, str]],
    weather: Optional[str],
    now_kst: datetime,
    memories: Optional[List[str]] = None,
    open_loops: Optional[List[AgentOpenLoop]] = None,
) -> Optional[ComposedProactive]:
    """오늘 일정·날씨·맞춤 공지·마감 임박 항목이 모두 비어 있으면 None을 반환해 불필요한 알림을 막는다."""
    top_notices = notices[:3]
    top_loops = (open_loops or [])[:3]
    if not top_notices and not top_loops and not schedules and not (weather and weather.strip()):
        return None

    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    title = f"{local.month}/{local.day} 아침 브리핑"
    sections: List[str] = []

    if weather and weather.strip():
        sections.append(f"날씨: {sanitize_text(weather.strip())[:80]}")
    if schedules:
        sched_lines = [f"· {sanitize_text(str(s.get('title') or ''))}" for s in schedules[:4] if s.get("title")]
        if sched_lines:
            sections.append("오늘 일정\n" + "\n".join(sched_lines))
    if top_loops:
        loop_lines = []
        for lp in top_loops:
            dday = format_dday(lp.deadline_at, local)
            prefix = f"[{dday}] " if dday else ""
            loop_lines.append(f"· {prefix}{sanitize_text(lp.title)}")
        if loop_lines:
            sections.append("놓치지 말아야 할 마감\n" + "\n".join(loop_lines))
    if top_notices:
        notice_lines = [f"· [{_CATEGORY_KO.get(n.category, '일반')}] {sanitize_text(n.title)}" for n in top_notices]
        sections.append("챙겨볼 공지\n" + "\n".join(notice_lines))
    if memories:
        mem_hint = sanitize_text(str(memories[0]).strip())[:80]
        if mem_hint:
            sections.append(f"참고 메모: {mem_hint}")

    cards: List[Dict[str, Any]] = []
    if top_notices:
        cards.append({
            "card_type": "LIST_CARD",
            "title": "오늘 챙겨볼 공지",
            "items": [
                {
                    "title": n.title,
                    "subtitle": n.summary or "",
                    "tag": _CATEGORY_KO.get(n.category, "일반"),
                    "link": n.url or None,
                }
                for n in top_notices
            ],
        })

    actions: List[Dict[str, Any]] = [
        {"type": "PROMPT", "label": "오늘 일정 자세히 보기", "prompt": "오늘 내 시간표랑 학식 알려줘"},
    ]
    if top_loops:
        actions.append({
            "type": "PROMPT",
            "label": "마감 체크리스트 확인",
            "prompt": f"'{top_loops[0].title}' 준비물과 신청 절차 알려줘",
        })

    return ComposedProactive(
        title=title,
        body="\n\n".join(sections),
        cards=cards,
        actions=actions,
        topic_tags=["MORNING_BRIEF", "브리핑"],
    )
