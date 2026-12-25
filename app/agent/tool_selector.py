"""
에이전트 턴별 도구 후보 선정, 소스 티어 관리 및 검색 쿼리/이력 구성
"""
import asyncio
import json
import re
from typing import Any, Dict, List, Optional
import weakref

from app.agent import source_tiers
from app.agent.control_tools import ASK_USER, CONTROL_TOOL_NAMES
from app.agent.guards import _content_words
from app.agent.knowledge_search import knowledge_search_enabled
from app.agent.notice_search import SEARCH_NOTICES
from app.agent.state import AgentTask
from app.agent.turn_context import RunContext, _has_user_token, _user_turn
from app.core.logging import logger
from app.tools.action_tool import ClientActionTool
from app.tools.agent_job_tool import ALERT_TOOL_NOTES, SCHEDULE_AGENT_JOB, SCHEDULE_INTENT_RE
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

RETRIEVE_TOP_K = 12
MAX_DOMAIN_TOOLS = 20
ALWAYS_AVAILABLE_TOOLS = ("lookup_campus_sites", "read_site_guide")
HIDDEN_LEGACY_TOOLS = frozenset({"campus_web_fetch", "campus_client_browse"})
KNOWLEDGE_LEGACY_TOOLS = frozenset({"inuai_knowledge_search", "api_inu_ai_knowledge"})
_GENERIC_WORDS = frozenset({"신청", "취소", "조회", "작업", "요청", "진행", "처리", "변경"})
_INIT_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _get_init_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _INIT_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _INIT_LOCKS[loop] = lock
    return lock

_INTENT_TOOL_MAP = {
    ("졸업", "졸업요건", "졸업학점", "졸업가능", "졸업 가능", "이수현황", "이수학점", "전공학점", "교양학점", "조기졸업"): [
        "action_portal_get_academic_record",
        "action_portal_get_grade_report",
        "inuai_knowledge_search",
        "api_inu_ai_knowledge",
    ],
    ("휴학", "복학", "복수전공", "부전공", "전과", "제적", "학칙", "학사규정", "수강포기"): [
        "inuai_knowledge_search",
        "api_inu_ai_knowledge",
    ],
    ("기숙사", "생활원", "생활관", "통금", "벌점", "상점", "입사", "퇴사", "택배실", "세탁실", "고장신고", "btl", "룸메이트"): [
        "inuai_knowledge_search",
    ],
    ("학생증", "와이파이", "wifi", "주차", "증명서", "셔틀", "보건실", "분실물", "복사", "프린트", "교환학생", "계절학기"): [
        "inuai_knowledge_search",
    ],
    ("내 좌석", "내 열람실", "좌석 남은", "좌석 연장", "자리 연장", "배정된 좌석", "이용 중인 좌석", "좌석 반납", "퇴실"): [
        "action_lib_get_my_seat",
        "action_lib_renew_seat",
        "action_lib_return_seat",
    ],
    ("좌석 배정", "자리 배정", "빈 좌석", "좌석 예약", "열람실 예약"): [
        "library_reading_rooms_status",
        "action_lib_get_room_seats",
        "action_lib_reserve_seat",
    ],
    ("스터디룸", "세미나실"): [
        "library_reading_rooms_status",
        "action_lib_get_study_room_timeline",
        "action_lib_reserve_study_room",
        "action_lib_get_my_study_rooms",
        "action_lib_cancel_study_room",
    ],
    ("알림", "루틴", "리마인더", "매일", "평일", "보내줘", "정시"): [
        "action_manage_reminder",
        "action_daily_brief",
        "action_my_settings",
    ],
    ("에이전트 브리핑", "브리핑", "선톡", "방해금지", "에이전트 설정", "자율성", "자율 모드", "관심사", "관심 태그", "뮤트"): [
        "manage_agent_profile",
        "action_daily_brief",
    ],
    ("기억해", "기억 목록", "잊어", "장기 기억", "내 기억", "메모", "기억하고", "취향", "선호"): [
        "manage_agent_memory",
    ],
    ("마감 항목", "열린 마감", "마감 정리", "오픈 루프", "할 일", "투두", "챙겨야"): [
        "manage_agent_open_loops",
    ],
    ("예약 작업", "예약 목록", "예약 취소", "예약 꺼", "자동 알림 목록", "스케줄", "정기 알림", "매일 알림"): [
        "manage_agent_jobs",
        "schedule_agent_job",
    ],
    ("키워드", "공지 알림"): ["action_notice_keyword", "action_my_settings"],
    ("자리 나면", "빈자리", "취소표", "감시", "스나이퍼"): ["campus_seat_sniper_and_watch"],
    ("날씨", "미세먼지", "기온", "강수", "초미세먼지"): ["api_weather"],
    ("버스", "정류장", "정류소"): ["api_bus"],
    ("학식", "식당", "메뉴", "점심", "저녁", "조식", "중식", "석식"): ["api_cafeteria"],
    ("등록금", "고지서", "납부"): ["action_portal_get_tuition"],
    ("장학금", "장학"): ["action_portal_get_scholarship"],
    ("시간표", "수업시간표", "수강 내역", "수강 과목", "수강중인", "들은 과목", "듣는 과목", "들었던 과목", "학기 과목", "강의 목록"): [
        "action_portal_get_student_timetable",
        "action_portal_get_semester_grades",
    ],
    ("성적", "평점", "gpa", "취득학점"): [
        "action_portal_get_grade_report",
        "action_portal_get_semester_grades",
    ],
    ("학적", "지도교수", "내 학과", "무슨 과", "학번", "몇 학년", "이수학기"): ["action_portal_get_academic_record"],
    ("이러닝", "과제", "강좌", "lms"): [
        "action_lms_get_upcoming_assignments",
        "action_lms_get_courses",
    ],
}


def _exact_tool(name: str) -> Optional[BaseTool]:
    t = tool_registry.get_tool(name)
    return t if t is not None and t.name == name else None


def _hidden_legacy_tools() -> frozenset:
    if knowledge_search_enabled():
        return HIDDEN_LEGACY_TOOLS | KNOWLEDGE_LEGACY_TOOLS
    return HIDDEN_LEGACY_TOOLS


def _closest_mutation_tool(name: str, title: str) -> Optional[ClientActionTool]:
    """카드 제목·도구 이름과 가장 잘 맞는 변경(MUTATION) 도구 하나를 찾는다."""
    words = set(re.findall(r"[가-힣]{2,}", f"{title} {name}"))
    key_words = words - _GENERIC_WORDS
    if not key_words:
        return None
    scored = []
    for t in tool_registry.list_tools():
        if not isinstance(t, ClientActionTool) or not str(getattr(t.rule, "action_type", "")).endswith("MUTATION"):
            continue
        text = f"{t.rule.title} {t.rule.description}"
        hits = [w for w in key_words if w in text]
        if hits:
            scored.append((len(hits) + sum(w in text for w in words & _GENERIC_WORDS), t))
    scored.sort(key=lambda x: -x[0])
    if not scored or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None
    return scored[0][1]


def _followup_search_args(task: AgentTask) -> Dict[str, Any]:
    users = [str(m.get("content") or "") for m in task.messages if m.get("role") == "user"]
    last = users[-1] if users else ""
    words = _content_words(last)
    if len(words) < 2 and len(users) > 1:
        prev = _content_words(users[-2])
        if prev and prev[0] not in words:
            words.insert(0, prev[0])
    boards: List[str] = []
    for m in reversed(task.messages):
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if fn.get("name") != SEARCH_NOTICES:
                continue
            a = fn.get("arguments")
            if isinstance(a, str):
                try:
                    a = json.loads(a)
                except ValueError:
                    a = {}
            boards = list((a or {}).get("boards") or [])
            break
        if boards:
            break
    keywords = [" ".join(words[:2])] + words[:3] if len(words) > 1 else words[:1]
    return {"keywords": [k for k in keywords if k] or [last[:20]], "boards": boards or ["전체"], "read_top": 2}


def previous_user_message(task: AgentTask) -> str:
    seen_latest = False
    for msg in reversed(task.messages):
        if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
            continue
        if seen_latest:
            return msg["content"]
        seen_latest = True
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


def source_stage(task: AgentTask) -> Dict[str, Any]:
    user_turn = _user_turn(task)
    if task.source_tier.get("turn") != user_turn:
        task.source_tier = source_tiers.decide_stage(
            task.source_tier, task.latest_user_message(), user_turn, context=previous_user_message(task)
        )
    return task.source_tier


def source_prompt_note(task: AgentTask) -> str:
    src = source_stage(task)
    tier = source_tiers.tier_by_kind(src.get("kind") or "")
    if tier is None:
        return ""
    if src.get("accepted_offer"):
        return source_tiers.accepted_offer_note(tier)
    if src.get("stage") == "fast":
        return f"[출처 안내]: {tier.label}부터 확인하세요. {tier.fast_hint}"
    return ""


def apply_source_tier(
    task: AgentTask,
    tool_name: str,
    text: str,
    *,
    has_intip_token: bool = True,
) -> str:
    hit = source_tiers.tier_for_tool(tool_name)
    src = task.source_tier
    if hit is None or hit[1] != "fast" or src.get("kind") != hit[0].kind or src.get("stage") != "fast":
        return ""
    tier = hit[0]
    if source_tiers.fast_result_failed(text):
        src["stage"] = "canonical"
        src["offered"] = False
        for name in tier.canonical:
            if name not in task.pinned_tools:
                task.pinned_tools.append(name)
        return "\n" + source_tiers.fast_failed_note(
            tier,
            expired=(has_intip_token and source_tiers.auth_expired(text)),
        )
    src["offered"] = True
    return "\n" + source_tiers.fast_ok_note(tier)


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
    selected: List[BaseTool] = []
    seen = set()

    src = source_stage(task)
    src_tier = source_tiers.tier_by_kind(src.get("kind") or "")
    if src_tier is not None and src.get("stage") == "fast" and (
        not _has_user_token(rt)
        or not any(_exact_tool(n) for n in src_tier.fast)
        or source_tiers.prefers_canonical(rt.client_context)
    ):
        src["stage"] = "canonical"
    held_back = set(src_tier.canonical) if src_tier and src.get("stage") == "fast" else set()

    def add(t: Optional[BaseTool]) -> None:
        if t is not None and t.name not in seen and t.name not in CONTROL_TOOL_NAMES and t.name not in held_back:
            seen.add(t.name)
            selected.append(t)

    if src_tier is not None:
        for name in (src_tier.fast if src.get("stage") == "fast" else src_tier.canonical):
            add(_exact_tool(name))

    hidden = _hidden_legacy_tools()
    q_lower = f"{previous_user_message(task)} {query}".lower()
    for keywords, aliases in _INTENT_TOOL_MAP.items():
        if any(kw in q_lower for kw in keywords):
            for alias in aliases:
                if alias not in hidden:
                    add(tool_registry.get_tool(alias))

    for name in reversed(task.pinned_tools):
        add(tool_registry.get_tool(name))

    standalone_only = not _has_user_token(rt) and bool(rt.exec_context.get("agent_user_id"))
    if standalone_only and any(
        kw in q_lower
        for kw in ("알림", "루틴", "리마인더", "키워드", "브리핑", "감시", "빈자리", "취소표", "스나이퍼", "매일", "평일")
    ):
        for name in (SCHEDULE_AGENT_JOB, "manage_agent_profile", "manage_agent_jobs"):
            add(_exact_tool(name))

    try:
        retrieved = await retriever.retrieve(
            query=query,
            history=history,
            top_k=24 if rt.has_action_runner else RETRIEVE_TOP_K,
        )
        for t in retrieved[:RETRIEVE_TOP_K]:
            add(t)
        if rt.has_action_runner:
            extra_actions = 0
            for t in retrieved[RETRIEVE_TOP_K:]:
                if isinstance(t, ClientActionTool) and t.name not in seen:
                    add(t)
                    extra_actions += 1
                    if extra_actions >= 3:
                        break
    except Exception as e:
        logger.warning(f"[AGENT_TASK] tool retrieval failed: {e}")

    for name in ALWAYS_AVAILABLE_TOOLS:
        add(tool_registry.get_tool(name))
    if SCHEDULE_INTENT_RE.search(task.latest_user_message() or ""):
        if standalone_only:
            add(_exact_tool(SCHEDULE_AGENT_JOB))
        else:
            for name in (SCHEDULE_AGENT_JOB, *ALERT_TOOL_NOTES):
                add(_exact_tool(name))

    return [t for t in selected if t.name not in hidden][:MAX_DOMAIN_TOOLS]
