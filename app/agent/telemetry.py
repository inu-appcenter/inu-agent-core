"""
에이전트 턴 경험(Episode) 기록, 암묵적 신호 탐지 및 경로 기억 힌트 로드
"""
import difflib
import time
from typing import Callable

from app.agent.episodes import build_episode, episode_store, implicit_signal_kind
from app.agent.route_memory import (
    _FAIL_ANSWER_RE,
    PlaybookStep,
    _mask_intent,
    _normalize_url_path,
    format_route_hints,
    resolve_goal_question,
    route_memory,
    submit_signal,
)
from app.agent.state import AgentTask
from app.agent.turn_context import task_source
from app.core.logging import logger


async def load_memory_hints(task: AgentTask, retrieval_query: str) -> str:
    """route_memory에서 확정된 경로 힌트를 검색한다."""
    if not task.turn_meta.get("injected_routes"):
        try:
            routes = await route_memory.search(retrieval_query)
            if routes:
                task.turn_meta["injected_routes"] = [r.route_id for r in routes]
                return format_route_hints(routes)
        except Exception as e:
            logger.warning(f"[AGENT_TASK] route memory search failed: {e}")
    return ""


async def record_turn(task: AgentTask) -> None:
    """완료된 턴의 에피소드를 저장하고 성공 경로면 route_memory에 반영한다."""
    try:
        src = task_source(task)
        meta = task.turn_meta or {}
        started = float(meta.get("started") or 0)
        ep = build_episode(
            task,
            src,
            latency_ms=int((time.time() - started) * 1000) if started else 0,
            draft_len=int(meta.get("draft_len") or 0),
            loop_guard=bool(meta.get("loop_guard")),
            injected_routes=list(meta.get("injected_routes") or []),
            failed_actions=list(meta.get("failed_actions") or []),
        )
        last_assistant = next(
            (str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "assistant"),
            "",
        )
        usable = (
            src == "prod"
            and ep.refs
            and not ep.auth_blocked
            and not ep.loop_guard
            and task.declined_turn != ep.turn
            and not _FAIL_ANSWER_RE.search(last_assistant)
        )
        goal_question = resolve_goal_question(task.messages)
        if usable and goal_question:
            steps = [
                PlaybookStep(
                    op=tr["op"],
                    url_path=_normalize_url_path(str(tr.get("url") or "")),
                    element_kind=tr.get("element_kind"),
                    element_label=tr.get("element_label"),
                )
                for tr in (task.browser_trace or [])
                if isinstance(tr, dict)
                and tr.get("ok")
                and tr.get("op") in ("open", "click", "type", "select", "back")
                and _normalize_url_path(str(tr.get("url") or ""))
            ][:15]
            rec = await route_memory.observe(
                goal_question, ep.refs, ep.tools, task.task_id, steps or None
            )
            if rec is not None:
                ep.route_id = rec.route_id
        await episode_store.add_episode(ep)
        if ep.loop_guard:
            for rid in ep.injected_routes or [None]:
                await submit_signal("loop_guard", task.task_id, ep.turn, src, route_id=rid or ep.route_id or "")
    except Exception as e:
        logger.warning(f"[AGENT_TASK] episode record failed: {e}")


def build_implicit_signal_coro(task: AgentTask, new_message: str, spawn_fn: Callable[[object], None]) -> None:
    """새 사용자 발화가 직전 답변을 교정하거나 재질문한 경우 부정 신호 기록 코루틴을 예약한다."""
    try:
        prev = task.latest_user_message()
        kind = implicit_signal_kind(new_message)
        if kind is None and prev and len(new_message.strip()) >= 8:
            if difflib.SequenceMatcher(None, _mask_intent(prev), _mask_intent(new_message)).ratio() >= 0.85:
                kind = "rephrase"
        if kind is None:
            return
        turn = sum(1 for m in task.messages if m.get("role") == "user")
        spawn_fn(submit_signal(kind, task.task_id, turn, task_source(task), note=_mask_intent(new_message)))
    except Exception as e:
        logger.warning(f"[AGENT_TASK] implicit signal failed: {e}")
