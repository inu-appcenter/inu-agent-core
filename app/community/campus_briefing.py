"""실시간 캠퍼스 브리핑 병렬 수집기 및 InuAiKnowledgeTool 공식 팩트 조회 헬퍼."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.community.campus_season import CampusSeasonContext, get_campus_season_context
from app.community.seed_picker import _WEEKDAY_KO, is_vacation_period
from app.core.logging import logger
from app.db.models import NoticeStructuredCache
from app.proactive.nudge_guard import KST
from app.proactive.portal_public_feed import (
    get_recent_council_notices,
    get_recent_portal_notices,
    get_songdo_weather,
    get_today_cafeteria,
    get_upcoming_campus_schedules,
)

_RAG_MAX_CHARS = 450


def _time_slot_ko(hour: int) -> str:
    if 0 <= hour < 6:
        return "새벽"
    if 6 <= hour < 11:
        return "아침"
    if 11 <= hour < 14:
        return "점심"
    if 14 <= hour < 18:
        return "오후"
    if 18 <= hour < 22:
        return "저녁"
    return "밤"


def _schedule_tense_label(start: str, end: str, today_iso: str) -> str:
    s = (start or "")[:10]
    e = (end or s)[:10]
    if s and e and s <= today_iso <= e:
        return "진행 중"
    if s and today_iso < s:
        return "예정"
    return "참고"


@dataclass
class LiveCampusBriefing:
    now_kst: datetime
    time_slot_ko: str
    is_vacation: bool
    weather: Optional[str] = None
    cafeteria: Optional[str] = None
    schedules: List[Dict[str, str]] = field(default_factory=list)
    portal_notices: List[Dict[str, str]] = field(default_factory=list)
    council_notices: List[Dict[str, str]] = field(default_factory=list)
    structured_notices: List[Dict[str, str]] = field(default_factory=list)
    recent_post_titles: List[str] = field(default_factory=list)
    season_context: Optional[CampusSeasonContext] = None

    def has_fact_sources(self) -> bool:
        return bool(
            self.weather
            or self.cafeteria
            or self.schedules
            or self.portal_notices
            or self.council_notices
            or self.structured_notices
        )

    def to_prompt_block(self) -> str:
        local = self.now_kst.astimezone(KST) if self.now_kst.tzinfo else self.now_kst.replace(tzinfo=KST)
        today_iso = local.date().isoformat()
        weekday = _WEEKDAY_KO[local.weekday()]
        period = "방학 중" if self.is_vacation else "학기 중"

        lines: List[str] = [
            f"[실시간 캠퍼스 현황 | {today_iso} ({weekday}) {local.strftime('%H:%M')} · {self.time_slot_ko} · {period}]",
            f"- 송도 날씨: {self.weather or '조회 결과 없음'}",
            f"- 오늘 학생식당 중식: {self.cafeteria or '조회 결과 없음'}",
        ]

        if self.season_context is not None:
            sc = self.season_context
            lines.append("")
            lines.append("[현재 캠퍼스 시즌 맥락]")
            lines.append(f"- 시기: {sc.season_label} ({sc.period_key})")
            lines.append(f"- 요즘 학생 주요 화제: {', '.join(sc.themes)}")
            if sc.board_hints:
                lines.append("- 게시판별 시즌 포인트:")
                for bname, bhint in sc.board_hints.items():
                    lines.append(f"  * {bname}: {bhint}")
            lines.append(f"- 주의: {sc.caution}")

        if self.schedules:
            lines.append("- 학사일정:")
            for s in self.schedules[:6]:
                title = str(s.get("title") or "").strip()
                start = str(s.get("start") or "")
                end = str(s.get("end") or start)
                tense = _schedule_tense_label(start, end, today_iso)
                lines.append(f"  * [{tense}] {title} ({start}~{end})")
        else:
            lines.append("- 학사일정: 현재/향후 14일 내 등록된 일정 없음")

        if self.portal_notices:
            lines.append("- 최근 학교 공지:")
            for n in self.portal_notices[:4]:
                cat = n.get("category") or "공지"
                date_str = n.get("createDate") or ""
                lines.append(f"  * [notice:{n.get('id') or 'latest'}] ({cat}, {date_str}) {n.get('title')}")
        else:
            lines.append("- 최근 학교 공지: 없음")

        if self.council_notices:
            lines.append("- 최근 총학생회 공지:")
            for c in self.council_notices[:5]:
                lines.append(f"  * [council] {c.get('title')}")

        if self.structured_notices:
            lines.append("- 최근 구조화 선톡 공지:")
            for sn in self.structured_notices[:5]:
                lines.append(f"  * [structured:{sn.get('id') or ''}] ({sn.get('category') or ''}) {sn.get('title')}")

        if self.recent_post_titles:
            lines.append("- 최근 게시판에 올라온 글(중복 회피용):")
            for t in self.recent_post_titles[:15]:
                lines.append(f"  * {t}")

        return "\n".join(lines)


async def _safe_call(coro: Any, default: Any, label: str) -> Any:
    try:
        return await coro
    except Exception as exc:
        logger.debug(f"[CAMPUS_BRIEFING] {label} failed ({type(exc).__name__})")
        return default


async def gather_live_campus_briefing(
    session: Optional[AsyncSession],
    now_kst: datetime,
    recent_post_titles: Sequence[str] = (),
    cooldown_keys: Sequence[str] | set[str] = (),
) -> LiveCampusBriefing:
    """포털 실시간 데이터와 최근 공지·게시글 제목을 병렬 수집하고, 쿨다운된 근거 항목은 사전 제외한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    date_iso = local.date().isoformat()
    used = {str(k).strip() for k in cooldown_keys if k}

    weather, cafeteria, schedules, portal_notices, council_raw = await asyncio.gather(
        _safe_call(get_songdo_weather(), None, "weather"),
        _safe_call(get_today_cafeteria(local), None, "cafeteria"),
        _safe_call(get_upcoming_campus_schedules(local, days_ahead=14), [], "schedules"),
        _safe_call(get_recent_portal_notices(limit=12, days=10, now_kst=local), [], "portal_notices"),
        _safe_call(get_recent_council_notices(limit=6), [], "council_notices"),
    )

    council_notices = [
        {"title": str(getattr(c, "title", "") or "").strip()}
        for c in (council_raw or [])
        if str(getattr(c, "title", "") or "").strip()
    ]

    structured_notices: List[Dict[str, str]] = []
    if session is not None:
        cutoff_72h = local - timedelta(hours=72)
        try:
            rows = (
                await session.execute(
                    select(NoticeStructuredCache)
                    .where(NoticeStructuredCache.created_at >= cutoff_72h)
                    .order_by(NoticeStructuredCache.created_at.desc())
                    .limit(5)
                )
            ).scalars().all()
            for r in rows:
                rtitle = str(getattr(r, "title", "") or "").strip()
                if rtitle:
                    structured_notices.append(
                        {
                            "id": str(getattr(r, "id", "") or ""),
                            "category": str(getattr(r, "category", "") or "").strip(),
                            "title": rtitle[:140],
                        }
                    )
        except Exception as exc:
            logger.debug(f"[CAMPUS_BRIEFING] NoticeStructuredCache failed ({type(exc).__name__})")

    filtered_notices = [
        n for n in (portal_notices or [])
        if f"notice:{n.get('id') or 'latest'}" not in used
    ]
    filtered_structured = [
        sn for sn in structured_notices
        if f"structured:{sn.get('id') or ''}" not in used
    ]
    weather_val = weather if isinstance(weather, str) and weather.strip() and f"weather:{date_iso}" not in used else None
    cafeteria_val = cafeteria if isinstance(cafeteria, str) and cafeteria.strip() and f"cafeteria:{date_iso}" not in used else None

    return LiveCampusBriefing(
        now_kst=local,
        time_slot_ko=_time_slot_ko(local.hour),
        is_vacation=is_vacation_period(local),
        weather=weather_val,
        cafeteria=cafeteria_val,
        schedules=list(schedules or []),
        portal_notices=filtered_notices,
        council_notices=council_notices,
        structured_notices=filtered_structured,
        recent_post_titles=[str(t).strip() for t in recent_post_titles if str(t).strip()][:15],
        season_context=get_campus_season_context(local),
    )


async def lookup_inu_fact(question: str, timeout_sec: float = 10.0) -> Optional[str]:
    """InuAiKnowledgeTool(InuChat RAG)을 호출해 인천대 공식 팩트 요약을 돌려준다."""
    q = (question or "").strip()
    if not q:
        return None
    try:
        from app.tools.inuchat import InuAiKnowledgeTool

        tool = InuAiKnowledgeTool()
        result = await asyncio.wait_for(tool.execute({"question": q}), timeout=timeout_sec)
        if not isinstance(result, dict) or not result.get("success"):
            return None
        answer = str((result.get("data") or {}).get("rag_answer") or "").strip()
        if not answer:
            return None
        compact = " ".join(answer.split())
        return compact[:_RAG_MAX_CHARS]
    except Exception as exc:
        logger.debug(f"[CAMPUS_BRIEFING] lookup_inu_fact skipped ({type(exc).__name__})")
        return None
