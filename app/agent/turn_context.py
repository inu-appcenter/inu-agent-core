"""
에이전트 턴 실행 컨텍스트, 학적/이력 추출 및 턴 상태 조회 헬퍼
"""
from dataclasses import dataclass, field
import json
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from uuid import uuid4

from app.agent.browser.controller import BrowserCapabilities
from app.agent.control_tools import CONTROL_TOOL_NAMES
from app.agent.campus_search import SEARCH_CAMPUS_WEB
from app.agent.knowledge_search import SEARCH_KNOWLEDGE, knowledge_search_enabled
from app.agent.notice_search import SEARCH_NOTICES
from app.agent.state import AgentTask, PendingInterrupt
from app.core.anonymizer import sanitize_text
from app.core.auth_token import extract_token
from app.llm.schemas import AgentStreamEvent
from app.tools.action_tool import ClientActionTool

MAX_TOOL_RESULT_CHARS = 6000
FULL_LIST_RESULT_CHARS = 14000
GRADE_RESULT_CHARS = 12000
NOTICE_RESULT_CHARS = 9000
KNOWLEDGE_RESULT_CHARS = 16000
BROWSER_RESULT_CHARS = 9000
INTENT_CREDIT_STEPS = 2

_STUDENT_ID_RE = re.compile(r"\b(?:19|20)\d{7}\b")
_NO_CREDIT_RE = re.compile(r"삭제|취소|탈퇴|해지|반납|결제|delete|cancel", re.I)
_PAGE_TOOLS = ("browser_open", "read_site_guide", SEARCH_NOTICES, SEARCH_KNOWLEDGE, SEARCH_CAMPUS_WEB)
_BROWSER_TARGET_TOOLS = {"browser_click", "browser_type", "browser_select"}
_LINK_NEEDED_RE = re.compile(r"계정 연동|연동된 학생의 실제 학적 데이터가 없|AUTH_REQUIRED|NO_CREDENTIALS")

_GO_AHEAD_RE = re.compile(
    r"(진행|신청|제출|실행|예약|등록)(을|를)?\s*(할까요|하시겠어요|하시겠습니까|해 ?드릴까요)\s*\?"
    r"|['\"“‘][^'\"”’]{1,15}['\"”’]\s*(이)?라고\s*(말씀|입력)"
)

_NO_DEVICE_RESULT = json.dumps({
    "error": "NO_DEVICE",
    "note": "이 작업은 사용자 단말기(인천대 에이전트 확장 프로그램 또는 앱)에서만 실행됩니다. 지금은 연결된 단말기가 없어 실행할 수 없습니다. "
            "승인을 요청하지 말고, 확장 프로그램 설치·포털 계정 연동 방법과, 도구 결과·사이트 가이드에서 확인한 직접 신청 경로만 안내하세요(메뉴 경로를 지어내지 마세요).",
}, ensure_ascii=False)

_NO_DEVICE_RULES_NOTE = (
    "질문에 학칙·규정으로 답할 수 있는 부분(기준·상한·자격·횟수·학점)이 있으면 연동 안내로 끝내지 말고 search_knowledge로 찾아 먼저 답하세요. "
    "학생이 말한 성적·학년·학기 같은 정보가 있으면 그 값으로 규정을 적용해 결론을 내고, 본인 기록 확인은 그 뒤에 덧붙이세요."
)

_BROWSER_STATUS_TITLES = {
    "browser_open": ("{site} 페이지를 여는 중...", "{site} 페이지 확인 완료"),
    "browser_click": ("{site} 화면에서 항목을 누르는 중...", "{site} 화면 확인 완료"),
    "browser_type": ("{site} 화면에 입력하는 중...", "{site} 화면 확인 완료"),
    "browser_select": ("{site} 화면에서 항목을 고르는 중...", "{site} 화면 확인 완료"),
    "browser_back": ("이전 페이지로 돌아가는 중...", "이전 페이지 확인 완료"),
    "browser_read": ("페이지 내용을 자세히 읽는 중...", "페이지 내용 확인 완료"),
    "browser_inspect_image": ("공지 이미지를 분석하는 중...", "공지 이미지 확인 완료"),
}


@dataclass
class RunContext:
    """요청마다 새로 받는 실행 컨텍스트 (토큰 포함, 저장하지 않음)."""
    client: str
    client_context: Dict[str, Any]
    exec_context: Dict[str, Any]
    has_action_runner: bool
    is_app: bool
    browser_caps: BrowserCapabilities = field(default_factory=BrowserCapabilities)
    started_at: float = field(default_factory=time.monotonic)
    offered_tools: set = field(default_factory=set)
    used_knowledge: bool = False
    prefetched_knowledge: str = ""
    prefetched_knowledge_hit: bool = False
    prefetched_campus_web: str = ""
    prefetched_campus_web_hit: bool = False
    autonomy_level: str = "confirm_all"


@dataclass
class CallOutcome:
    """도구 호출 1건의 결과: 결과 텍스트 또는 인터럽트."""
    content: Optional[str] = None
    pending: Optional[PendingInterrupt] = None
    pause_events: List[AgentStreamEvent] = field(default_factory=list)


def _extract_token(ctx: Dict[str, Any]) -> str:
    return extract_token(ctx)


def _has_user_token(rt: RunContext) -> bool:
    return bool(extract_token(rt.client_context))


def build_run_context(client: str, client_context: Optional[Dict[str, Any]], query: str) -> RunContext:
    ctx = dict(client_context or {})
    is_app = bool(ctx.get("isApp", False))
    has_runner = bool(ctx.get("hasActionRunner") or ctx.get("hasExtension") or is_app)
    raw_caps = ctx.get("capabilities")
    caps = {str(c) for c in raw_caps} if isinstance(raw_caps, (list, tuple, set)) else set()
    supports_browser_actions = bool(ctx.get("browserActions")) or ("browser_action" in caps)
    supports_browser_batch = "browser_batch" in caps
    token = _extract_token(ctx)
    raw_auto = str(ctx.get("autonomyLevel") or "confirm_all").strip().lower()
    autonomy_level = raw_auto if raw_auto in ("confirm_all", "auto_safe") else "confirm_all"
    return RunContext(
        client=client,
        client_context=ctx,
        exec_context={
            "auth": token,
            "authorization": f"Bearer {token}" if token else "",
            "accessToken": token,
            "agent_user_id": str(ctx.get("agentUserId") or ""),
            "x_agent_auth": str(ctx.get("xAgentAuth") or ""),
            "client": client,
            "query": query,
            "agent_browser": True,
        },
        has_action_runner=has_runner,
        is_app=is_app,
        browser_caps=BrowserCapabilities(
            client_actions=supports_browser_actions,
            snapshot=has_runner,
            is_app=is_app,
            browser_batch=supports_browser_batch,
        ),
        autonomy_level=autonomy_level,
    )


def _extract_anonymized_academic_context(task: AgentTask) -> Dict[str, Any]:
    """task.messages 내 학적/성적 도구 결과에서 비식별 학적 정보만 추출한다 (PII 제외)."""
    allowed_keys = ("entryYear", "departmentName", "enrollmentStatus", "acquiredCredits", "gradeAverage")
    extracted: Dict[str, Any] = {}
    academic_tools = {
        "action_portal_get_academic_record",
        "action_portal_get_grade_report",
        "PORTAL_GET_ACADEMIC_RECORD",
        "PORTAL_GET_GRADE_REPORT",
    }
    for msg in reversed(task.messages):
        if msg.get("role") != "tool" or msg.get("name") not in academic_tools:
            continue
        raw = msg.get("content")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            candidates = [parsed]
            if isinstance(parsed.get("data"), dict):
                candidates.append(parsed["data"])
            if isinstance(parsed.get("computedTotals"), dict):
                candidates.append(parsed["computedTotals"])
            for cand in candidates:
                for key in allowed_keys:
                    if key not in extracted and cand.get(key) not in (None, ""):
                        extracted[key] = cand[key]
        if len(extracted) == len(allowed_keys):
            break
    return extracted


def _extract_inuchat_history(task: AgentTask, limit: int = 6) -> List[Dict[str, str]]:
    """현재 마지막 user 발화를 제외한 최근 대화(user/assistant)를 추출한다."""
    msgs: List[Dict[str, str]] = []
    last_user_idx = -1
    for idx in range(len(task.messages) - 1, -1, -1):
        if task.messages[idx].get("role") == "user":
            last_user_idx = idx
            break
    for idx, msg in enumerate(task.messages):
        if idx == last_user_idx:
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            msgs.append({"role": role, "content": content.strip()})
    return msgs[-limit:]


def task_source(task: AgentTask) -> str:
    src = str((task.client_context or {}).get("source") or "prod").lower()
    return src if src in ("eval", "test") else "prod"


def _user_turn(task: AgentTask) -> int:
    return sum(1 for m in task.messages if m.get("role") == "user")


def _has_prior_turn_evidence(task: AgentTask) -> bool:
    """이번 턴 이전 대화에 실제 도구 근거가 있는지 확인한다."""
    seen_current_user = False
    for m in reversed(task.messages):
        if m.get("role") == "user":
            if not seen_current_user:
                seen_current_user = True
                continue
            continue
        if seen_current_user and m.get("role") == "tool" and m.get("name") not in CONTROL_TOOL_NAMES:
            if str(m.get("content") or "").strip():
                return True
    return False


def combined_prefetched_evidence(rt: Optional[RunContext]) -> str:
    """0단계에서 병렬 조회된 지식·교내 통합검색 근거를 단일 문자열로 결합한다."""
    if rt is None:
        return ""
    parts: List[str] = []
    if rt.prefetched_knowledge:
        parts.append(rt.prefetched_knowledge)
    if rt.prefetched_campus_web:
        parts.append(rt.prefetched_campus_web)
    return "\n".join(parts)


def _turn_evidence(
    task: AgentTask,
    rt: Optional[RunContext] = None,
    *,
    include_prior_turns: int = 0,
    max_prior_chars: int = 4000,
) -> str:
    parts: List[str] = []
    combined = combined_prefetched_evidence(rt)
    if combined:
        parts.append(combined)
    cur_tools: List[str] = []
    prior_tools: List[str] = []
    seen_users = 0
    for m in reversed(task.messages):
        if m.get("role") == "user":
            seen_users += 1
            if seen_users > include_prior_turns:
                break
            continue
        if m.get("role") == "tool":
            if seen_users == 0:
                cur_tools.append(str(m.get("content") or ""))
            elif m.get("name") not in CONTROL_TOOL_NAMES:
                text = str(m.get("content") or "").strip()
                if text:
                    prior_tools.append(f"[{m.get('name') or 'tool'}]\n{text}")
    parts.extend(cur_tools)
    if include_prior_turns > 0 and prior_tools and max_prior_chars > 0:
        kept: List[str] = []
        used = 0
        for item in prior_tools:
            if used >= max_prior_chars:
                break
            remain = max_prior_chars - used
            piece = item if len(item) <= remain else item[:remain]
            kept.append(piece)
            used += len(piece)
        if kept:
            parts.append("[이전 턴 도구 근거]\n" + "\n\n".join(reversed(kept)))
    return "\n".join(parts)


def _turn_called_tools(task: AgentTask) -> List[str]:
    names: List[str] = []
    for m in reversed(task.messages):
        if m.get("role") == "user":
            break
        for tc in m.get("tool_calls") or []:
            fn_name = str((tc.get("function") or {}).get("name") or "")
            if fn_name and fn_name not in names:
                names.append(fn_name)
    return names


_ERROR_ONLY_MARKER_RE = re.compile(
    r'"ok"\s*:\s*false|"executed"\s*:\s*false|"status_code"\s*:\s*[45]\d\d|"auth_required"\s*:\s*true|"success"\s*:\s*false|\[시스템 오류 고지\]|\[도구 입력 형식 오류|\[입력 정보 확인 요청|\[인증 필요|LOGIN_REQUIRED|NO_DEVICE|DEVICE_RUNNER_REQUIRED|INVALID_ARGUMENTS',
    re.IGNORECASE,
)


def _is_error_tool_output(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if s.startswith("{"):
        try:
            parsed, _end = json.JSONDecoder().raw_decode(s)
            if isinstance(parsed, dict):
                if parsed.get("ok") is False or parsed.get("executed") is False or parsed.get("success") is False:
                    return True
                if parsed.get("error"):
                    return True
                sc = parsed.get("status_code")
                if isinstance(sc, int) and sc >= 400:
                    return True
        except ValueError:
            pass
    return bool(_ERROR_ONLY_MARKER_RE.search(s))


def _turn_has_only_errors(task: AgentTask) -> bool:
    tool_outputs: List[str] = []
    for m in reversed(task.messages):
        if m.get("role") == "user":
            break
        if m.get("role") == "tool" and m.get("name") not in CONTROL_TOOL_NAMES:
            text = str(m.get("content") or "").strip()
            if text:
                tool_outputs.append(text)
    if not tool_outputs:
        return False
    return all(_is_error_tool_output(out) for out in tool_outputs)


_MUTATION_SIDE_EFFECT_TOOLS = frozenset({
    "schedule_agent_job",
    "manage_agent_jobs",
    "manage_agent_memories",
})


_READONLY_TOOL_PREFIXES = (
    "get_", "list_", "search_", "view_", "check_", "lookup_", "read_",
    "action_portal_get_", "action_lms_get_", "action_lib_get_",
    "api_schedule", "api_notice", "api_bus", "api_weather", "api_cafeteria", "api_course_offerings",
)


def _turn_has_failed_mutation(task: AgentTask) -> bool:
    """한 턴에 조회 도구가 성공했더라도 변경/예약/감시 도구 중 실패가 있으면 True."""
    for m in reversed(task.messages):
        if m.get("role") == "user":
            break
        if m.get("role") != "tool":
            continue
        tname = str(m.get("name") or "")
        if tname in CONTROL_TOOL_NAMES:
            continue
        text = str(m.get("content") or "").strip()
        if not text or not _is_error_tool_output(text):
            continue
        if tname in _MUTATION_SIDE_EFFECT_TOOLS:
            return True
        tl = tname.lower()
        if tl.startswith(_READONLY_TOOL_PREFIXES):
            continue
        if any(k in tl for k in ("reserve", "apply", "cancel", "delete", "submit", "register", "renew", "return", "schedule_")):
            return True
    return False


def should_review_answer(
    task: AgentTask,
    rt: RunContext,
    *,
    declined_pending: bool = False,
) -> bool:
    """현재 턴 응답을 학칙 근거 검토(answer_review)로 다시 쓸지 판별한다."""
    if not rt.used_knowledge:
        return False
    if declined_pending or _turn_auth_blocked(task) or _turn_has_only_errors(task):
        return False
    called = _turn_called_tools(task)
    if "search_knowledge" in called:
        return True
    if rt.prefetched_knowledge_hit:
        non_control_other = [n for n in called if n not in CONTROL_TOOL_NAMES and n != "search_knowledge"]
        if non_control_other:
            return False
    return True


def _turn_auth_blocked(task: AgentTask) -> bool:
    ev = _turn_evidence(task)
    return bool(re.search(r"NO_DEVICE|auth_required|LOGIN_REQUIRED|\[인증 필요|\"status_code\"\s*:\s*401", ev)) or bool(_LINK_NEEDED_RE.search(ev))


def _looked_up_this_turn(task: AgentTask) -> bool:
    for m in reversed(task.messages):
        if m.get("role") == "user":
            return False
        for tc in m.get("tool_calls") or []:
            if (tc.get("function") or {}).get("name") != "update_plan":
                return True
    return False


def _called_this_turn(task: AgentTask, name: str) -> bool:
    for m in reversed(task.messages):
        if m.get("role") == "user":
            return False
        for tc in m.get("tool_calls") or []:
            if (tc.get("function") or {}).get("name") == name:
                return True
    return False


def _opened_page_this_turn(task: AgentTask) -> bool:
    return any(_called_this_turn(task, name) for name in _PAGE_TOOLS)


def _review_question(task: AgentTask, max_turns: int = 4) -> str:
    users = [str(m.get("content")) for m in task.messages if m.get("role") == "user" and isinstance(m.get("content"), str)]
    return "\n".join(f"- {u}" for u in users[-max_turns:])


def _awaits_go_ahead(content: str) -> bool:
    return bool(_GO_AHEAD_RE.search(content or ""))


def _did_work_this_turn(task: AgentTask) -> bool:
    for m in reversed(task.messages):
        role = m.get("role")
        if role == "user":
            return False
        if role != "tool" or m.get("name") in CONTROL_TOOL_NAMES:
            continue
        text = str(m.get("content") or "")
        if _is_error_tool_output(text):
            continue
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return True
        if isinstance(data, dict) and (data.get("error") or data.get("skipped") or data.get("success") is False or data.get("ok") is False or data.get("executed") is False):
            continue
        return True
    return False


def _no_device_result() -> str:
    if not knowledge_search_enabled():
        return _NO_DEVICE_RESULT
    data = json.loads(_NO_DEVICE_RESULT)
    data["rules_first"] = _NO_DEVICE_RULES_NOTE
    return json.dumps(data, ensure_ascii=False)


def _needs_missing_device(rt: RunContext, tool: Any) -> bool:
    return isinstance(tool, ClientActionTool) and not rt.has_action_runner


def _grant_intent_credit(task: AgentTask) -> None:
    task.browser["intent_credit"] = {
        "host": urlparse(str(task.browser.get("url") or "")).hostname or "",
        "user_turn": _user_turn(task),
        "left": INTENT_CREDIT_STEPS,
    }


def _has_intent_credit(task: AgentTask) -> bool:
    credit = task.browser.get("intent_credit")
    if not isinstance(credit, dict) or credit.get("left", 0) <= 0:
        return False
    host = urlparse(str(task.browser.get("url") or "")).hostname or ""
    return credit.get("user_turn") == _user_turn(task) and bool(host) and host == credit.get("host")


def _consume_intent_credit(task: AgentTask, confirmation: Optional[Dict[str, Any]] = None) -> bool:
    credit = task.browser.get("intent_credit")
    if not isinstance(credit, dict) or credit.get("left", 0) <= 0:
        return False
    if confirmation and _NO_CREDIT_RE.search(json.dumps(confirmation, ensure_ascii=False)):
        return False
    host = urlparse(str(task.browser.get("url") or "")).hostname or ""
    if credit.get("user_turn") != _user_turn(task) or not host or host != credit.get("host"):
        task.browser.pop("intent_credit", None)
        return False
    credit["left"] = credit.get("left", 1) - 1
    if credit["left"] <= 0:
        task.browser.pop("intent_credit", None)
    return True


def find_browser_element(task: AgentTask, raw_ref: Any) -> Optional[Dict[str, Any]]:
    """현재 브라우저 스냅샷 요소 목록에서 ref에 해당하는 요소를 찾는다."""
    ref_id = str(raw_ref or "").strip().strip("[]")
    if not ref_id:
        return None
    for el in task.browser.get("elements") or []:
        if isinstance(el, dict) and el.get("ref") == ref_id:
            return el
    return None


def _browser_target(task: AgentTask, tool_name: str, args: Dict[str, Any]) -> Optional[Dict[str, str]]:
    if tool_name not in _BROWSER_TARGET_TOOLS or task.browser.get("backend") != "client":
        return None
    el = find_browser_element(task, (args or {}).get("ref"))
    if not el:
        ref = str((args or {}).get("ref") or "").strip().strip("[]")
        return {"tab_key": task.task_id, "ref": ref, "label": ""} if ref else None
    return {"tab_key": task.task_id, "ref": str(el.get("ref") or ""), "label": str(el.get("name") or "")[:40]}


def _apply_browser_handback(task: AgentTask, client_context: Optional[Dict[str, Any]]) -> None:
    hb = (client_context or {}).get("browserHandback")
    if not isinstance(hb, dict) or str(hb.get("taskId") or "") != task.task_id:
        return
    if task.browser.get("backend") != "client":
        return
    task.browser["refresh_pending"] = True
    url = str(hb.get("url") or "")
    if url.startswith("https://") and (".inu.ac.kr" in url.split("/")[2] if len(url.split("/")) > 2 else False):
        task.browser["url"] = url


def _browser_status(status_id: str, name: str, args: Dict[str, Any], current_url: Optional[str], state: str) -> AgentStreamEvent:
    url = str(args.get("url") or current_url or "")
    host = urlparse(url).hostname or ""
    sub = host[: -len(".inu.ac.kr")] if host.endswith(".inu.ac.kr") else host
    site = {
        "www": "학교 홈페이지", "starinu": "STARinU", "portal": "포털", "erp": "포털", "lms": "이러닝",
        "cyber": "이러닝", "lib": "도서관", "job": "취업경력개발원", "dorm": "생활원",
    }.get(sub, sub or "학교 사이트")
    if "/sites/dorm" in url or "/dorm/" in url:
        site = "생활원"
    running, done = _BROWSER_STATUS_TITLES.get(name, ("학교 사이트를 살펴보는 중...", "확인 완료"))
    return AgentStreamEvent(
        event_type="STATUS",
        status_id=status_id,
        status_title=(
            running if state == "running" else f"{site} 화면은 내 기기의 숨은 브라우저에서 이어서 확인합니다" if state == "handoff" else done
        ).format(site=site),
        status_category="CAMPUS_BROWSE",
        status_state="running" if state == "running" else "completed",
    )


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…(이하 생략)"


def _mask(text: str) -> str:
    return _STUDENT_ID_RE.sub("[학번 마스킹]", sanitize_text(text))


def _domain_for_action(action_id: str, category: str) -> str:
    a = (action_id or "").strip().lower()
    core_id = a[4:] if a.startswith("act_") else a
    cat = (category or "").strip().upper()
    if core_id.startswith("lms_") or cat == "LMS":
        return "LMS"
    if core_id.startswith(("lib_", "library_")) or cat == "LIBRARY":
        return "LIBRARY"
    if any(k in core_id for k in ("timetable", "tlsn")):
        return "TIMETABLE"
    if any(k in core_id for k in ("grade_report", "semester_grades", "full_academic_record", "mrks")):
        return "GRADE"
    return cat or "PORTAL"


def assign_call_ids(response: Dict[str, Any], valid_names: Optional[set] = None) -> List[Dict[str, Any]]:
    from app.agent.output_guard import normalize_malformed_tool_call

    calls = []
    for tc in response.get("tool_calls") or []:
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        args = fn.get("arguments")
        name, args = normalize_malformed_tool_call(name, args, valid_names=valid_names)
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except (TypeError, ValueError):
                args = {"query": args}
        calls.append({
            "id": f"call_{uuid4().hex[:12]}",
            "type": "function",
            "function": {"name": name, "arguments": args if isinstance(args, dict) else {}},
        })
    return calls
