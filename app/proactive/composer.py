"""학과·학년·관심사 매칭 및 학칙 교차 조사 기반 선톡·아침 브리핑 생성기."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Sequence, Tuple, TypeVar

from pydantic import BaseModel, Field

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.crawler.extractor import clean_notice_title
from app.crawler.k2web_registry import is_grad_or_ipsi_url
from app.db.models import AgentOpenLoop, AgentProfile, NoticeStructuredCache
from app.proactive.open_loops import format_dday

_T = TypeVar("_T")
_LEADING_TAGS_RE = re.compile(r"^(?:\[[^\]]{1,20}\]\s*)+")
_SINGLE_LEADING_TAG_RE = re.compile(r"^\[([^\]]{1,20})\]\s*")
_GRAD_INTEREST_TAGS = frozenset({"대학원", "진학", "석사", "박사"})
_IPSI_INTEREST_TAGS = frozenset({"입학", "입시", "편입"})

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
_URGENT_UPDATE_KEYWORDS = ("연장", "변경", "취소", "정정")
BRIEFING_COALESCE_WINDOW_MINUTES = 30


@dataclass(frozen=True)
class DeliveryMatchDecision:
    tier: DeliveryTier
    reasons: Tuple[str, ...] = ()
    memory_hint: Optional[str] = None


class ComposedProactive(BaseModel):
    title: str
    body: str
    cards: List[Dict[str, Any]] = Field(default_factory=list)
    actions: List[Dict[str, Any]] = Field(default_factory=list)
    topic_tags: List[str] = Field(default_factory=list)


def dedup_title_key(title: str) -> str:
    """선행 말머리([학사], [안내] 등)와 공백을 제거한 중복 비교용 제목 키를 반환한다."""
    cleaned = clean_notice_title(title or "")
    stripped = _LEADING_TAGS_RE.sub("", cleaned).strip()
    return re.sub(r"\s+", "", stripped or cleaned).lower()


def deduplicate_by_title(items: Sequence[_T]) -> List[_T]:
    """정규화된 제목 키 기준으로 순서를 유지하며 중복 항목을 제거한다."""
    seen: set[str] = set()
    out: List[_T] = []
    for item in items:
        key = dedup_title_key(getattr(item, "title", "") or "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        out.append(item)
    return out


def _format_notice_bullet(cat_ko: str, raw_title: str) -> str:
    """공지 제목의 선행 말머리와 카테고리 태그 중복([학사] [학사], [학사] [안내])을 방지해 포맷한다."""
    cleaned = clean_notice_title(sanitize_text(raw_title))
    m = _SINGLE_LEADING_TAG_RE.match(cleaned)
    if m:
        body = cleaned[m.end():].strip()
        if body:
            return f"· [{cat_ko}] {body}"
    return f"· [{cat_ko}] {cleaned}"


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


def _is_just_before_briefing(
    profile: AgentProfile,
    now_kst: datetime,
    window_minutes: int = BRIEFING_COALESCE_WINDOW_MINUTES,
) -> bool:
    """아침 브리핑 예정 시각 직전(window_minutes 이내)인지 판정한다."""
    if not getattr(profile, "briefing_enabled", False):
        return False
    raw_time = (getattr(profile, "briefing_time", None) or "").strip()
    parts = raw_time.split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return False
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return False
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    diff_min = (h * 60 + m) - (local.hour * 60 + local.minute)
    return 0 < diff_min <= window_minutes


def evaluate_delivery_match(
    notice: NoticeStructuredCache,
    profile: AgentProfile,
    now_kst: datetime,
    *,
    memory_hint: Optional[str] = None,
) -> DeliveryMatchDecision:
    """공지와 학생 프로필·기억을 비교해 발송 티어와 개인화 판단 근거를 함께 반환한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)

    if notice.deadline_at is not None:
        dl = notice.deadline_at if notice.deadline_at.tzinfo else notice.deadline_at.replace(tzinfo=KST)
        if dl < local:
            return DeliveryMatchDecision("ignore")

    target_depts = list(notice.target_departments or [])
    if not _dept_matches(target_depts, profile.department):
        return DeliveryMatchDecision("ignore")

    grades = list(notice.target_grades or [])
    est: Optional[int] = None
    if grades:
        est = estimate_grade(profile.admission_year, local.year)
        if est is None or est not in grades:
            return DeliveryMatchDecision("ignore")

    clean_memory_hint = sanitize_text(memory_hint).strip()[:60] if (memory_hint and memory_hint.strip()) else None
    dept_targeted = bool(target_depts)
    cat_ko = _CATEGORY_KO.get(notice.category, "일반")
    interests = {t.strip().lower() for t in (profile.interest_tags or []) if t.strip()}

    # 대학원·입시 공지는 명시적 관심 태그 또는 대화 장기 기억이 있을 때만 학부생에게 노출한다.
    notice_source = str(getattr(notice, "source", "") or "")
    url_kind = is_grad_or_ipsi_url(getattr(notice, "url", "") or "")
    is_grad_notice = (notice_source == "grad") or (url_kind == "grad")
    is_ipsi_notice = (notice_source == "family_ipsi") or (url_kind == "ipsi")
    if is_grad_notice and not clean_memory_hint and not (_GRAD_INTEREST_TAGS & interests):
        return DeliveryMatchDecision("ignore")
    if is_ipsi_notice and not clean_memory_hint and not (_IPSI_INTEREST_TAGS & interests):
        return DeliveryMatchDecision("ignore")

    interest_hit = (cat_ko.lower() in interests) or (notice.category.lower() in interests)
    near_deadline = False
    dday: Optional[str] = None
    if notice.deadline_at is not None:
        dl = notice.deadline_at if notice.deadline_at.tzinfo else notice.deadline_at.replace(tzinfo=KST)
        near_deadline = dl <= local + timedelta(days=7)
        dday = format_dday(dl, local)

    reasons: List[str] = []
    if dept_targeted and profile.department:
        reasons.append(f"{sanitize_text(profile.department)} 대상")
    if grades and est is not None:
        reasons.append(f"{est}학년 대상")
    if interest_hit:
        reasons.append(f"관심 분야({cat_ko})")
    if near_deadline and dday:
        reasons.append(f"마감 {dday}")
    if bool(getattr(notice, "is_result_notice", False)):
        reasons.append("결과 발표")

    actionable = bool(getattr(notice, "actionable", False))
    is_result = bool(getattr(notice, "is_result_notice", False))
    has_urgent_update = any(kw in (notice.title or "") for kw in _URGENT_UPDATE_KEYWORDS)

    rule_immediate = (
        actionable
        and (notice.urgency == "HIGH" or near_deadline)
        and (dept_targeted or interest_hit or (notice.category == "ACADEMIC" and notice.urgency == "HIGH"))
    )
    memory_immediate = bool(clean_memory_hint) and (actionable or is_result)

    if rule_immediate or memory_immediate:
        # 브리핑 직전 30분 안의 비긴급 일반 공지는 아침 브리핑에 합쳐 중복 푸시를 줄인다.
        if (
            _is_just_before_briefing(profile, local)
            and not near_deadline
            and not is_result
            and not clean_memory_hint
            and not has_urgent_update
        ):
            return DeliveryMatchDecision("briefing", tuple(reasons), clean_memory_hint)
        return DeliveryMatchDecision("immediate", tuple(reasons), clean_memory_hint)

    if dept_targeted or interest_hit or (notice.category in ("ACADEMIC", "SCHOLARSHIP") and actionable):
        return DeliveryMatchDecision("briefing", tuple(reasons), clean_memory_hint)

    return DeliveryMatchDecision("ignore")


def classify_delivery_tier(
    notice: NoticeStructuredCache,
    profile: AgentProfile,
    now_kst: datetime,
) -> DeliveryTier:
    """공지를 3단계 엄격 기준으로 분류한다: immediate(즉시 선톡) | briefing(아침 브리핑 합산) | ignore(미발송)."""
    return evaluate_delivery_match(notice, profile, now_kst).tier


def _format_reason_lead(decision: DeliveryMatchDecision) -> str:
    """판단 근거(기억·학과·학년·관심사·마감)를 자연스러운 1문장으로 조합한다."""
    reason_list = list(decision.reasons)
    if decision.memory_hint:
        if reason_list:
            return f"지난번에 이야기하신 '{decision.memory_hint}'과 관련 있고, {', '.join(reason_list[:2])}이라 먼저 알려드려요."
        return f"지난번에 이야기하신 '{decision.memory_hint}' 관련 공지가 올라왔어요."
    if not reason_list:
        return ""
    if len(reason_list) == 1:
        return f"{reason_list[0]} 공지라 먼저 알려드려요."
    return f"{', '.join(reason_list[:2])} 조건에 해당해 먼저 알려드려요."


def personalize_notice_alert(
    base: ComposedProactive,
    notice: NoticeStructuredCache,
    decision: DeliveryMatchDecision,
) -> ComposedProactive:
    """공용 초안(base)을 변경하지 않고 유저별 판단 근거가 담긴 선톡을 반환한다."""
    lead = _format_reason_lead(decision)
    short_reason = (
        f"근거: {decision.memory_hint}"
        if decision.memory_hint
        else (", ".join(decision.reasons[:2]) if decision.reasons else "")
    )
    if not lead and not short_reason:
        return base

    body = f"{lead}\n{base.body}" if lead else base.body
    new_cards: List[Dict[str, Any]] = []
    for idx, card in enumerate(base.cards):
        copied_card = dict(card)
        if idx == 0 and isinstance(card.get("items"), list) and card["items"]:
            items = [dict(it) for it in card["items"]]
            orig_sub = str(items[0].get("subtitle") or "").strip()
            if short_reason:
                items[0]["subtitle"] = f"{short_reason} · {orig_sub}" if orig_sub else short_reason
            copied_card["items"] = items
        new_cards.append(copied_card)

    return ComposedProactive(
        title=base.title,
        body=body,
        cards=new_cards,
        actions=list(base.actions),
        topic_tags=list(base.topic_tags),
    )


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
    top_notices = deduplicate_by_title(notices)[:3]
    top_loops = deduplicate_by_title(open_loops or [])[:3]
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
            loop_lines.append(f"· {prefix}{clean_notice_title(sanitize_text(lp.title))}")
        if loop_lines:
            sections.append("놓치지 말아야 할 마감\n" + "\n".join(loop_lines))
    if top_notices:
        notice_lines = [
            _format_notice_bullet(_CATEGORY_KO.get(n.category, "일반"), n.title)
            for n in top_notices
        ]
        sections.append("챙겨볼 공지\n" + "\n".join(notice_lines))

    cards: List[Dict[str, Any]] = []
    if top_notices:
        cards.append({
            "card_type": "LIST_CARD",
            "title": "오늘 챙겨볼 공지",
            "items": [
                {
                    "title": clean_notice_title(n.title),
                    "subtitle": clean_notice_title(n.summary or ""),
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
        clean_lp_title = clean_notice_title(top_loops[0].title)
        actions.append({
            "type": "PROMPT",
            "label": "마감 체크리스트 확인",
            "prompt": f"'{clean_lp_title}' 준비물과 신청 절차 알려줘",
        })

    return ComposedProactive(
        title=title,
        body="\n\n".join(sections),
        cards=cards,
        actions=actions,
        topic_tags=["MORNING_BRIEF", "브리핑"],
    )
