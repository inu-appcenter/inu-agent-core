"""에이전트 대화 영속화 및 프로필·장기 기억 컨텍스트 요약 헬퍼.

DB가 꺼져 있거나 일시 장애가 발생해도 채팅 스트림 응답은 중단되지 않도록 격리 로깅한다.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

from sqlalchemy import select

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.db.base import get_sessionmaker, init_db, is_db_enabled
from app.db.models import AgentMemory, AgentMessage, AgentProfile

MAX_PROFILE_SUMMARY_CHARS = 900  # ~300 토큰 상한
_bg_memory_tasks: set = set()


def _on_bg_task_done(task) -> None:
    _bg_memory_tasks.discard(task)
    try:
        exc = task.exception()
        if exc is not None:
            logger.debug(f"[PERSIST] bg memory extract failed ({type(exc).__name__})")
    except Exception:
        pass


async def _ensure_sessionmaker():
    sm = get_sessionmaker()
    if sm is None and is_db_enabled():
        await init_db()
        sm = get_sessionmaker()
    return sm


async def load_profile_runtime_context(user_id: Optional[str]) -> Dict[str, str]:
    """인증된 유저의 프로필 요약 문자열과 자율성 모드(autonomy_level)를 함께 조회한다."""
    if not user_id:
        return {"summary": "", "autonomy_level": "confirm_all"}
    try:
        sm = await _ensure_sessionmaker()
        if sm is None:
            return {"summary": "", "autonomy_level": "confirm_all"}
        async with sm() as session:
            prof = (
                await session.execute(select(AgentProfile).where(AgentProfile.user_id == user_id))
            ).scalar_one_or_none()
            mems = (
                await session.execute(
                    select(AgentMemory)
                    .where(AgentMemory.user_id == user_id)
                    .order_by(AgentMemory.id.desc())
                    .limit(10)
                )
            ).scalars().all()
    except Exception as exc:
        logger.warning(f"[PERSIST] profile summary load failed ({type(exc).__name__})")
        return {"summary": "", "autonomy_level": "confirm_all"}

    now = datetime.now(timezone.utc)
    lines: List[str] = []
    autonomy_level = "confirm_all"
    if prof is not None:
        raw_auto = str(prof.autonomy_level or "confirm_all").strip().lower()
        autonomy_level = raw_auto if raw_auto in ("confirm_all", "auto_safe") else "confirm_all"
        if prof.department:
            lines.append(f"- 학과: {sanitize_text(prof.department)}")
        if prof.admission_year:
            lines.append(f"- 입학년도: {prof.admission_year}학번")
        if prof.interest_tags:
            tags = ", ".join(sanitize_text(str(t)) for t in prof.interest_tags[:10])
            if tags:
                lines.append(f"- 관심 분야: {tags}")
        brief_state = f"켜짐({prof.briefing_time})" if prof.briefing_enabled else "꺼짐"
        proactive_state = "켜짐" if prof.proactive_opt_in else "꺼짐"
        lines.append(
            f"- 에이전트 설정: 브리핑 {brief_state}, 선톡 {proactive_state}, 자율성 {autonomy_level}"
        )
    active_facts: List[str] = []
    for m in mems:
        if m.expires_at is not None:
            exp = m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)
            if exp <= now:
                continue
        fact = sanitize_text(m.fact_text).strip()
        if fact:
            active_facts.append(f"  · {fact}")
    if active_facts:
        lines.append("- 사용자가 공유한 기억:")
        lines.extend(active_facts)

    summary = "\n".join(lines).strip()
    return {
        "summary": summary[:MAX_PROFILE_SUMMARY_CHARS],
        "autonomy_level": autonomy_level,
    }


async def build_profile_summary(user_id: Optional[str]) -> str:
    """인증된 유저의 프로필·활성 장기 기억을 짧은 시스템 보조 컨텍스트 문자열로 만든다."""
    ctx = await load_profile_runtime_context(user_id)
    return ctx["summary"]


async def save_agent_message(
    user_id: Optional[str],
    role: str,
    content: str,
    source_type: str = "CHAT",
    cards: Optional[List[Dict[str, Any]]] = None,
    actions: Optional[List[Dict[str, Any]]] = None,
) -> Optional[int]:
    """대화 메시지 1건을 영속 저장한다. 실패해도 예외를 던지지 않고 None을 반환한다."""
    if not user_id:
        return None
    try:
        sm = await _ensure_sessionmaker()
        if sm is None:
            return None
        async with sm() as session:
            msg = AgentMessage(
                user_id=user_id,
                role=role,
                source_type=source_type,
                content=content or "",
                cards_json=cards if cards else None,
                actions_json=actions if actions else None,
            )
            session.add(msg)
            await session.commit()
            await session.refresh(msg)
            return msg.id
    except Exception as exc:
        logger.warning(f"[PERSIST] save message failed role={role} ({type(exc).__name__})")
        return None


async def wrap_stream_with_persistence(
    stream: AsyncIterator[Any],
    user_id: Optional[str],
    user_message: str,
    *,
    is_resume: bool = False,
    resume_kind: str = "",
) -> AsyncIterator[Any]:
    """SSE 스트림을 통과시키며 USER 질문과 실제 답변·카드를 DB에 적재한다.
    인터럽트 대기(awaiting_*)로 끝난 빈 스트림은 ASSISTANT 행을 저장하지 않고,
    client_action/confirmation 재개에서는 중복 USER 행을 만들지 않는다.
    """
    if not user_id or not is_db_enabled():
        async for ev in stream:
            yield ev
        return

    clean_user = (user_message or "").strip()
    should_save_user = (not is_resume and bool(clean_user)) or (
        is_resume and resume_kind == "user_input" and bool(clean_user)
    )
    if should_save_user:
        await save_agent_message(user_id=user_id, role="USER", content=clean_user, source_type="CHAT")

    tokens: List[str] = []
    cards: List[Dict[str, Any]] = []
    last_task_status = ""
    paused = False
    saved = False
    try:
        async for ev in stream:
            ev_type = getattr(ev, "event_type", None) or getattr(ev, "type", None)
            if ev_type == "TOKEN":
                tok = getattr(ev, "content", None)
                if isinstance(tok, str):
                    tokens.append(tok)
            elif ev_type == "CARD":
                card = getattr(ev, "card", None)
                if card is not None:
                    try:
                        cards.append(card.model_dump() if hasattr(card, "model_dump") else dict(card))
                    except Exception:
                        pass
            elif ev_type == "TASK":
                last_task_status = str(getattr(ev, "task_status", "") or "")
                if last_task_status in ("awaiting_action", "awaiting_confirmation", "awaiting_input"):
                    paused = True
            elif ev_type in ("ACTION_REQUIRED", "CONFIRM_REQUIRED", "ASK_USER"):
                paused = True
            elif ev_type == "DONE" and not saved:
                saved = True
                assistant_text = "".join(tokens).strip()
                if not assistant_text and not cards:
                    # 인터럽트 대기 종료 등 본문/카드가 없는 스트림은 빈 ASSISTANT 행을 남기지 않는다.
                    if paused or last_task_status in ("awaiting_action", "awaiting_confirmation", "awaiting_input"):
                        yield ev
                        return
                    yield ev
                    return
                await save_agent_message(
                    user_id=user_id,
                    role="ASSISTANT",
                    content=assistant_text,
                    source_type="CHAT",
                    cards=cards,
                )
                try:
                    import asyncio
                    from app.crawler.embedder import default_embedder
                    from app.proactive.memory_extractor import extract_memories_from_turn

                    sm = get_sessionmaker()
                    if sm is not None and assistant_text and clean_user:
                        task = asyncio.create_task(
                            extract_memories_from_turn(
                                sm,
                                user_id,
                                clean_user,
                                assistant_text,
                                source="AUTO_CHAT",
                                embedder=default_embedder(),
                            )
                        )
                        _bg_memory_tasks.add(task)
                        task.add_done_callback(_on_bg_task_done)
                except Exception as exc:
                    logger.debug(f"[PERSIST] bg memory task schedule skipped ({type(exc).__name__})")
            yield ev
    finally:
        if not saved and (tokens or cards):
            await save_agent_message(
                user_id=user_id,
                role="ASSISTANT",
                content="".join(tokens).strip(),
                source_type="CHAT",
                cards=cards,
            )
