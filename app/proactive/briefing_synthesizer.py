"""Prefix-Caching 기반 새벽 배치 LLM 아침 브리핑 합성기 (gemma-4-26B-A4B-it).

공통 블록(날짜·연휴·송도 날씨·학사일정·학식)을 프롬프트 앞단에 고정해 vLLM Prefix Caching
적중률을 높이고, LLM 장애 시 결정적 compose_morning_briefing으로 즉시 폴백한다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.db.models import AgentCampusSnapshot, AgentOpenLoop, AgentProfile, NoticeStructuredCache
from app.proactive.campus_calendar import CampusMilestone, HolidayContext, get_holiday_context, get_upcoming_milestones
from app.proactive.composer import ComposedProactive, compose_morning_briefing
from app.proactive.gpu_gate import batch_llm_slot
from app.proactive.nudge_guard import KST
from app.proactive.open_loops import format_dday

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)
BriefingLLMFn = Callable[[str, str], Awaitable[str]]

_SYSTEM_PROMPT = (
    "당신은 인천대학교 학생 전담 캠퍼스 비서 '에이전트'입니다. "
    "주어진 오늘의 캠퍼스 공통 정보와 학생 개인 맥락을 엮어, 놓치면 안 되는 일정·공지·마감을 "
    "담백하고 구체적인 한국어(3~5문장 또는 짧은 불릿)로 브리핑하고 바로 누를 수 있는 실행 버튼 2개를 제안하세요.\n"
    "말투는 자연스러운 해요체(~예요, ~해요, ~돼요, ~해 주세요)로 쓰고, ~습니다/입니다 체나 요청 문장에 억지로 ~해요를 붙이는 어색한 표현은 피하세요.\n"
    "과장 부사나 느낌표, 빈 인사는 쓰지 마세요. 사실에 없는 일정이나 조건을 지어내지 마세요.\n"
    '반드시 아래 JSON으로만 답하세요: {"body":"브리핑 본문","actions":[{"type":"PROMPT","label":"버튼명(12자 이내)","prompt":"질문"}]}'
)


def build_shared_prefix(
    now_kst: datetime,
    weather: Optional[str],
    schedules: Sequence[Dict[str, str]],
    cafeteria: Optional[str],
    holiday: Optional[HolidayContext] = None,
) -> str:
    """모든 유저 요청에서 바이트 단위로 동일한 공통 Prefix 블록을 만든다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    hctx = holiday or get_holiday_context(local)
    lines = [
        f"[공통 캠퍼스 컨텍스트 | {hctx.date_str} ({hctx.weekday_ko})]",
    ]
    if hctx.note:
        lines.append(f"- 연휴·요일 참고: {hctx.note}")
    lines.append(f"- 송도 날씨: {sanitize_text(weather) if weather else '정보 없음'}")
    if schedules:
        sched_summary = "; ".join(
            f"{sanitize_text(str(s.get('title') or ''))}({s.get('start', '')})"
            for s in schedules[:5]
            if s.get("title")
        )
        lines.append(f"- 오늘·다가오는 학사일정: {sched_summary or '없음'}")
    else:
        lines.append("- 오늘·다가오는 학사일정: 없음")
    lines.append(f"- 오늘 학생식당 중식: {sanitize_text(cafeteria) if cafeteria else '정보 없음'}")
    return "\n".join(lines)


def _format_snapshot_lines(snapshot: Optional[AgentCampusSnapshot], now_kst: datetime) -> List[str]:
    if snapshot is None:
        return []
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    weekday_idx = local.weekday()  # 0=월..6=일
    weekday_ko = ("월", "화", "수", "목", "금", "토", "일")[weekday_idx]
    weekday_en = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")[weekday_idx]
    lines: List[str] = []

    def _matches_today(raw_day: Any) -> bool:
        s = str(raw_day or "").strip().upper()
        if not s:
            return False
        if s[:1] == weekday_ko or s[:3] == weekday_en:
            return True
        if s.isdigit() and int(s) == weekday_idx:
            return True
        return False

    today_classes = [
        c
        for c in (snapshot.timetable_json or [])
        if isinstance(c, dict) and _matches_today(c.get("dayOfWeek") or c.get("day"))
    ]
    if today_classes:
        today_classes.sort(key=lambda c: str(c.get("startTime") or "99:99"))
        first = today_classes[0]
        room = f" ({first['room']})" if first.get("room") else ""
        lines.append(f"- 오늘 첫 수업: {first.get('startTime', '')} {sanitize_text(str(first.get('courseName', '')))}{room}")

    def _is_relevant_due(raw_due: Any, max_days: int = 7) -> bool:
        if not raw_due:
            return False
        s = str(raw_due).strip()[:10]
        try:
            due_d = datetime.fromisoformat(s).date()
        except ValueError:
            return True
        diff = (due_d - local.date()).days
        return -2 <= diff <= max_days

    pending_tasks = [
        t
        for t in (snapshot.lms_tasks_json or [])
        if isinstance(t, dict) and not t.get("submitted") and _is_relevant_due(t.get("dueAt"), 7)
    ]
    if pending_tasks:
        items = [
            f"{sanitize_text(str(t.get('courseName', '')))} '{sanitize_text(str(t.get('title', '')))}'({t.get('dueAt', '')})"
            for t in pending_tasks[:3]
        ]
        lines.append("- 미제출 LMS 과제: " + ", ".join(items))

    loans = [
        l
        for l in (snapshot.library_loans_json or [])
        if isinstance(l, dict) and l.get("dueDate") and _is_relevant_due(l.get("dueDate"), 5)
    ]
    if loans:
        items = [f"'{sanitize_text(str(l.get('title', '')))}'(반납 {l.get('dueDate')})" for l in loans[:3]]
        lines.append("- 대출 도서 반납: " + ", ".join(items))
    return lines


def build_user_suffix(
    profile: AgentProfile,
    notices: Sequence[NoticeStructuredCache],
    open_loops: Sequence[AgentOpenLoop],
    memories: Sequence[str],
    now_kst: datetime,
    milestones: Optional[Sequence[CampusMilestone]] = None,
    snapshot: Optional[AgentCampusSnapshot] = None,
    watch_highlights: Optional[Sequence[str]] = None,
) -> str:
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    lines = ["[학생 개인 컨텍스트]"]
    if profile.department:
        lines.append(f"- 학과: {sanitize_text(profile.department)}")
    if profile.admission_year:
        lines.append(f"- 입학년도: {profile.admission_year}학번")
    if profile.interest_tags:
        lines.append("- 관심 분야: " + ", ".join(sanitize_text(str(t)) for t in profile.interest_tags[:8]))

    snap_lines = _format_snapshot_lines(snapshot, local)
    lines.extend(snap_lines)

    if open_loops:
        lines.append("- 진행 중 마감:")
        for lp in open_loops[:4]:
            dday = format_dday(lp.deadline_at, local) or ""
            tag = f"[{dday}] " if dday else ""
            lines.append(f"  · {tag}{sanitize_text(lp.title)}")

    if notices:
        lines.append("- 맞춤 공지:")
        for n in notices[:4]:
            docs = f" (서류: {', '.join(n.required_docs[:3])})" if n.required_docs else ""
            lines.append(f"  · [{n.category}] {sanitize_text(n.title)}{docs}")

    if memories:
        lines.append("- 최근 기억·관심:")
        for m in memories[:5]:
            lines.append(f"  · {sanitize_text(m)[:120]}")

    if milestones:
        lines.append("- 이번 달 시즌 참고:")
        for ms in milestones[:2]:
            lines.append(f"  · {ms.title}: {ms.summary}")

    if watch_highlights:
        lines.append("- 감시·루틴 현황:")
        for wh in watch_highlights[:5]:
            lines.append(f"  · {sanitize_text(str(wh))[:160]}")

    return "\n".join(lines)


async def default_briefing_llm(system_prompt: str, user_prompt: str) -> str:
    import asyncio
    from app.core.config import settings
    from app.llm.client import llm_client

    async def _collect() -> str:
        parts: List[str] = []
        async for tok in llm_client.stream_chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=420,
            temperature=0.2,
        ):
            parts.append(tok)
        return "".join(parts)

    return await asyncio.wait_for(_collect(), timeout=float(settings.LLM_TIMEOUT_SECONDS))


async def synthesize_morning_briefing(
    profile: AgentProfile,
    notices: List[NoticeStructuredCache],
    schedules: List[Dict[str, str]],
    weather: Optional[str],
    now_kst: datetime,
    *,
    cafeteria: Optional[str] = None,
    memories: Optional[List[str]] = None,
    open_loops: Optional[List[AgentOpenLoop]] = None,
    snapshot: Optional[AgentCampusSnapshot] = None,
    watch_highlights: Optional[List[str]] = None,
    llm_fn: Optional[BriefingLLMFn] = None,
) -> Optional[ComposedProactive]:
    """Prefix-Caching 구조로 아침 브리핑을 합성한다. 실패 시 결정적 템플릿으로 폴백한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    hctx = get_holiday_context(local)
    milestones = get_upcoming_milestones(local, profile.interest_tags, limit=2)

    snap_lines = _format_snapshot_lines(snapshot, local)
    has_any_signal = bool(
        notices or open_loops or schedules or (weather and weather.strip()) or cafeteria or snap_lines or watch_highlights
    )
    if not has_any_signal:
        return None

    fallback = compose_morning_briefing(
        profile,
        notices,
        schedules,
        weather,
        local,
        memories=memories,
        open_loops=open_loops,
    )
    if fallback is None and (cafeteria or snap_lines or watch_highlights):
        title = f"{local.month}/{local.day} 아침 브리핑"
        parts = []
        if hctx.note:
            parts.append(hctx.note)
        if cafeteria:
            parts.append(f"오늘 학식 중식: {sanitize_text(cafeteria)}")
        parts.extend(snap_lines)
        if watch_highlights:
            parts.extend(sanitize_text(str(wh))[:160] for wh in watch_highlights[:3])
        fallback = ComposedProactive(
            title=title,
            body="\n".join(parts),
            cards=[],
            actions=[
                {"type": "PROMPT", "label": "오늘 일정 정리", "prompt": "오늘 챙겨야 할 학사 일정과 마감 정리해줘"},
                {"type": "PROMPT", "label": "최근 장학 공지", "prompt": "최근 장학금 공지 찾아줘"},
            ],
            topic_tags=["BRIEFING"],
        )

    if llm_fn is None:
        return fallback

    prefix = build_shared_prefix(local, weather, schedules, cafeteria, holiday=hctx)
    suffix = build_user_suffix(
        profile,
        notices,
        open_loops or [],
        memories or [],
        local,
        milestones=milestones,
        snapshot=snapshot,
        watch_highlights=watch_highlights,
    )
    user_prompt = f"{prefix}\n\n{suffix}"

    try:
        async with batch_llm_slot(local):
            raw_reply = await llm_fn(_SYSTEM_PROMPT, user_prompt)
        match = _JSON_BLOCK_RE.search(raw_reply or "")
        if not match:
            return fallback
        parsed = json.loads(match.group(0))
        body = sanitize_text(str(parsed.get("body") or "")).strip()
        if len(body) < 12:
            return fallback

        raw_actions = parsed.get("actions") if isinstance(parsed.get("actions"), list) else []
        actions: List[Dict[str, Any]] = []
        for act in raw_actions[:2]:
            if not isinstance(act, dict):
                continue
            label = str(act.get("label") or "").strip()[:24]
            prompt = str(act.get("prompt") or "").strip()[:160]
            if label and prompt:
                actions.append({"type": "PROMPT", "label": label, "prompt": prompt})
        if not actions and fallback is not None:
            actions = fallback.actions

        cards: List[Dict[str, Any]] = []
        if weather or cafeteria:
            details = []
            if weather:
                details.append({"label": "날씨", "value": sanitize_text(weather)[:40]})
            if cafeteria:
                details.append({"label": "학식 중식", "value": sanitize_text(cafeteria)[:60]})
            cards.append({"card_type": "METRIC_CARD", "title": f"{local.month}/{local.day} 캠퍼스 요약", "sub_details": details})
        if fallback is not None and fallback.cards:
            cards.extend(fallback.cards)

        return ComposedProactive(
            title=f"{local.month}/{local.day} 아침 브리핑",
            body=body[:1200],
            cards=cards[:2],
            actions=actions,
            topic_tags=["BRIEFING"],
        )
    except Exception as exc:
        logger.warning(f"[BRIEFING_LLM] fallback to template ({type(exc).__name__})")
        return fallback
