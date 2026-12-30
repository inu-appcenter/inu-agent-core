"""
에이전트 턴별 도구 후보 선정 (시맨틱 검색 + pinned_tools + 상시 도구)

하드코딩된 키워드 버킷(_INTENT_TOOL_MAP), 추측 기반 변경 도구 치환(_closest_mutation_tool),
도구 강제 숨김(source_tiers)을 제거하고 모델이 시맨틱 후보와 discover_tools로 능동 선택하게 한다.
"""
import asyncio
import json
import re
from typing import Any, Dict, List, Optional
import weakref

from app.agent.control_tools import ASK_USER, CONTROL_TOOL_NAMES
from app.agent.knowledge_search import knowledge_search_enabled
from app.agent.state import AgentTask
from app.agent.turn_context import RunContext
from app.core.logging import logger
from app.tools.agent_job_tool import SCHEDULE_AGENT_JOB, SCHEDULE_INTENT_RE
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

RETRIEVE_TOP_K = 16
MAX_DOMAIN_TOOLS = 22
ALWAYS_AVAILABLE_TOOLS = ("lookup_campus_sites", "read_site_guide")
HIDDEN_LEGACY_TOOLS = frozenset({
    "campus_web_fetch",
    "campus_client_browse",
    "action_portal_download_syllabus",
})
_MEMORY_INTENT_RE = re.compile(r"기억해|기억하고\s*있|기억\s*지워|메모리|잊어\s*줘|저장해\s*둬|내\s*정보\s*저장")
_JOB_MANAGE_INTENT_RE = re.compile(
    r"알림\s*목록|감시\s*목록|예약\s*작업|등록\s*(?:안\s*)?된\s*거|취소한\s*거.{0,15}등록|켜져\s*있는\s*알림|등록돼\s*있|등록되어\s*있|알림\s*뭐\s*있|감시\s*뭐\s*있"
)
KNOWLEDGE_LEGACY_TOOLS = frozenset({"inuai_knowledge_search", "api_inu_ai_knowledge"})
_INIT_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _get_init_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _INIT_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _INIT_LOCKS[loop] = lock
    return lock


def _hidden_legacy_tools() -> frozenset:
    return HIDDEN_LEGACY_TOOLS | (KNOWLEDGE_LEGACY_TOOLS if knowledge_search_enabled() else frozenset())


def _exact_tool(name: str) -> Optional[BaseTool]:
    t = tool_registry.get_tool(name)
    return t if t is not None and t.name == name else None


def previous_user_message(task: AgentTask) -> str:
    found = False
    for msg in reversed(task.messages):
        if msg.get("role") == "user":
            if found:
                return str(msg.get("content") or "")
            found = True
    return ""


def retrieval_history(task: AgentTask) -> List[Dict[str, str]]:
    last_user_idx = -1
    for i in range(len(task.messages) - 1, -1, -1):
        if task.messages[i].get("role") == "user":
            last_user_idx = i
            break
    history: List[Dict[str, str]] = []
    limit = last_user_idx if last_user_idx >= 0 else len(task.messages)
    for msg in task.messages[:limit]:
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(msg.get("content") or "").strip()
        if content:
            history.append({"role": role, "content": content})
    return history[-4:]


def retrieval_query(task: AgentTask) -> str:
    parts: List[str] = []
    for msg in reversed(task.messages):
        if msg.get("role") == "user":
            parts.append(str(msg.get("content") or ""))
            break
        if msg.get("role") == "tool" and msg.get("name") == ASK_USER:
            try:
                parts.append(str(json.loads(msg.get("content") or "{}").get("answer") or ""))
            except (TypeError, ValueError) as exc:
                logger.debug(f"[AGENT_TASK] ask_user parse skipped: {exc}")
    return " ".join(reversed([p for p in parts if p])) or "인천대학교"


async def _ensure_tools_indexed(retriever: Any) -> None:
    if tool_registry.list_tools() and retriever.is_indexed:
        return
    async with _get_init_lock():
        if not tool_registry.list_tools():
            await tool_registry.initialize_all_tools()
        if not retriever.is_indexed:
            await retriever.index_tools(tool_registry.list_tools())


async def select_tools_for_turn(task: AgentTask, rt: RunContext, *, retriever: Any) -> List[BaseTool]:
    await _ensure_tools_indexed(retriever)
    query = retrieval_query(task)
    history = retrieval_history(task)
    hidden = _hidden_legacy_tools()
    selected: List[BaseTool] = []
    seen = set()

    def add(t: Optional[BaseTool]) -> None:
        if t is not None and t.name not in seen and t.name not in CONTROL_TOOL_NAMES and t.name not in hidden:
            seen.add(t.name)
            selected.append(t)

    # 1. 이번 대화에서 이미 쓴 도구(pinned_tools) 및 명시적 의도 도구 우선 유지
    for name in reversed(task.pinned_tools):
        add(tool_registry.get_tool(name))
    latest_msg = task.latest_user_message() or ""
    prev_msg = previous_user_message(task)
    combined_recent = f"{prev_msg} {latest_msg}".strip()
    allow_schedule_tool = (
        SCHEDULE_AGENT_JOB in task.pinned_tools
        or bool(SCHEDULE_INTENT_RE.search(latest_msg))
        or bool(SCHEDULE_INTENT_RE.search(prev_msg))
    )
    saw_schedule_call = any(
        msg.get("role") == "tool" and msg.get("name") == SCHEDULE_AGENT_JOB
        for msg in task.messages[-10:]
    )
    if _MEMORY_INTENT_RE.search(latest_msg):
        add(_exact_tool("manage_agent_memory"))
    if allow_schedule_tool:
        add(_exact_tool(SCHEDULE_AGENT_JOB))
    if (
        allow_schedule_tool
        or saw_schedule_call
        or task.declined_turn is not None
        or _JOB_MANAGE_INTENT_RE.search(combined_recent)
    ):
        add(_exact_tool("manage_agent_jobs"))

    # 2. 시맨틱 검색 결과
    try:
        retrieved = await retriever.retrieve(
            query=query,
            history=history,
            top_k=RETRIEVE_TOP_K,
        )
        for t in retrieved:
            if t.name == SCHEDULE_AGENT_JOB and not allow_schedule_tool:
                continue
            add(t)
    except Exception as e:
        logger.warning(f"[AGENT_TASK] tool retrieval failed: {e}")

    # 3. 상시 사용 가능 도구 (형제 정형 도구보다 먼저 확보해 슬라이싱 탈락 방지)
    for name in ALWAYS_AVAILABLE_TOOLS:
        add(tool_registry.get_tool(name))

    # 4. 단말기 연동 시 1순위 매칭 사이트의 정형 도구 우선 확보 (최대 2개) 및 활성 pinned 사이트 연속성 확보
    if rt.has_action_runner and len(selected) < MAX_DOMAIN_TOOLS:
        try:
            from app.tools.campus_site_directory import CampusSiteDirectoryTool

            top_sites = CampusSiteDirectoryTool.match_related_sites(latest_msg, limit=1, min_score=10)
            for top_site in top_sites:
                added_top = 0
                for tool_name in top_site.get("fast_tools") or []:
                    if added_top >= 2 or len(selected) >= MAX_DOMAIN_TOOLS:
                        break
                    if tool_name in seen:
                        continue
                    add(_exact_tool(tool_name))
                    if tool_name in seen:
                        added_top += 1
        except Exception as exc:
            logger.debug(f"[AGENT_TASK] top-site fast_tools skipped: {exc}")

    if rt.has_action_runner and task.pinned_tools and len(selected) < MAX_DOMAIN_TOOLS:
        try:
            from app.tools.campus_site_directory import CampusSiteDirectoryTool

            added_siblings = 0
            matched_sites = CampusSiteDirectoryTool.sites_for_pinned_tools(list(task.pinned_tools))
            # 특정 사이트 전용 도구(fast_tools 수가 적은 사이트)를 우선해 dorm 등이 portal에 밀리지 않도록 한다
            matched_sites.sort(key=lambda s: len(s.get("fast_tools") or []))
            for site in matched_sites:
                site_added = 0
                for tool_name in site.get("fast_tools") or []:
                    if site_added >= 3 or added_siblings >= 6 or len(selected) >= MAX_DOMAIN_TOOLS:
                        break
                    if tool_name in seen:
                        continue
                    add(_exact_tool(tool_name))
                    if tool_name in seen:
                        site_added += 1
                        added_siblings += 1
        except Exception as exc:
            logger.debug(f"[AGENT_TASK] sibling fast_tools skipped: {exc}")

    return selected[:MAX_DOMAIN_TOOLS]
