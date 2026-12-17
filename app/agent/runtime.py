"""
Agent Task Runtime: 서버가 소유하는 멀티턴 에이전트 루프

흐름
  start(message, task_id?) ─┐
                            ├─▶ _run_loop: LLM ↔ 도구 반복 (스텝/시간 예산 안에서)
  resume(task_id, event) ───┘        │
                                     ├─ 최종 답변 → completed
                                     └─ 인터럽트 → 상태 저장 후 스트림 종료
                                          · ask_user            → awaiting_user
                                          · request_confirmation → awaiting_confirmation
                                          · 단말기 액션 발송     → awaiting_action

모든 인터럽트는 같은 방식으로 재개됩니다: 대기 중이던 tool_call에 결과(tool 메시지)를 붙이고 루프를 이어서 돌립니다.
도메인 도구 실행은 기존 엔진의 _execute_tool을 재사용합니다(카드 생성, 단말기 액션 발송, 슬롯 검증 포함).
"""
from typing import Any, AsyncGenerator, Dict, List, Optional
from dataclasses import dataclass, field
import asyncio
import difflib
import inspect
import json
import re
import time
from urllib.parse import urlparse
from uuid import uuid4

from app.tools.action_tool import ClientActionTool
from app.agent.control_tools import (
    ASK_USER,
    CONTROL_TOOL_NAMES,
    REQUEST_CONFIRMATION,
    UPDATE_PLAN,
    call_signature,
    control_tool_schemas,
    describe_arguments,
    is_mutation_tool,
    SETTINGS_CHANGE_SUMMARY,
    settings_change_title,
    normalize_options,
    normalize_plan,
)
from app.agent.browser.controller import (
    BROWSER_TOOL_NAMES,
    BrowserCapabilities,
    BrowserController,
    browser_tool_schemas,
)
from app.agent.dates import today_kst
from app.agent.observation import enrich_tool_observation
from app.agent.skills import get_guide_body, match_relevant_guide_id
from app.agent.context_budget import compact_messages_to_budget, is_context_overflow_error
from app.agent.output_guard import (
    PROMPT_LEAK_REFUSAL,
    contains_prompt_leak,
    is_prompt_leak_attempt,
    sanitize_user_facing_text,
)
from app.agent.policy import (
    check_rejection_guard,
    find_date_weekday_mismatch,
    has_date_reference,
    is_factual_campus_query,
    is_false_completion_after_decline,
    is_lms_query,
    missing_intip_auth_result,
    needs_factual_tool_check,
    record_rejection,
    tool_auth_kind,
)
from app.core.config import settings
from app.agent.answer_review import MIN_KEEP_RATIO, stream_review_tokens
from app.agent.knowledge_search import (
    SEARCH_KNOWLEDGE,
    knowledge_search_enabled,
    search_knowledge,
    search_knowledge_schema,
)
from app.agent.notice_search import SEARCH_NOTICES, search_notices, search_notices_schema
from app.agent.episodes import Signal, build_episode, episode_store, implicit_signal_kind
from app.agent.playbook import _mask_intent, extract_playbook_from_task, format_playbook_hints, playbook_store
from app.agent.playbook import _FAIL_ANSWER_RE
from app.agent.route_memory import format_route_hints, route_memory, submit_signal
from app.agent.prompts import build_agent_system_prompt
from app.agent import source_tiers
from app.core.auth_token import extract_token
from app.agent.state import (
    AWAITING_STATUS_BY_KIND,
    AgentTask,
    PendingInterrupt,
    strip_secrets,
)
from app.agent.store import agent_task_store
from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.core.ssv_parser import normalize_action_callback_data
from app.llm.client import llm_client
from app.llm.schemas import (
    AgentStreamEvent,
    AskUserPayload,
    ChatRequest,
    ConfirmationDetail,
    ConfirmationPayload,
    PlanItemPayload,
)
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.prompts import classify_out_of_scope, get_out_of_scope_refusal_message
from app.orchestrator.retriever import tool_retriever
from app.tools.base import BaseTool
from app.tools.openapi import FULL_LIST_TOOLS
from app.tools.registry import tool_registry
from app.tools.agent_job_tool import (
    SCHEDULE_AGENT_JOB,
    SCHEDULE_INTENT_RE,
    ALERT_TOOL_NOTES,
    alert_tool_for_recipe,
)
from app.agent.jobs.recipe import RecipeError, build_recipe, describe_condition, describe_steps, successful_calls

MAX_STEPS_PER_RUN = 16        # 한 번의 스트림(사용자 요청/재개)에서 도는 최대 LLM 스텝 (브라우저 탐색 포함)
MAX_STEPS_TOTAL = 60          # Task 전체 누적 상한
RUN_TIME_BUDGET_SECONDS = 150
MAX_TOOL_RESULT_CHARS = 6000
FULL_LIST_RESULT_CHARS = 14000  # 시간표·성적 전체(app.tools.openapi.FULL_LIST_TOOLS)
GRADE_RESULT_CHARS = 12000  # 성적·취득학점 종합 조회(요약+졸업요건+학기별+과목별)
NOTICE_RESULT_CHARS = 9000  # 공지 검색은 본문 몇 개를 함께 돌려주므로 조금 더 길게 둔다
KNOWLEDGE_RESULT_CHARS = 16000  # 학칙·규정 근거 조각 최대 15개 + 판정 체크리스트/힌트
BROWSER_RESULT_CHARS = 9000   # 페이지 스냅샷 (본문 + 요소 목록)
MAX_PROMPT_MESSAGES = 60      # 프롬프트에 넣는 최근 메시지 수
MAX_STORED_MESSAGES = 120
OLD_TOOL_RESULT_CHARS = 800   # 오래된 도구 결과는 줄여서 프롬프트에 넣음
RETRIEVE_TOP_K = 12
MAX_DOMAIN_TOOLS = 20
ALWAYS_AVAILABLE_TOOLS = ["lookup_campus_sites", "read_site_guide"]
# 레거시 엔진용 단발성 탐색 도구: 이 런타임에서는 browser_* 도구가 대신한다
HIDDEN_LEGACY_TOOLS = {"campus_web_fetch", "campus_client_browse"}
# search_knowledge가 켜지면(AI_SERVER_INTERNAL_API_KEY 설정) 생성 답변을 받던 예전 지식 도구는 숨긴다
KNOWLEDGE_LEGACY_TOOLS = {"inuai_knowledge_search", "api_inu_ai_knowledge"}


def _exact_tool(name: str) -> Optional[BaseTool]:
    """이름이 정확히 같은 도구만(레지스트리의 느슨한 이름 맞추기를 쓰지 않는다)."""
    t = tool_registry.get_tool(name)
    return t if t is not None and t.name == name else None


def _has_user_token(rt: "RunContext") -> bool:
    return bool(extract_token(rt.client_context))


def _hidden_legacy_tools() -> set:
    if knowledge_search_enabled():
        return HIDDEN_LEGACY_TOOLS | KNOWLEDGE_LEGACY_TOOLS
    return HIDDEN_LEGACY_TOOLS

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
        except Exception:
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


_STUDENT_ID_RE = re.compile(r"\b(?:19|20)\d{7}\b")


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
    # 이번 단계에 모델에게 준 도구 이름. 느슨한 이름 맞추기로 바뀐 도구는 이 안에 있을 때만 실행한다.
    offered_tools: set = field(default_factory=set)
    # 이번 요청에서 search_knowledge가 근거를 돌려줬는지. 그렇다면 최종 답을 근거와 대조하는 검토를 한 번 거친다.
    used_knowledge: bool = False


@dataclass
class CallOutcome:
    """도구 호출 1건의 결과: 결과 텍스트 또는 인터럽트."""
    content: Optional[str] = None
    pending: Optional[PendingInterrupt] = None
    pause_events: List[AgentStreamEvent] = field(default_factory=list)


def _extract_token(ctx: Dict[str, Any]) -> str:
    return extract_token(ctx)


def build_run_context(client: str, client_context: Optional[Dict[str, Any]], query: str) -> RunContext:
    ctx = dict(client_context or {})
    is_app = bool(ctx.get("isApp", False))
    has_runner = bool(ctx.get("hasActionRunner") or ctx.get("hasExtension") or is_app)
    raw_caps = ctx.get("capabilities")
    caps = {str(c) for c in raw_caps} if isinstance(raw_caps, (list, tuple, set)) else set()
    supports_browser_actions = bool(ctx.get("browserActions")) or ("browser_action" in caps)
    token = _extract_token(ctx)
    return RunContext(
        client=client,
        client_context=ctx,
        exec_context={
            "auth": token,
            "authorization": f"Bearer {token}" if token else "",
            "accessToken": token,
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
        ),
    )


_SAID_WEEKDAY_RE = re.compile(r"오늘\s*(?:은|이|이 |는)?\s*([월화수목금토일])요일")


_BROWSER_TARGET_TOOLS = {"browser_click", "browser_type", "browser_select"}


def _browser_target(task: AgentTask, tool_name: str, args: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """승인 대상이 단말기 화면의 요소면 작업 화면에서 강조할 수 있게 위치를 알려 준다."""
    if tool_name not in _BROWSER_TARGET_TOOLS or task.browser.get("backend") != "client":
        return None
    ref = str((args or {}).get("ref") or "").strip().strip("[]")
    if not ref:
        return None
    label = ""
    for el in task.browser.get("elements") or []:
        if isinstance(el, dict) and el.get("ref") == ref:
            label = str(el.get("name") or "")[:40]
            break
    return {"tab_key": task.task_id, "ref": ref, "label": label}


def _apply_browser_handback(task: AgentTask, client_context: Optional[Dict[str, Any]]) -> None:
    """사용자가 작업 화면을 넘겨받았다가 돌려줬으면, 다음 브라우저 도구 전에 단말기 화면을 다시 읽게 표시한다."""
    hb = (client_context or {}).get("browserHandback")
    if not isinstance(hb, dict) or str(hb.get("taskId") or "") != task.task_id:
        return
    if task.browser.get("backend") != "client":
        return
    task.browser["refresh_pending"] = True
    url = str(hb.get("url") or "")
    if url.startswith("https://") and (".inu.ac.kr" in url.split("/")[2] if len(url.split("/")) > 2 else False):
        task.browser["url"] = url


def _weekday_premise_note(task: AgentTask) -> str:
    """학생이 '오늘 일요일'처럼 실제와 다른 요일을 말하면 바로잡으라는 안내(S04)."""
    last = next((str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "user"), "")
    m = _SAID_WEEKDAY_RE.search(last)
    if not m:
        return ""
    today = today_kst()
    actual = "월화수목금토일"[today.weekday()]
    if m.group(1) == actual:
        return ""
    return (f"[날짜 주의] 학생은 오늘을 {m.group(1)}요일이라고 했지만 실제 오늘은 {today.isoformat()}({actual})입니다. "
            f"답 첫 문장에서 이를 바로잡고, 메뉴·운영 여부 등은 실제 오늘({actual}요일) 기준으로 답하세요.")


_BROAD_TOPICS = ("장학금", "장학", "근로", "근로장학", "국가근로", "공지", "공지사항", "행사", "프로그램", "모집", "교외장학금", "교내장학금")
_BROAD_FILLER_RE = re.compile(r"[\s?!.~]|알려\s*줘|알려\s*주세요|뭐\s*있어|뭐\s*있나요|있어|있나요|정보|좀|요$")


def _broad_question_note(task: AgentTask) -> str:
    """'장학금 알려줘'처럼 조건 없이 주제만 던진 첫 질문이면 목록을 다 늘어놓지 말고 되물으라는 안내(S19).
    프롬프트 규칙만으로는 모델이 목록을 전부 쏟아냈다."""
    if _user_turn(task) != 1:
        return ""
    last = next((str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "user"), "")
    core = _BROAD_FILLER_RE.sub("", last)
    if core not in _BROAD_TOPICS:
        return ""
    return ("[넓은 질문] 학생이 조건 없이 주제만 물었습니다. search_notices로 확인은 하되, 답은 짧게: 누구나 해당되는 "
            "핵심 한 건(이름·마감)만 한두 줄로 말하고, 나머지는 '지금 모집 중인 것이 N건 있다'고 개수만 알린 뒤 "
            "어떤 종류(교내/교외/국가/근로)와 학생 상황(학년·소득구간 등)을 되물으세요. 항목별 목록·시급·연락처는 쓰지 마세요.")


BROAD_KEEP = 1


def _brief_for_broad_question(raw: str) -> str:
    """넓은 첫 질문이면 공지 검색 결과를 맨 앞 글(전교생 정기 신청이 고정돼 있다)과 나머지 개수로 줄인다.
    안내문만으로는 모델이 목록을 전부 늘어놓았다(S19). 학생이 되물음에 답하면 다음 검색은 전부 보인다."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    results = data.get("results")
    if not isinstance(results, list) or len(results) <= BROAD_KEEP:
        return raw
    data["results"] = results[:BROAD_KEEP]
    data.pop("closed_titles", None)
    data.pop("more", None)
    data["other_open_count"] = len(results) - BROAD_KEEP
    data["broad_note"] = (f"질문이 넓어 맨 앞 글만 보여 준다. 그 밖에 지금 모집 중인 글이 {len(results) - BROAD_KEEP}건 더 있다. "
                          "이 글을 한두 줄로 알리고, 나머지는 개수만 말한 뒤 원하는 종류와 학생 상황을 되물어라.")
    return json.dumps(data, ensure_ascii=False)


def _with_today_weekday(schema: Dict[str, Any]) -> Dict[str, Any]:
    """'요일, 월요일=1부터 일요일=7' 같은 정수 요일 인자에 오늘 번호를 적어 준다.
    모델이 날짜(12/7의 7)를 요일 번호로 넣어 일요일 메뉴를 가져온 일이 있었다(S04)."""
    props = ((schema.get("function") or {}).get("parameters") or {}).get("properties") or {}
    day = props.get("day")
    if not isinstance(day, dict) or day.get("type") != "integer" or "요일" not in str(day.get("description", "")):
        return schema
    today = today_kst()
    note = (f" 날짜가 아니라 요일 번호입니다. 오늘은 {today.month}월 {today.day}일 "
            f"{'월화수목금토일'[today.weekday()]}요일 = {today.weekday() + 1}.")
    out = json.loads(json.dumps(schema))
    out["function"]["parameters"]["properties"]["day"]["description"] = str(day.get("description", "")) + note
    return out


_QUESTION_WORDS = {"언제", "어떻게", "어디", "어디서", "뭐야", "뭐", "무엇", "몇시", "얼마", "있어", "없어", "알려줘", "알려", "해줘", "그럼", "그거", "누가", "누구", "지원할수있", "할수있", "있나"}
_ENDINGS = ("하는건", "하는거", "하는", "해야", "인데", "는건", "는거", "은", "는", "이", "가", "을", "를", "에", "도", "야", "어", "아", "해", "줘", "요", "까", "지", "냐", "니")


def _content_words(text: str) -> List[str]:
    words: List[str] = []
    for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", text):
        if w in _QUESTION_WORDS:
            continue
        for end in _ENDINGS:
            if w.endswith(end) and len(w) - len(end) >= 2:
                w = w[: -len(end)]
                break
        if len(w) >= 2 and w not in _QUESTION_WORDS and w not in words:
            words.append(w)
    return words


def _followup_search_args(task: AgentTask) -> Dict[str, Any]:
    """'택배실 정리하는건 언제 버려?' → keywords ['택배실 정리'] 비슷하게, 앞서 쓴 게시판으로."""
    users = [str(m.get("content") or "") for m in task.messages if m.get("role") == "user"]
    last = users[-1] if users else ""
    words = _content_words(last)
    if len(words) < 2 and len(users) > 1:
        # '접수는 어떻게 해?'처럼 대상이 빠진 질문은 바로 앞 질문의 대상(협성장학금)을 붙인다(S30)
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


def _fix_said_weekday_arg(task: AgentTask, args: Dict[str, Any]) -> Dict[str, Any]:
    """학생이 '오늘 일요일'이라고 잘못 말해 모델이 day=7(일)로 부르면 실제 오늘 요일 번호로 바꾼다(S04)."""
    if not isinstance(args, dict) or not isinstance(args.get("day"), int) or not _weekday_premise_note(task):
        return args
    last = next((str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "user"), "")
    m = _SAID_WEEKDAY_RE.search(last)
    said = "월화수목금토일".index(m.group(1)) + 1 if m else None
    if args["day"] != said:
        return args
    return {**args, "day": today_kst().weekday() + 1}


def _user_turn(task: AgentTask) -> int:
    return sum(1 for m in task.messages if m.get("role") == "user")


# 승인 한 번이 덮는 후속 변경 작업 수. 학교 사이트 신청은 '신청 → (약관 동의) → 최종 신청'처럼
# 버튼을 두세 번 거치므로, 사용자가 한 번 승인한 신청은 같은 턴·같은 사이트에서 끝까지 이어 간다.
INTENT_CREDIT_STEPS = 2
# 되돌리기 어려운 작업은 승인 범위를 이어 쓰지 않고 매번 따로 묻는다
_NO_CREDIT_RE = re.compile(r"삭제|취소|탈퇴|해지|반납|결제|delete|cancel", re.I)


def _grant_intent_credit(task: AgentTask) -> None:
    task.browser["intent_credit"] = {
        "host": urlparse(str(task.browser.get("url") or "")).hostname or "",
        "user_turn": _user_turn(task),
        "left": INTENT_CREDIT_STEPS,
    }


# Gemma 등의 채팅 템플릿 토큰(<|"|>, <|tool_call>, <|end|> …)이 글자로 새어 나온 것
_SPECIAL_TOKEN_RE = re.compile(r"<\|[^<>|\n]{0,24}\|?>|<\|>")


_LEAKED_CALL_START_RE = re.compile(r"call:[A-Za-z_]")
_LEAKED_CALL_RE = re.compile(r"call:([A-Za-z_]\w*)\s*\{(.*?)\}(?=\s*(?:call:|$))", re.S)
_CALL_PREFIXES = ("call:", "call", "cal", "ca", "c")
_BARE_VALUE_RE = re.compile(r'(?<=")\s*:(\s*)(?!["\[{]|-?\d+(?:\.\d+)?\s*[,}\]]|(?:true|false|null)\s*[,}\]])([^,}\]"]+)')
_BARE_KEY_RE = re.compile(r"(^|[{,\[]\s*)([A-Za-z_]\w*)\s*:")


class _TokenSanitizer:
    """스트리밍 조각에서 특수 토큰을 걸러 내고, 모델이 도구 호출을 글자로 쓰기 시작하면(call:이름{...}) 그 뒤를 숨긴다.
    조각 경계에 걸친 '<|…'나 'call' 앞부분은 다음 조각까지 잠시 붙잡아 둔다."""

    def __init__(self) -> None:
        self._held = ""
        self.muted = False

    def feed(self, chunk: str) -> str:
        if self.muted:
            return ""
        text = _SPECIAL_TOKEN_RE.sub("", self._held + chunk)
        self._held = ""
        m = _LEAKED_CALL_START_RE.search(text)
        if m:
            self.muted = True
            return text[: m.start()]
        start = text.rfind("<|")
        if start != -1 and ">" not in text[start:] and len(text) - start <= 26:
            self._held, text = text[start:], text[:start]
        elif text.endswith("<"):
            self._held, text = "<", text[:-1]
        else:
            for pre in _CALL_PREFIXES:
                if text.endswith(pre):
                    self._held, text = pre, text[: -len(pre)]
                    break
        return text

    def flush(self) -> str:
        held, self._held = self._held, ""
        if self.muted:
            return ""
        return held if held == "<" or held in _CALL_PREFIXES else held.replace("<|", "")


# 확인 없이 '없다'고 하는 답 (도구를 안 부른 턴에서만 본다)
_UNCHECKED_NO_RE = re.compile(r"찾지 못했|찾을 수 없|확인되지 않|확인되는 .{0,10}없|공지(사항)?(는|가|이)? 없|올라오지 않았|확인하지 못했"
                              # 앞 턴 결과(본문이 잘린 요약)만 보고 "공지에 안 나와 있다"고 하는 경우(S30)
                              r"|생략되어|(명시|요약|안내|기재)되어 있지 않|나와 있지 않|적혀 있지 않|요약본|첨부(파일|된|한)?.{0,15}확인")


_MENU_SPLIT_RE = re.compile(r"\s*(?:>|›|＞|→)\s*")
_MENU_TAIL_STOP_RE = re.compile(r"\*\*|`| 메뉴|에서|으로|로 |을 |를 |,|\.|$")


def _norm_menu(text: str) -> str:
    return re.sub(r"[\s*`'\"‘’“”]", "", text or "")


def _check_menu_line(line: str, evidence: str) -> str:
    """'포털 > 학사정보 > 시간표 조회'처럼 메뉴 경로가 든 줄에서, 이번 턴 도구 결과에 없는 경로를 '관련 메뉴'로 바꾼다.
    모델이 확인하지 않은 메뉴 경로를 지어내는 일이 프롬프트 규칙만으로는 막히지 않았다."""
    if line.count(">") + line.count("›") + line.count("＞") + line.count("→") < 2 or "|" in line or "<" in line:
        return line
    parts = _MENU_SPLIT_RE.split(line)
    if len(parts) < 3 or not parts[0].strip() or any(not p.strip() or len(p.strip()) > 40 for p in parts[1:-1]):
        return line
    last = parts[-1]
    lead_marks = re.match(r"^[*`\s]*", last).group(0)
    m = _MENU_TAIL_STOP_RE.search(last, len(lead_marks))
    head, rest = last[: m.start()], last[m.start():]
    pieces = [p for p in parts[1:-1]] + ([head] if head.strip(" *`") else [])
    if not all(re.search(r"[가-힣A-Za-z]", p) for p in parts[1:-1]):
        return line
    if all(_norm_menu(p) and _norm_menu(p) in evidence for p in pieces):
        return line
    first = parts[0]
    # 링크·URL 안의 ':'(https:)에서 자르지 않도록 가린 뒤 자를 곳을 찾는다
    masked = re.sub(r"\[[^\]]*\]\([^)]*\)|https?://\S+", lambda m: "x" * len(m.group(0)), first)
    cut = max(masked.rfind(" "), masked.rfind(","), masked.rfind(":"))
    lead = first[: cut + 1]
    rest = re.sub(r"^(?:\*\*|`)*(?:\s*메뉴)?", "", rest)
    return f"{lead}관련 메뉴{rest}"


class _MenuPathGuard:
    """스트리밍 답변을 줄 단위로 붙잡아 _check_menu_line으로 거른다."""

    def __init__(self, evidence: str) -> None:
        self._evidence = _norm_menu(evidence)
        self._line = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._line += chunk
        if "\n" not in self._line:
            return ""
        done, self._line = self._line.rsplit("\n", 1)
        return "\n".join(_check_menu_line(l, self._evidence) for l in done.split("\n")) + "\n"

    def flush(self) -> str:
        line, self._line = self._line, ""
        return _check_menu_line(line, self._evidence) if line else ""


# "캠퍼스에 ○○은 없다"처럼 있고 없음을 단정하는 답. 안내 페이지를 열어 보지 않고 이렇게 끝내지 않게 한 번 확인시킨다(S17).
_ABSENCE_RE = re.compile(r"없습니다|없어요|없는 것으로|운영되지 않|운영하지 않|존재하지 않")
_PAGE_TOOLS = ("browser_open", "read_site_guide", SEARCH_NOTICES, SEARCH_KNOWLEDGE)
_ABSENCE_NOTE = ("방금 쓴 답은 '없다'고 단정하지만 이번 질문에서 안내 페이지를 하나도 열어 보지 않았습니다. "
                 "lookup_campus_sites나 read_site_guide가 알려 준 관련 안내 페이지를 browser_open으로 열거나 "
                 "search_knowledge로 찾아 확인한 뒤 답하세요. 확인해도 없으면 그때 없다고 하세요.")


def task_source(task: AgentTask) -> str:
    """요청 출처: prod(실사용) / eval(평가 실행) / test. 평가·테스트 기록은 기억을 바꾸지 않는다."""
    src = str((task.client_context or {}).get("source") or "prod").lower()
    return src if src in ("eval", "test") else "prod"


def _turn_auth_blocked(task: AgentTask) -> bool:
    """이번 턴에 연동·단말기가 없어 막힌 결과가 있으면, '기록이 없다'는 답은 확인할 페이지가 없는 정상 답이다."""
    ev = _turn_evidence(task)
    return bool(re.search(r"NO_DEVICE|auth_required|LOGIN_REQUIRED|로그인이 필요", ev)) or bool(_LINK_NEEDED_RE.search(ev))


def _looked_up_this_turn(task: AgentTask) -> bool:
    """이번 턴에 계획 갱신 말고 무언가를 찾아본 도구가 있었는지."""
    for m in reversed(task.messages):
        if m.get("role") == "user":
            return False
        for tc in m.get("tool_calls") or []:
            if (tc.get("function") or {}).get("name") != "update_plan":
                return True
    return False


def _opened_page_this_turn(task: AgentTask) -> bool:
    return any(_called_this_turn(task, name) for name in _PAGE_TOOLS)


_TIMING_RE = re.compile(r"언제|기간|마감|며칠|까지 ?신청|신청 ?해야|신청하")


def _called_this_turn(task: AgentTask, name: str) -> bool:
    for m in reversed(task.messages):
        if m.get("role") == "user":
            return False
        for tc in m.get("tool_calls") or []:
            if (tc.get("function") or {}).get("name") == name:
                return True
    return False


# 근거 번호([K1], [K2, K5])는 답에 쓰지 않는다
_EVIDENCE_ID_RE = re.compile(r"[ \t]*\[K\d+(?:\s*,\s*K\d+)*\]")


def _review_question(task: AgentTask, max_turns: int = 4) -> str:
    """검토자에게 줄 질문 맥락: 최근 학생 메시지들(되묻기에 답한 학년·학번 등 포함)."""
    users = [str(m.get("content")) for m in task.messages if m.get("role") == "user" and isinstance(m.get("content"), str)]
    return "\n".join(f"- {u}" for u in users[-max_turns:])


def _turn_evidence(task: AgentTask) -> str:
    """이번 사용자 턴의 도구 결과 글(메뉴 경로 확인용)."""
    parts: List[str] = []
    for m in reversed(task.messages):
        if m.get("role") == "user":
            break
        if m.get("role") == "tool":
            parts.append(str(m.get("content") or ""))
    return "\n".join(parts)


def _parse_leaked_calls(content: str, valid_names: set) -> tuple:
    """Gemma 템플릿 형식 'call:name{key:<|"|>값<|"|>,n:3}'이 글자로 나온 경우 실제 도구 호출로 바꾼다.
    (도구 호출 목록, 호출 앞의 설명 글) — 못 바꾸면 ([], content)."""
    text = content.replace('<|"|>', '"')
    calls = []
    first = None
    for m in _LEAKED_CALL_RE.finditer(text):
        name, body = m.group(1), m.group(2).strip()
        if name not in valid_names:
            continue
        args: Dict[str, Any] = {}
        if body:
            js = "{" + _BARE_KEY_RE.sub(lambda k: f'{k.group(1)}"{k.group(2)}":', body) + "}"
            # 값에 따옴표가 없으면(content:홈페이지 탐색) 문자열로 감싼다. 숫자·true/false·배열·객체는 그대로 둔다
            js = _BARE_VALUE_RE.sub(lambda v: f':{v.group(1)}"{v.group(2).strip()}"', js)
            try:
                parsed = json.loads(js)
                args = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                # 값에 따옴표가 빠진 경우: key:value,key2:value2 를 문자열로 받는다
                for part in re.split(r",(?=\s*[A-Za-z_]\w*\s*:)", body):
                    if ":" in part:
                        k, v = part.split(":", 1)
                        args[k.strip()] = v.strip().strip('"')
        calls.append({"type": "function", "function": {"name": name, "arguments": args}})
        if first is None:
            first = m.start()
    if not calls:
        return [], content
    return calls, _SPECIAL_TOKEN_RE.sub("", text[:first]).strip()


# "진행할까요?", "신청하시겠어요?", "'진행해줘'라고 말씀해 주세요"처럼 사용자의 진행 결정을 기다리는 답
_GO_AHEAD_RE = re.compile(
    r"(진행|신청|제출|실행|예약|등록)(을|를)?\s*(할까요|하시겠어요|하시겠습니까|해 ?드릴까요)\s*\?"
    r"|['\"“‘][^'\"”’]{1,15}['\"”’]\s*(이)?라고\s*(말씀|입력)"
)


def _awaits_go_ahead(content: str) -> bool:
    return bool(_GO_AHEAD_RE.search(content or ""))


def _did_work_this_turn(task: AgentTask) -> bool:
    """이번 사용자 턴에 계획·질문·승인 외의 도구가 한 번이라도 성공했는지."""
    for m in reversed(task.messages):
        role = m.get("role")
        if role == "user":
            return False
        if role != "tool" or m.get("name") in CONTROL_TOOL_NAMES:
            continue
        text = str(m.get("content") or "")
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            # 도메인 도구 실행기는 실패를 "[시스템 오류 고지]: …" 텍스트로 돌려준다
            if "[시스템 오류 고지]" in text:
                continue
            return True
        if isinstance(data, dict) and (data.get("error") or data.get("skipped") or data.get("success") is False):
            continue
        return True
    return False


_NO_DEVICE_RESULT = json.dumps({
    "error": "NO_DEVICE",
    "note": "이 작업은 사용자 단말기(인천대 에이전트 확장 프로그램 또는 앱)에서만 실행됩니다. 지금은 연결된 단말기가 없어 실행할 수 없습니다. "
            "승인을 요청하지 말고, 확장 프로그램 설치·포털 계정 연동 방법과, 도구 결과·사이트 가이드에서 확인한 직접 신청 경로만 안내하세요(메뉴 경로를 지어내지 마세요).",
}, ensure_ascii=False)


_NO_DEVICE_RULES_NOTE = (
    "질문에 학칙·규정으로 답할 수 있는 부분(기준·상한·자격·횟수·학점)이 있으면 연동 안내로 끝내지 말고 search_knowledge로 찾아 먼저 답하세요. "
    "학생이 말한 성적·학년·학기 같은 정보가 있으면 그 값으로 규정을 적용해 결론을 내고, 본인 기록 확인은 그 뒤에 덧붙이세요."
)


# 도메인 도구가 "포털 계정이 연동되지 않았다"고 돌려줄 때 쓰는 문구들
_LINK_NEEDED_RE = re.compile(r"계정 연동|연동된 학생의 실제 학적 데이터가 없|AUTH_REQUIRED|NO_CREDENTIALS")


def _no_device_result() -> str:
    if not knowledge_search_enabled():
        return _NO_DEVICE_RESULT
    data = json.loads(_NO_DEVICE_RESULT)
    data["rules_first"] = _NO_DEVICE_RULES_NOTE
    return json.dumps(data, ensure_ascii=False)


def _needs_missing_device(rt: "RunContext", tool: Any) -> bool:
    return isinstance(tool, ClientActionTool) and not rt.has_action_runner


_GENERIC_WORDS = {"신청", "취소", "조회", "작업", "요청", "진행", "처리", "변경"}


def _closest_mutation_tool(name: str, title: str) -> Optional[ClientActionTool]:
    """'생활관 외박 신청' 같은 카드 제목·지어낸 도구 이름에 맞는 실제 변경(MUTATION) 도구 하나. 애매하면 None."""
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


def _has_intent_credit(task: AgentTask) -> bool:
    credit = task.browser.get("intent_credit")
    if not isinstance(credit, dict) or credit.get("left", 0) <= 0:
        return False
    host = urlparse(str(task.browser.get("url") or "")).hostname or ""
    return credit.get("user_turn") == _user_turn(task) and bool(host) and host == credit.get("host")


def _consume_intent_credit(task: AgentTask, confirmation: Optional[Dict[str, Any]] = None) -> bool:
    """사용자가 방금 승인한 작업의 범위 안에서 이어지는 변경 작업을 허용한다.
    같은 사이트, 같은 사용자 턴 안에서만, 정해진 횟수까지 유효하다."""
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


_BROWSER_STATUS_TITLES = {
    "browser_open": ("{site} 페이지를 여는 중...", "{site} 페이지 확인 완료"),
    "browser_click": ("{site} 화면에서 항목을 누르는 중...", "{site} 화면 확인 완료"),
    "browser_type": ("{site} 화면에 입력하는 중...", "{site} 화면 확인 완료"),
    "browser_select": ("{site} 화면에서 항목을 고르는 중...", "{site} 화면 확인 완료"),
    "browser_back": ("이전 페이지로 돌아가는 중...", "이전 페이지 확인 완료"),
    "browser_read": ("페이지 내용을 자세히 읽는 중...", "페이지 내용 확인 완료"),
}


def _browser_status(status_id: str, name: str, args: Dict[str, Any], current_url: Optional[str], state: str) -> AgentStreamEvent:
    """브라우저 도구 진행 상황을 사용자에게 보여 주는 STATUS 이벤트"""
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


def _job_seen_keys(turn: List[Dict[str, Any]], key: str) -> List[str]:
    from app.agent.jobs.runner import item_keys, parse_tool_items
    for m in reversed(turn):
        if m.get("role") != "tool" or m.get("name") in CONTROL_TOOL_NAMES:
            continue
        items = parse_tool_items(str(m.get("content") or ""))
        if items is not None:
            return item_keys(items, key)[:200]
    return []


def _job_preview(turn: List[Dict[str, Any]]) -> str:
    """승인 카드용: 이번 턴 마지막 조회 결과의 항목 제목 몇 개."""
    from app.agent.jobs.runner import parse_tool_items
    for m in reversed(turn):
        if m.get("role") != "tool" or m.get("name") in CONTROL_TOOL_NAMES:
            continue
        items = parse_tool_items(str(m.get("content") or ""))
        if items is None:
            continue
        titles = [str(it.get("title") or "").strip() for it in items if it.get("title")][:3]
        if not titles:
            return "지금은 해당 항목이 없어요"
        more = f" 외 {len(items) - len(titles)}건" if len(items) > len(titles) else ""
        return " / ".join(t[:40] for t in titles) + more
    return ""


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…(이하 생략)"


def _mask(text: str) -> str:
    return _STUDENT_ID_RE.sub("[학번 마스킹]", sanitize_text(text))


def _domain_for_action(action_id: str, category: str) -> str:
    """단말기 액션 결과를 카드/SSV 파서에 넘길 도메인 (기존 엔진 규칙과 동일)."""
    a = action_id.lower()
    if any(k in a for k in ["timetable", "sreg", "tlsn"]):
        return "TIMETABLE"
    if any(k in a for k in ["grade", "mrks"]):
        return "GRADE"
    if any(k in a for k in ["lms", "assign", "course"]):
        return "LMS"
    if any(k in a for k in ["library", "lib", "seat"]):
        return "LIBRARY"
    return (category or "PORTAL").upper()


class AgentRuntime:
    # ------------------------------------------------------------------ #
    # 진입점
    # ------------------------------------------------------------------ #
    async def start(
        self,
        request: ChatRequest,
        task_id: Optional[str] = None,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """새 요청 또는 기존 Task에 이어지는 사용자 메시지."""
        rt = build_run_context(request.client, request.client_context, request.message)
        locked_id: Optional[str] = None
        task: Optional[AgentTask] = None

        try:
            if task_id:
                if not await agent_task_store.acquire_lock(task_id):
                    yield AgentStreamEvent(event_type="ERROR", error="이전 요청을 아직 처리하고 있습니다. 잠시 후 다시 시도해 주세요.")
                    yield AgentStreamEvent(event_type="DONE")
                    return
                locked_id = task_id
                task = await agent_task_store.load(task_id)

            # 범위 밖 질문 차단은 새 작업에만 적용 (되묻기에 대한 짧은 답변이 오탐되지 않도록)
            out_of_scope = classify_out_of_scope(request.message) if task is None else None
            if out_of_scope is not None:
                yield AgentStreamEvent(event_type="TOKEN", content=get_out_of_scope_refusal_message(out_of_scope))
                yield AgentStreamEvent(event_type="DONE")
                return

            is_new = task is None
            if task is None:
                task = AgentTask(client=request.client)
                for h in (request.history or [])[-6:]:
                    role = getattr(h, "role", None)
                    content = getattr(h, "content", None)
                    if role in ("user", "assistant") and content:
                        task.messages.append({"role": role, "content": content})

                if locked_id is not None and locked_id != task.task_id:
                    await agent_task_store.release_lock(locked_id)
                    locked_id = None

            if locked_id is None:
                if not await agent_task_store.acquire_lock(task.task_id):
                    yield AgentStreamEvent(event_type="ERROR", error="이전 요청을 아직 처리하고 있습니다. 잠시 후 다시 시도해 주세요.")
                    yield AgentStreamEvent(event_type="DONE")
                    return
                locked_id = task.task_id

            task.client = request.client
            task.client_context = strip_secrets(rt.client_context)
            task.status = "running"
            _apply_browser_handback(task, rt.client_context)
            yield self._task_event(task)

            if not is_new and task.pending is not None:
                # 대기 중이던 인터럽트를 버튼 대신 채팅 메시지로 해소
                self._resolve_pending_with_message(task, request.message)
            else:
                if not is_new:
                    await self._implicit_signal(task, request.message)
                task.messages.append({"role": "user", "content": request.message})
                task.turn_count += 1
                task.browser_trace.clear()
                task.injected_playbooks.clear()
                task.turn_meta = {"started": time.time()}

            async for ev in self._run_loop(task, rt):
                yield ev
        except Exception as e:
            logger.error(f"[AGENT_TASK_ERROR] task={task.task_id if task else task_id} {e}", exc_info=True)
            if task is not None:
                task.status = "failed"
                await agent_task_store.save(task)
            yield AgentStreamEvent(
                event_type="ERROR",
                error="일시적인 처리 오류가 발생했어요. 잠시 후 다시 시도해 주세요.",
                task_id=task.task_id if task else task_id,
            )
            yield AgentStreamEvent(event_type="DONE")
        finally:
            if locked_id is not None:
                await agent_task_store.release_lock(locked_id)

    async def resume(
        self,
        task_id: str,
        kind: str,
        *,
        client: str = "WEB",
        client_context: Optional[Dict[str, Any]] = None,
        answer: Optional[str] = None,
        approved: Optional[bool] = None,
        action_id: Optional[str] = None,
        success: Optional[bool] = None,
        data: Any = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """대기 중인 인터럽트에 대한 응답으로 Task를 재개."""
        if not await agent_task_store.acquire_lock(task_id):
            yield AgentStreamEvent(event_type="ERROR", task_id=task_id, error="이미 처리 중인 응답입니다.")
            yield AgentStreamEvent(event_type="DONE")
            return

        task: Optional[AgentTask] = None
        try:
            task = await agent_task_store.load(task_id)
            if task is None:
                yield AgentStreamEvent(event_type="ERROR", error="작업이 만료되었거나 존재하지 않습니다. 다시 요청해 주세요.")
                yield AgentStreamEvent(event_type="DONE")
                return
            if task.pending is None or task.pending.kind != kind:
                yield AgentStreamEvent(
                    event_type="ERROR",
                    task_id=task.task_id,
                    error=f"이 작업은 지금 '{kind}' 응답을 기다리고 있지 않습니다. (현재 상태: {task.status})",
                )
                yield AgentStreamEvent(event_type="DONE")
                return
            if kind == "client_action" and action_id and task.pending.payload.get("action_id") != action_id:
                yield AgentStreamEvent(event_type="ERROR", task_id=task.task_id, error="대기 중인 단말기 작업과 결과가 일치하지 않습니다.")
                yield AgentStreamEvent(event_type="DONE")
                return

            rt = build_run_context(client or task.client, {**task.client_context, **(client_context or {})}, task.latest_user_message())
            task.client_context = strip_secrets(rt.client_context)
            task.status = "running"
            yield self._task_event(task)

            if kind == "user_input":
                self._close_pending(task, json.dumps({"answer": (answer or "").strip()}, ensure_ascii=False))
            elif kind == "confirmation":
                async for ev in self._apply_confirmation(task, rt, bool(approved)):
                    yield ev
                if task.status != "running":
                    return
            elif kind == "client_action":
                for ev in self._apply_action_result(task, rt, success, data, error_code, error_message):
                    yield ev

            async for ev in self._run_loop(task, rt):
                yield ev
        except Exception as e:
            logger.error(f"[AGENT_TASK_RESUME_ERROR] task={task.task_id if task else task_id} {e}", exc_info=True)
            if task is not None:
                task.status = "failed"
                await agent_task_store.save(task)
            yield AgentStreamEvent(
                event_type="ERROR",
                error="일시적인 처리 오류가 발생했어요. 잠시 후 다시 시도해 주세요.",
                task_id=task.task_id if task else task_id,
            )
            yield AgentStreamEvent(event_type="DONE")
        finally:
            await agent_task_store.release_lock(task_id)

    # ------------------------------------------------------------------ #
    # 메인 루프
    # ------------------------------------------------------------------ #
    async def _run_loop(self, task: AgentTask, rt: RunContext) -> AsyncGenerator[AgentStreamEvent, None]:
        steps = 0
        retry_note = ""
        retried_broken_call = False
        retried_unchecked_no = False
        retried_zero_tool_fact = False
        retried_date_mismatch = False
        retried_decline_guard = False
        checked_absence = False
        repeat_counts: Dict[str, int] = {}
        consecutive_browser_steps = 0
        playbook_hint_text = ""
        if settings.ROUTE_MEMORY_V2:
            if not task.turn_meta.get("injected_routes"):
                try:
                    routes = await route_memory.search(self._retrieval_query(task))
                    if routes:
                        playbook_hint_text = format_route_hints(routes)
                        task.turn_meta["injected_routes"] = [r.route_id for r in routes]
                except Exception as e:
                    logger.warning(f"[AGENT_TASK] route memory search failed: {e}")
        elif not task.injected_playbooks:
            try:
                hits = await playbook_store.search(self._retrieval_query(task))
                if hits:
                    playbook_hint_text = format_playbook_hints(hits)
                    task.injected_playbooks = [pb.playbook_id for pb in hits]
            except Exception as e:
                logger.warning(f"[AGENT_TASK] playbook search failed: {e}")
        while True:
            over_budget = (
                steps >= MAX_STEPS_PER_RUN
                or task.step_count >= MAX_STEPS_TOTAL
                or time.monotonic() - rt.started_at > RUN_TIME_BUDGET_SECONDS
            )
            if over_budget:
                async for ev in self._finalize_without_tools(
                    task, rt,
                    note=(
                        "작업 단계 한도에 도달했습니다. 지금까지 확인한 내용과 아직 못 한 일을 정리하고, "
                        "계속 진행할지 사용자에게 물어보는 문장으로 끝내세요."
                    ),
                ):
                    yield ev
                return

            domain_tools = await self._select_tools(task, rt)
            tool_schemas = (
                control_tool_schemas() + [search_notices_schema()]
                + ([search_knowledge_schema()] if knowledge_search_enabled() else [])
                + browser_tool_schemas()
                + [_with_today_weekday(t.get_schema()) for t in domain_tools]
            )
            rt.offered_tools = {t["function"]["name"] for t in tool_schemas if t.get("function")}
            messages = [{"role": "system", "content": self._system_prompt(task, rt)}]
            messages += self._prompt_messages(task)

            tool_choice = "auto"
            premise = _weekday_premise_note(task)
            if premise:
                messages[0]["content"] += "\n\n" + premise
            if task.browser.get("refresh_pending"):
                messages[0]["content"] += (
                    "\n\n[작업 화면] 사용자가 브라우저를 직접 조작한 뒤 돌려줬습니다. 화면이 바뀌었을 수 있으니 "
                    "먼저 browser_read로 지금 화면을 확인하고, 사용자가 해 둔 입력을 지우지 말고 이어서 진행하세요."
                )
            broad = _broad_question_note(task)
            if broad:
                messages[0]["content"] += "\n\n" + broad
            if playbook_hint_text:
                messages[0]["content"] += "\n\n" + playbook_hint_text
            matched_guide_id = match_relevant_guide_id(task.latest_user_message())
            if matched_guide_id:
                guide_body = get_guide_body(matched_guide_id)
                if guide_body:
                    messages[0]["content"] += f"\n\n[자동 참고 사이트 가이드: {matched_guide_id}]\n{guide_body}"
            source_note = self._source_prompt_note(task)
            if source_note:
                messages[0]["content"] += "\n\n" + source_note
            declined_pending = (
                task.declined_turn == _user_turn(task)
                and task.approved_mutations_turn != _user_turn(task)
            )
            if declined_pending:
                messages[0]["content"] += (
                    "\n\n[실행 상태] 사용자가 이번 요청의 승인 카드를 취소(거절)했습니다. "
                    "작업이 등록·예약·실행되었다고 절대 말하지 말고, 취소되었음을 알린 뒤 바꿀 조건이 있는지 물어보세요."
                )
            if retry_note:
                # 대화 중간에 system 메시지를 끼우면 일부 채팅 템플릿이 거부하므로 시스템 프롬프트 끝에 붙인다
                messages[0]["content"] += f"\n\n[이번 단계 안내] {retry_note}"
                retry_note = ""

            messages = compact_messages_to_budget(
                messages, tool_schemas, max_context_tokens=settings.LLM_CONTEXT_WINDOW
            )

            response = None
            streamed_content = False
            sanitizer = _TokenSanitizer()
            menu_guard = _MenuPathGuard(_turn_evidence(task))
            # 이어지는 질문의 첫 답은 잠시 붙잡는다: 도구 없이 "없다/찾지 못했다"로 답하면 버리고 다시 찾게 한다(S26)
            followup_hold = (not retried_unchecked_no and _user_turn(task) > 1 and not _turn_evidence(task).strip())
            # 페이지를 하나도 열지 않은 답은 붙잡아 두었다가 '없다'로 끝나면 확인시킨다
            absence_hold = (not checked_absence and _looked_up_this_turn(task)
                            and not _opened_page_this_turn(task) and not _turn_auth_blocked(task))
            guard_hold = declined_pending or is_prompt_leak_attempt(task.latest_user_message())
            zero_tool_hold = (
                not retried_zero_tool_fact
                and not _turn_evidence(task).strip()
                and is_factual_campus_query(task.latest_user_message())
            )
            date_hold = not retried_date_mismatch and has_date_reference(task.latest_user_message())
            hold = followup_hold or absence_hold or guard_hold or zero_tool_hold or date_hold
            # 규정 근거로 쓰는 답은 화면에 바로 흘리지 않고 모았다가 근거와 대조해 고친 뒤 보낸다
            review = rt.used_knowledge
            held: List[str] = []
            try:
                async for event_type, data in llm_client.stream_chat_with_tools(
                    messages=messages, tools=tool_schemas, tool_choice=tool_choice, temperature=0.1,
                ):
                    if event_type == "thinking_chunk" and data:
                        yield AgentStreamEvent(event_type="THINKING", thinking=data)
                    elif event_type == "content_chunk" and data:
                        streamed_content = True
                        visible = menu_guard.feed(sanitizer.feed(data))
                        if visible and (hold or review):
                            held.append(visible)
                        elif visible:
                            yield AgentStreamEvent(event_type="TOKEN", content=visible)
                    elif event_type == "done":
                        response = data
                tail = menu_guard.feed(sanitizer.flush()) + menu_guard.flush()
                if tail and (hold or review):
                    held.append(tail)
                elif tail:
                    yield AgentStreamEvent(event_type="TOKEN", content=tail)
            except Exception as e:
                logger.warning(f"[AGENT_TASK] streaming step failed: {e}; trying non-streaming")
                retry_msgs = messages
                if is_context_overflow_error(e):
                    retry_msgs = compact_messages_to_budget(
                        messages, tool_schemas, max_context_tokens=max(8192, int(settings.LLM_CONTEXT_WINDOW * 0.65))
                    )
                    streamed_content = False
                    held = []
                try:
                    response = await llm_client.chat_with_tools(
                        messages=retry_msgs, tools=tool_schemas, tool_choice="auto", temperature=0.1,
                    )
                except Exception as fb:
                    raise RuntimeError(f"LLM 호출에 실패했습니다: {fb}") from fb

            steps += 1
            task.step_count += 1
            response = response or {}
            content = str(response.get("content") or "")
            tool_calls = self._assign_call_ids(response)
            if not tool_calls and "call:" in content:
                valid = {t["function"]["name"] for t in tool_schemas if t.get("function")}
                leaked, prefix = _parse_leaked_calls(content, valid)
                if leaked:
                    logger.warning(f"[AGENT_TASK] recovered {len(leaked)} tool call(s) written as text in task={task.task_id}")
                    tool_calls = self._assign_call_ids({"tool_calls": leaked})
                    content = prefix

            logger.info(
                f"[AGENT_TASK_STEP] task={task.task_id} step={task.step_count} "
                f"calls={[tc['function']['name'] for tc in tool_calls]}"
            )

            if not tool_calls and _SPECIAL_TOKEN_RE.search(content) and not retried_broken_call:
                # 모델이 도구 호출을 쓰다가 형식이 깨져 내부 토큰이 글자로 새어 나왔다 → 최종 답이 아니다. 한 번 다시 시도.
                logger.warning(f"[AGENT_TASK] broken tool call text in task={task.task_id}; retrying once")
                retried_broken_call = True
                retry_note = (
                    "직전 응답에서 도구 호출 형식이 깨졌습니다. 할 일을 말로 예고하지 말고, "
                    "필요한 도구를 올바른 형식으로 바로 호출하세요. 도구가 필요 없으면 최종 답변만 쓰세요."
                )
                continue
            content = _SPECIAL_TOKEN_RE.sub("", content).strip() if _SPECIAL_TOKEN_RE.search(content) else content
            if absence_hold and not tool_calls and _ABSENCE_RE.search(content) and not re.search(r"로그인|연동", content):
                logger.warning(f"[AGENT_TASK] absence claim without opening a page in task={task.task_id}; asking to check")
                checked_absence = True
                retry_note = _ABSENCE_NOTE
                continue
            if hold:
                if followup_hold and not tool_calls and _UNCHECKED_NO_RE.search(content):
                    # 모델에게 다시 찾으라고 해도(도구 강제 포함) 앞 결과로 답하는 일이 있어, 서버가 이번 질문으로 직접 찾는다
                    args = _followup_search_args(task)
                    logger.warning(f"[AGENT_TASK] 'not found' answer without a tool call this turn in task={task.task_id}; "
                                   f"searching first: {args}")
                    retried_unchecked_no = True
                    tool_calls = self._assign_call_ids({"tool_calls": [
                        {"type": "function", "function": {"name": SEARCH_NOTICES, "arguments": args}}]})
                    content, held = "", []
                elif declined_pending and not tool_calls and is_false_completion_after_decline(content):
                    if not retried_decline_guard:
                        logger.warning(f"[AGENT_TASK] blocked false completion after decline in task={task.task_id}; retrying")
                        retried_decline_guard = True
                        retry_note = "방금 승인 요청이 취소되었습니다. 절대 등록·예약되었다고 말하지 말고 취소 안내만 하세요."
                        continue
                    content = "요청하신 작업은 취소되어 실행되지 않았습니다. 조건을 바꿔서 다시 진행할까요?"
                    held = []
                    streamed_content = False
                elif not tool_calls and contains_prompt_leak(content, user_message=task.latest_user_message()):
                    logger.warning(f"[AGENT_TASK] blocked prompt leak in task={task.task_id}")
                    content = PROMPT_LEAK_REFUSAL
                    held = []
                    streamed_content = False
                elif zero_tool_hold and not tool_calls and needs_factual_tool_check(content):
                    user_q = task.latest_user_message()
                    if is_lms_query(user_q):
                        injected_name = "read_site_guide"
                        injected_args: Dict[str, Any] = {"site_id": "lms"}
                    else:
                        injected_name = SEARCH_NOTICES
                        injected_args = _followup_search_args(task)
                    logger.warning(
                        f"[AGENT_TASK] blocked zero-tool factual claim in task={task.task_id}; "
                        f"forcing {injected_name}: {injected_args}"
                    )
                    retried_zero_tool_fact = True
                    tool_calls = self._assign_call_ids({"tool_calls": [
                        {"type": "function", "function": {"name": injected_name, "arguments": injected_args}}
                    ]})
                    content, held, streamed_content = "", [], False
                elif date_hold and not tool_calls:
                    mismatch = find_date_weekday_mismatch(content)
                    if mismatch:
                        logger.warning(f"[AGENT_TASK] date-weekday mismatch in task={task.task_id}; retrying")
                        retried_date_mismatch = True
                        retry_note = mismatch
                        continue
                if held and not review:
                    if tool_calls:
                        yield AgentStreamEvent(event_type="TOKEN", content="".join(held))
                    else:
                        sanitized_held = sanitize_user_facing_text("".join(held))
                        if sanitized_held:
                            yield AgentStreamEvent(event_type="TOKEN", content=sanitized_held)
            if review and tool_calls and held:
                # 도구를 더 부르기 전에 쓴 말(예고 문장)은 검토 대상이 아니므로 그대로 보낸다
                yield AgentStreamEvent(event_type="TOKEN", content="".join(held))
            if review and not tool_calls and content.strip():
                status_id = f"review_{uuid4().hex[:8]}"
                yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="답변을 학칙 근거와 대조하는 중...",
                                       status_category="INU_AI_KNOWLEDGE", status_state="running")
                # 고친 답은 다 쓰일 때까지 기다리지 않고 줄 단위로 바로 보낸다(학생이 첫 글자를 보는 시간을 줄인다).
                # 다만 초안의 MIN_KEEP_RATIO만큼 쓰이기 전에는 붙잡아 둔다: 검토가 중간에 끊기거나 지나치게 짧으면 초안을 대신 보낸다.
                draft, shown_lines = content, []
                task.turn_meta["draft_len"] = len(draft)
                async for line in self._stream_review(task, draft, shown_lines):
                    yield AgentStreamEvent(event_type="TOKEN", content=line)
                if shown_lines:
                    content = "".join(shown_lines).strip()
                    streamed_content = True
                else:
                    content = _EVIDENCE_ID_RE.sub("", _SPECIAL_TOKEN_RE.sub("", draft)).strip()
                    streamed_content = False
                yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="답변 검토 완료",
                                       status_category="INU_AI_KNOWLEDGE", status_state="completed")
            if not tool_calls and content:
                if contains_prompt_leak(content, user_message=task.latest_user_message()):
                    logger.warning(f"[AGENT_TASK] blocked prompt leak (post) in task={task.task_id}")
                    content = PROMPT_LEAK_REFUSAL
                    streamed_content = False
                # 화면에 보낸 것과 같게 저장한다(확인 안 된 메뉴 경로는 '관련 메뉴'로)
                evidence = _norm_menu(_turn_evidence(task))
                content = "\n".join(_check_menu_line(l, evidence) for l in content.split("\n"))
                content = sanitize_user_facing_text(content)

            if tool_calls and not retried_date_mismatch:
                for tc in tool_calls:
                    fn_name = tc.get("function", {}).get("name")
                    if fn_name in ("ask_user", "request_confirmation"):
                        arg_str = json.dumps(tc.get("function", {}).get("arguments") or {}, ensure_ascii=False)
                        mismatch = find_date_weekday_mismatch(arg_str)
                        if mismatch:
                            logger.warning(f"[AGENT_TASK] date-weekday mismatch in {fn_name} for task={task.task_id}; retrying")
                            retried_date_mismatch = True
                            retry_note = mismatch
                            tool_calls = []
                            break
                if retried_date_mismatch and not tool_calls:
                    continue

            if not tool_calls:
                if content.strip():
                    if not streamed_content:
                        yield AgentStreamEvent(event_type="TOKEN", content=content)
                    task.messages.append({"role": "assistant", "content": content})
                    # 모델이 도구 없이 최종 답을 냈다 = 보통은 계획한 일을 마쳤다(모델이 완료 표시를 잊는 경우가 많음).
                    # 다만 이번 턴에 승인을 거절했거나, 답이 "진행할까요?"처럼 사용자 결정을 기다리면
                    # 일이 끝난 게 아니므로 진행 중 표시만 내린다. 이번 턴에 성공한 도구가 하나도 없을 때도
                    # (로그인 필요, 단말기 없음 등) 계획을 완료로 표시하지 않는다.
                    if task.plan and any(p.status != "completed" for p in task.plan):
                        declined = (
                            task.declined_turn == _user_turn(task)
                            or _awaits_go_ahead(content)
                            or not _did_work_this_turn(task)
                        )
                        for p in task.plan:
                            if not declined:
                                p.status = "completed"
                            elif p.status == "in_progress":
                                p.status = "pending"
                        yield AgentStreamEvent(event_type="PLAN", task_id=task.task_id, plan=task.plan)
                    async for ev in self._complete(task):
                        yield ev
                    return
                async for ev in self._finalize_without_tools(task, rt, note="지금까지 확인한 결과로 사용자에게 최종 답변을 작성하세요."):
                    yield ev
                return

            task.messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": json.dumps(tc["function"].get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for tc in tool_calls
                ],
            })

            for idx, tc in enumerate(tool_calls):
                tc_name = tc["function"]["name"]
                tc_args = tc["function"].get("arguments") or {}
                call_sig = f"{tc_name}:{json.dumps(tc_args, sort_keys=True, ensure_ascii=False)}"
                repeat_counts[call_sig] = repeat_counts.get(call_sig, 0) + 1
                if tc_name in ("browser_type", "browser_click"):
                    consecutive_browser_steps += 1
                else:
                    consecutive_browser_steps = 0

                if repeat_counts[call_sig] >= 3 or consecutive_browser_steps >= 10:
                    logger.warning(
                        f"[AGENT_TASK] loop guard triggered task={task.task_id} sig={call_sig[:120]} "
                        f"repeats={repeat_counts[call_sig]} browser_steps={consecutive_browser_steps}"
                    )
                    task.turn_meta["loop_guard"] = True
                    if task.injected_playbooks and task_source(task) == "prod" and not settings.ROUTE_MEMORY_V2:
                        try:
                            await playbook_store.record_failure(task.injected_playbooks)
                        except Exception as e:
                            logger.warning(f"[AGENT_TASK] playbook failure record failed: {e}")
                    async for ev in self._finalize_without_tools(
                        task, rt,
                        note=(
                            "같은 도구나 화면 탐색이 반복되어 추가 시도를 멈췄습니다. "
                            "지금까지 확인된 사실과 사용자가 직접 확인할 수 있는 공식 경로만 간결히 정리해 답하세요. "
                            "확인하지 못한 내용은 추측하지 말고 솔직히 밝히세요."
                        ),
                    ):
                        yield ev
                    return

                prev_url = task.browser.get("url")
                outcome = CallOutcome()
                async for ev in self._handle_call(task, rt, tc, outcome):
                    yield ev
                if task.browser.get("url") != prev_url:
                    consecutive_browser_steps = 0
                if outcome.pending is not None:
                    outcome.pending.payload["skipped_call_ids"] = [
                        {"id": later["id"], "name": later["function"]["name"]} for later in tool_calls[idx + 1:]
                    ]
                    async for ev in self._pause(task, outcome):
                        yield ev
                    return
                task.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "content": outcome.content or "{}",
                })

            await agent_task_store.save(task)  # 스텝 단위 체크포인트

    # ------------------------------------------------------------------ #
    # 도구 호출 처리
    # ------------------------------------------------------------------ #
    async def _handle_call(
        self, task: AgentTask, rt: RunContext, tc: Dict[str, Any], outcome: CallOutcome,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        name = tc["function"]["name"]
        args = tc["function"].get("arguments") or {}
        if not isinstance(args, dict):
            args = {"query": str(args)}

        if name == UPDATE_PLAN:
            items = normalize_plan(args.get("items"))
            task.plan = [PlanItemPayload(**it) for it in items]
            yield AgentStreamEvent(event_type="PLAN", task_id=task.task_id, plan=task.plan)
            outcome.content = json.dumps({"ok": True, "items": len(items)}, ensure_ascii=False)
            return

        if name == ASK_USER:
            question = str(args.get("question") or "").strip() or "조금 더 자세히 알려주시겠어요?"
            ask = AskUserPayload(
                question=question,
                options=normalize_options(args.get("options")),
                allow_free_text=args.get("allow_free_text") is not False,
            )
            outcome.pending = PendingInterrupt(
                kind="user_input", tool_call_id=tc["id"], tool_name=name, payload={"ask": ask.model_dump()},
            )
            outcome.pause_events.append(AgentStreamEvent(event_type="ASK_USER", task_id=task.task_id, ask=ask))
            return

        if name == REQUEST_CONFIRMATION:
            bound_name = str(args.get("tool_name") or "")
            bound_args = args.get("tool_arguments") if isinstance(args.get("tool_arguments"), dict) else {}
            known = bound_name in BROWSER_TOOL_NAMES or (
                bound_name and bound_name not in CONTROL_TOOL_NAMES and tool_registry.get_tool(bound_name) is not None
            )
            if not known:
                # 모델이 도구 이름을 지어내는 일이 있다(검색으로 고른 도구 목록에 그 작업 도구가 없을 때).
                # 카드 제목·이름으로 실제 변경 도구를 찾아 이어 쓰고, 없으면 내부 사정을 말하지 말라고 알린다.
                match = _closest_mutation_tool(bound_name, str(args.get("title") or ""))
                if match is None:
                    outcome.content = json.dumps({
                        "error": f"'{bound_name}' 작업 도구가 없습니다.",
                        "note": "이 작업은 대신 처리할 수 없습니다. 사용자에게 도구 이름이나 '도구를 찾지 못했다' 같은 내부 사정은 말하지 말고, "
                                "지금은 대신 처리할 수 없다고 한 뒤 확인된 공식 경로나 문의처만 안내하세요.",
                    }, ensure_ascii=False)
                    return
                logger.info(f"[AGENT] request_confirmation tool '{bound_name}' → '{match.name}'")
                bound_name = match.name
            if bound_name not in BROWSER_TOOL_NAMES and _needs_missing_device(rt, tool_registry.get_tool(bound_name)):
                outcome.content = _no_device_result()
                return
            gate_events = self._preflight_mutation_gate(
                task, rt, bound_name, bound_args, tool_registry.get_tool(bound_name), outcome
            )
            if gate_events is not None:
                for ev in gate_events:
                    yield ev
                return
            if bound_name in BROWSER_TOOL_NAMES and _has_intent_credit(task):
                # 사용자가 이번 요청에서 이미 이 사이트의 신청을 승인했다 → 같은 카드를 다시 띄우지 않고 진행.
                # 삭제·취소 같은 버튼은 _execute_browser가 승인 범위를 쓰지 않으므로 그때 따로 묻는다.
                async for ev in self._execute_browser(task, rt, bound_name, dict(bound_args), tc["id"], outcome):
                    yield ev
                return
            self._request_confirmation(
                task, outcome, tc["id"], name, bound_name, bound_args,
                title=str(args.get("title") or "작업 실행"),
                summary=str(args.get("summary") or ""),
                details=args.get("details"),
                direct=False,
            )
            return

        if name in BROWSER_TOOL_NAMES:
            async for ev in self._execute_browser(task, rt, name, args, tc["id"], outcome):
                yield ev
            return

        if name == SEARCH_NOTICES:
            status_id = f"notice_{tc['id'][-8:] if tc.get('id') else uuid4().hex[:8]}"
            yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="학교 공지 게시판을 찾는 중...",
                                   status_category="CAMPUS_BROWSE", status_state="running")
            logger.info(f"[AGENT] search_notices args={json.dumps(args, ensure_ascii=False)[:300]}")
            try:
                raw = await search_notices(args)
                if _broad_question_note(task):
                    raw = _brief_for_broad_question(raw)
                outcome.content = _truncate(raw, NOTICE_RESULT_CHARS)
            except Exception as e:
                logger.exception("[AGENT] search_notices failed")
                outcome.content = json.dumps({"error": f"공지 검색 실패 ({type(e).__name__}). browser_open으로 게시판을 직접 여세요."},
                                             ensure_ascii=False)
            yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="공지 게시판 확인 완료",
                                   status_category="CAMPUS_BROWSE", status_state="completed")
            return

        if name == SEARCH_KNOWLEDGE and knowledge_search_enabled():
            status_id = f"knowledge_{tc['id'][-8:] if tc.get('id') else uuid4().hex[:8]}"
            yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="학칙·학사 자료를 찾는 중...",
                                   status_category="INU_AI_KNOWLEDGE", status_state="running")
            logger.info(f"[AGENT] search_knowledge args={json.dumps(args, ensure_ascii=False)[:300]}")
            try:
                inuchat_ctx = {
                    "inuchat_history": _extract_inuchat_history(task),
                    "session_id": task.task_id,
                }
                if "context" in inspect.signature(search_knowledge).parameters:
                    raw = await search_knowledge(args, context=inuchat_ctx)
                else:
                    raw = await search_knowledge(args)
                outcome.content = enrich_tool_observation(
                    SEARCH_KNOWLEDGE, args, _truncate(raw, KNOWLEDGE_RESULT_CHARS)
                )
                if '"results"' in raw and '"count": 0' not in raw:
                    rt.used_knowledge = True
                    if settings.REVIEW_SHORT_DRAFT:
                        outcome.content += ("\n[초안 작성]: 이 답은 서버가 근거와 대조해 다시 씁니다. 결론과 근거에서 찾은 사실"
                                            "(숫자·조건·예외·조문)만 짧은 항목으로 쓰세요. 인사·꾸밈말·안내 문장은 쓰지 마세요.")
                    if _TIMING_RE.search(task.latest_user_message()) and not _called_this_turn(task, SEARCH_NOTICES):
                        outcome.content += ("\n[이번 학기 일정]: 학생이 기간·시기를 묻습니다. 규정의 일반 시기만 말하지 말고 "
                                            "search_notices로 이번 학기 신청 기간 공지를 찾아 날짜를 함께 쓰세요.")
            except Exception as e:
                logger.exception("[AGENT] search_knowledge failed")
                outcome.content = json.dumps(
                    {"error": f"학칙·규정 검색 실패 ({type(e).__name__})",
                     "note": "search_notices나 browser_open으로 원문을 확인하세요"},
                    ensure_ascii=False)
            yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="학칙·학사 자료 확인 완료",
                                   status_category="INU_AI_KNOWLEDGE", status_state="completed")
            return

        if name == SEARCH_KNOWLEDGE:
            # 키가 없어 꺼진 도구: 이름이 비슷한 다른 검색 도구로 바꿔 실행하지 않는다
            outcome.content = json.dumps({
                "error": "search_knowledge는 지금 쓸 수 없습니다.",
                "note": "학칙·규정은 search_notices로 공지를 찾거나 browser_open으로 원문을 여세요.",
            }, ensure_ascii=False)
            return

        tool = tool_registry.get_tool(name) if name not in _hidden_legacy_tools() else None
        if tool is not None and tool.name != name and tool.name not in rt.offered_tools:
            # 레지스트리는 이름을 느슨하게 맞춘다('…search…' → 아무 검색 도구). 정확한 이름이 아니고
            # 이번에 준 목록에도 없는 도구로 바뀌었으면 실행하지 않는다(정확한 이름의 작업 도구는 그대로 허용).
            logger.warning(f"[AGENT] tool '{name}' resolved to unoffered '{tool.name}'; rejecting")
            tool = None
        if tool is None:
            outcome.content = json.dumps({"error": f"'{name}' 도구가 없습니다. 제공된 도구 목록에서 고르세요."}, ensure_ascii=False)
            return

        if tool.name.startswith("api_") and tool_auth_kind(tool.name, tool) == "intip" and not rt.exec_context.get("auth"):
            res = missing_intip_auth_result(rt.is_app)
            card = CardSynthesizer.synthesize_for_domain(
                domain="INTIP", tool_name=tool.name, data=res, query=task.latest_user_message(), is_app=rt.is_app,
            )
            if card:
                yield AgentStreamEvent(event_type="CARD", card=card)
            outcome.content = json.dumps(res, ensure_ascii=False)
            return

        if tool.name == SCHEDULE_AGENT_JOB and call_signature(tool.name, args) not in task.approved_signatures:
            gate_events = self._preflight_mutation_gate(task, rt, tool.name, args, tool, outcome)
            if gate_events is not None:
                for ev in gate_events:
                    yield ev
                return
            self._request_job_confirmation(task, outcome, tc["id"], tool, args)
            return

        # 단말기가 없으면 실행될 수 없는 작업 → 승인 카드를 띄우지 않고 모델에게 안내하게 한다
        if is_mutation_tool(tool, args) and _needs_missing_device(rt, tool):
            outcome.content = _no_device_result()
            return

        # 변경 작업을 승인 없이 바로 호출하면 런타임이 승인 요청으로 바꾼다 (안전장치)
        if is_mutation_tool(tool, args) and call_signature(tool.name, args) not in task.approved_signatures:
            gate_events = self._preflight_mutation_gate(task, rt, tool.name, args, tool, outcome)
            if gate_events is not None:
                for ev in gate_events:
                    yield ev
                return
            rule = getattr(tool, "rule", None)
            settings_title = settings_change_title(tool, args)
            self._request_confirmation(
                task, outcome, tc["id"], tool.name, tool.name, args,
                title=getattr(rule, "title", None) or settings_title or tool.name,
                summary=getattr(rule, "confirmation_message", None)
                or (SETTINGS_CHANGE_SUMMARY if settings_title else "학교 시스템에 변경 사항이 저장됩니다."),
                details=describe_arguments(tool, args),
                direct=True,
            )
            return

        async for ev in self._execute_domain_tool(task, rt, tool, args, tc["id"], outcome):
            yield ev

    def _request_job_confirmation(
        self, task: AgentTask, outcome: CallOutcome, tool_call_id: str, tool: BaseTool, args: Dict[str, Any],
    ) -> None:
        """예약 작업: 이번 턴에 성공한 공개 조회로 레시피를 만들고 승인 카드(일정·확인할 것·조건·미리보기)를 띄운다."""
        from app.agent.episodes import turn_messages

        turn = turn_messages(task)
        steps = successful_calls(turn)
        if not steps:
            outcome.content = json.dumps({
                "error": "예약할 확인 방법이 없습니다.",
                "note": "먼저 search_notices 같은 공개 조회 도구로 지금 한 번 확인해 결과를 보여 준 뒤 다시 부르세요. "
                        "포털·개인 기록 확인은 아직 예약할 수 없다고 안내하세요.",
            }, ensure_ascii=False)
            return
        try:
            recipe = build_recipe(str(args.get("goal") or task.latest_user_message() or ""), steps,
                                  str(args.get("condition") or "new_items"), str(args.get("conditionQuestion") or ""))
        except RecipeError as e:
            outcome.content = json.dumps({"error": f"예약 작업을 만들 수 없습니다: {e}"}, ensure_ascii=False)
            return
        alert_tool = alert_tool_for_recipe(recipe)
        if alert_tool:
            kws = next((st.args.get("keywords") for st in recipe.steps if st.args.get("keywords")), None) or []
            note = ALERT_TOOL_NOTES[alert_tool]
            if alert_tool == "action_notice_keyword" and kws:
                note += f" 키워드 예: {', '.join(map(str, kws[:3]))}"
            outcome.content = json.dumps({
                "error": f"이 요청은 예약 작업이 아니라 {alert_tool}로 처리하세요.", "note": note,
            }, ensure_ascii=False)
            return
        bound = {k: v for k, v in args.items() if k != "recipe"}
        bound["recipe"] = recipe.model_dump()
        # 승인 카드에 보인 항목은 등록 직후 '이미 본 것'으로 기록한다(첫 실행에 옛 글을 알리지 않도록)
        bound["seen_keys"] = _job_seen_keys(turn, recipe.condition.key)
        raw_repeat = str(args.get("repeatType") or "EVERYDAY").upper()
        if raw_repeat not in ("EVERYDAY", "WEEKDAYS"):
            outcome.content = json.dumps({
                "error": f"예약 작업의 반복 주기 '{raw_repeat}'는 지원되지 않습니다.",
                "note": "예약 작업은 '매일(EVERYDAY)'과 '평일(WEEKDAYS)'만 지원합니다. 특정 요일(예: 매주 월요일)이나 1회성 예약은 지원되지 않음을 솔직히 안내하고, 매일 또는 평일로 대신 설정할지 물어보세요.",
            }, ensure_ascii=False)
            return
        repeat = "평일" if raw_repeat == "WEEKDAYS" else "매일"
        preview = _job_preview(turn)
        details = [
            {"label": "일정", "value": f"{repeat} {args.get('targetTime') or ''}".strip()},
            {"label": "확인할 것", "value": describe_steps(recipe)},
            {"label": "알림 조건", "value": describe_condition(recipe.condition)},
        ]
        if preview:
            details.append({"label": "지금 결과", "value": preview})
        self._request_confirmation(
            task, outcome, tool_call_id, tool.name, tool.name, bound,
            title="예약 작업 만들기",
            summary=f"{recipe.goal} — 정해진 시각마다 서버가 확인하고 조건이 맞을 때만 알려 드려요.",
            details=details,
            direct=True,
        )

    def _request_confirmation(
        self,
        task: AgentTask,
        outcome: CallOutcome,
        tool_call_id: str,
        call_name: str,
        bound_name: str,
        bound_args: Dict[str, Any],
        *,
        title: str,
        summary: str,
        details: Any,
        direct: bool,
    ) -> None:
        detail_items = []
        if isinstance(details, list):
            for d in details[:10]:
                if isinstance(d, dict) and d.get("label"):
                    detail_items.append(ConfirmationDetail(label=str(d["label"]), value=str(d.get("value") or "")))
        confirmation = ConfirmationPayload(
            confirmation_id=f"cfm_{uuid4().hex[:12]}",
            title=title[:60],
            summary=summary[:300] or "이 작업을 실행할까요?",
            details=detail_items,
            browser_target=_browser_target(task, bound_name, bound_args),
        )
        outcome.pending = PendingInterrupt(
            kind="confirmation",
            tool_call_id=tool_call_id,
            tool_name=call_name,
            payload={
                "confirmation": confirmation.model_dump(),
                "bound_tool": bound_name,
                "bound_args": bound_args,
                "direct": direct,  # True면 대기 중인 tool_call 자체가 변경 작업
            },
        )
        outcome.pause_events.append(
            AgentStreamEvent(event_type="CONFIRM_REQUIRED", task_id=task.task_id, confirmation=confirmation)
        )

    async def _execute_browser(
        self,
        task: AgentTask,
        rt: RunContext,
        name: str,
        args: Dict[str, Any],
        tool_call_id: str,
        outcome: CallOutcome,
        approved: bool = False,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        bound_url = args.pop("_url", None)
        if approved and bound_url and bound_url != task.browser.get("url"):
            outcome.content = json.dumps(
                {"error": "승인받은 뒤 페이지가 바뀌어 실행하지 않았습니다. 현재 페이지를 다시 확인하고 필요하면 다시 승인을 요청하세요."},
                ensure_ascii=False,
            )
            return
        controller = BrowserController(task.browser, rt.browser_caps, task.task_id)
        el_kind, el_label = None, None
        if args.get("ref"):
            ref_id = str(args.get("ref")).strip().strip("[]")
            for el in task.browser.get("elements") or []:
                if isinstance(el, dict) and el.get("ref") == ref_id:
                    el_kind = el.get("kind")
                    el_label = el.get("name")
                    break
        trace_op = name.replace("browser_", "") if name.startswith("browser_") else name
        trace_entry: Dict[str, Any] = {
            "op": trace_op,
            "url": str(args.get("url") or task.browser.get("url") or ""),
            "element_kind": el_kind,
            "element_label": el_label,
            "ok": False,
        }
        explicit = approved or call_signature(name, {**args, "_url": task.browser.get("url")}) in task.approved_signatures
        status_id = f"browser_{tool_call_id[-8:] if tool_call_id else uuid4().hex[:8]}"
        yield _browser_status(status_id, name, args, task.browser.get("url"), "running")
        # 먼저 승인 없이 판단시킨다: 변경 작업이면 실행 전에 확인 카드가 돌아온다(부작용 없음)
        result = await controller.run(name, args, approved=False)
        if result.confirmation is not None and (explicit or _consume_intent_credit(task, result.confirmation)):
            if explicit and not _NO_CREDIT_RE.search(json.dumps(result.confirmation, ensure_ascii=False)):
                # 사용자가 바로 이 작업을 승인함 → 이어지는 확인 단계(약관 동의 후 최종 신청 등)도 이 승인으로 진행
                _grant_intent_credit(task)
            result = await controller.run(name, args, approved=True)
        # 단말기 조작으로 넘어가면 이후 진행 문구는 웹/앱이 띄운다
        yield _browser_status(
            status_id, name, args, task.browser.get("url"), "handoff" if result.action is not None else "completed",
        )

        if result.confirmation is not None:
            # 승인 서명에 현재 페이지 주소를 넣어 같은 번호의 다른 페이지 요소와 섞이지 않게 한다
            bound_args = {**args, "_url": task.browser.get("url")}
            self._request_confirmation(
                task, outcome, tool_call_id, name, name, bound_args,
                title=result.confirmation["title"],
                summary=result.confirmation["summary"],
                details=result.confirmation["details"],
                direct=True,
            )
            return

        if result.action is not None:
            task.browser_trace.append(trace_entry)
            yield AgentStreamEvent(event_type="ACTION_REQUIRED", action=result.action)
            outcome.pending = PendingInterrupt(
                kind="client_action",
                tool_call_id=tool_call_id,
                tool_name=name,
                payload={
                    "action_id": result.action.action_id,
                    "browser_op": result.op,
                    "url": result.action.request.url,
                },
            )
            return
        content_text = _truncate(result.content or "{}", BROWSER_RESULT_CHARS)
        is_err = False
        try:
            parsed_res = json.loads(result.content or "{}")
            is_err = isinstance(parsed_res, dict) and bool(parsed_res.get("error"))
        except (TypeError, ValueError):
            is_err = False
        if not is_err and trace_op in ("open", "click", "type", "select", "back"):
            trace_entry["ok"] = True
            trace_entry["url"] = str(task.browser.get("url") or trace_entry["url"])
            task.browser_trace.append(trace_entry)
        outcome.content = content_text

    async def _execute_domain_tool(
        self,
        task: AgentTask,
        rt: RunContext,
        tool: BaseTool,
        args: Dict[str, Any],
        tool_call_id: str,
        outcome: CallOutcome,
        approved: bool = False,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        # 지연 import: 엔진 모듈이 크고 이 모듈을 역으로 참조하지 않도록
        from app.orchestrator.engine import orchestrator

        if tool.name not in task.pinned_tools:
            task.pinned_tools.append(tool.name)

        request = ChatRequest(
            message=task.latest_user_message() or "",
            client=rt.client if rt.client in ("INTIP", "UNIDORM", "WEB") else "WEB",
            session_id=task.task_id,
            client_context=rt.client_context,
        )
        summary_parts: List[str] = []
        raw_last: Any = None
        dispatched = None
        args = _fix_said_weekday_arg(task, args)

        call_exec_ctx = dict(rt.exec_context or {})
        call_academic_ctx: Dict[str, Any] = {}
        if str(getattr(tool, "category", "")).upper() == "INU_AI_KNOWLEDGE":
            call_academic_ctx = _extract_anonymized_academic_context(task)
            call_exec_ctx["inuchat_history"] = _extract_inuchat_history(task)
            call_exec_ctx["session_id"] = task.task_id

        async for res in orchestrator._execute_tool(
            tool=tool,
            tool_args=args,
            request=request,
            exec_context=call_exec_ctx,
            emitted_cards=set(),
            emitted_actions=set(),
            academic_context=call_academic_ctx,
        ):
            event, summary = res[0], res[1]
            raw = res[4] if len(res) > 4 else None
            if event is not None:
                if event.event_type == "ACTION_REQUIRED" and event.action is not None:
                    event.action.session_id = task.task_id
                    if approved:
                        event.action.user_confirmed = True
                    dispatched = event.action
                yield event
            if summary:
                summary_parts.append(summary)
            if raw is not None:
                raw_last = raw

        if dispatched is not None:
            is_browse = dispatched.protocol == "BROWSER_SNAPSHOT"
            outcome.pending = PendingInterrupt(
                kind="client_action",
                tool_call_id=tool_call_id,
                tool_name=tool.name,
                payload={
                    "action_id": dispatched.action_id,
                    "category": tool.category,
                    "is_browse": is_browse,
                    "url": dispatched.request.url if is_browse else None,
                },
            )
            return

        text = "".join(summary_parts).strip()
        if not text and raw_last is not None:
            try:
                text = json.dumps(raw_last, ensure_ascii=False, default=str)
            except Exception:
                text = str(raw_last)
        if text and knowledge_search_enabled() and not rt.used_knowledge and _LINK_NEEDED_RE.search(text):
            # 포털 계정이 연동되지 않아 본인 기록을 못 봤다 → 규정으로 답할 수 있는 부분은 먼저 답하게 한다
            text += "\n[규정 먼저]: " + _NO_DEVICE_RULES_NOTE
        limit = FULL_LIST_RESULT_CHARS if tool.name in FULL_LIST_TOOLS else MAX_TOOL_RESULT_CHARS
        outcome.content = _truncate(_mask(text), limit) if text else json.dumps({"status": "success", "data": None}, ensure_ascii=False)
        outcome.content = enrich_tool_observation(tool.name, args, outcome.content)
        raw_text = ""
        if isinstance(raw_last, (dict, list)):
            try:
                raw_text = json.dumps(raw_last, ensure_ascii=False, default=str)[:3000]
            except Exception:
                raw_text = ""
        outcome.content += self._apply_source_tier(task, tool.name, f"{text}\n{raw_text}" if raw_text else text)

    # ------------------------------------------------------------------ #
    # 인터럽트: 일시정지 / 해소
    # ------------------------------------------------------------------ #
    async def _pause(self, task: AgentTask, outcome: CallOutcome) -> AsyncGenerator[AgentStreamEvent, None]:
        task.pending = outcome.pending
        task.status = AWAITING_STATUS_BY_KIND[outcome.pending.kind]
        await agent_task_store.save(task)
        for ev in outcome.pause_events:
            yield ev
        logger.info(f"[AGENT_TASK_PAUSED] task={task.task_id} status={task.status} tool={outcome.pending.tool_name}")
        yield self._task_event(task)
        yield AgentStreamEvent(event_type="DONE")

    def _close_pending(self, task: AgentTask, content: str) -> None:
        """대기 중이던 tool_call에 결과를 붙이고, 같은 턴에서 밀려난 호출들도 마무리한다."""
        pending = task.pending
        if pending is None:
            return
        task.messages.append({
            "role": "tool",
            "tool_call_id": pending.tool_call_id,
            "name": pending.tool_name,
            "content": content,
        })
        for skipped in pending.payload.get("skipped_call_ids") or []:
            task.messages.append({
                "role": "tool",
                "tool_call_id": skipped["id"],
                "name": skipped["name"],
                "content": json.dumps(
                    {"skipped": True, "reason": "앞선 단계에서 사용자 응답을 기다리느라 실행하지 않았습니다. 필요하면 다시 호출하세요."},
                    ensure_ascii=False,
                ),
            })
        task.pending = None

    def _resolve_pending_with_message(self, task: AgentTask, message: str) -> None:
        """대기 중에 사용자가 버튼 대신 채팅으로 답한 경우."""
        kind = task.pending.kind if task.pending else None
        if kind == "user_input":
            self._close_pending(task, json.dumps({"answer": message.strip()}, ensure_ascii=False))
        elif kind == "confirmation":
            self._close_pending(task, json.dumps(
                {"approved": False, "user_message": message.strip(),
                 "note": "사용자가 승인 버튼 대신 메시지를 보냈습니다. 실행하지 않았습니다. 메시지 내용에 맞게 진행하세요."},
                ensure_ascii=False,
            ))
        elif kind == "client_action":
            self._close_pending(task, json.dumps(
                {"success": False, "note": "단말기 작업 결과를 받기 전에 사용자가 새 메시지를 보냈습니다."},
                ensure_ascii=False,
            ))
            task.messages.append({"role": "user", "content": message})
            task.turn_count += 1

    async def _apply_confirmation(
        self, task: AgentTask, rt: RunContext, approved: bool,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        pending = task.pending
        bound_name = pending.payload.get("bound_tool")
        bound_args = pending.payload.get("bound_args") or {}
        direct = bool(pending.payload.get("direct"))
        is_browser = bound_name in BROWSER_TOOL_NAMES
        bound_tool = None if is_browser else (tool_registry.get_tool(bound_name) if bound_name else None)

        if not approved or (bound_tool is None and not is_browser):
            task.declined_turn = _user_turn(task)
            record_rejection(task, _user_turn(task), bound_name or "", bound_args)
            self._close_pending(task, json.dumps(
                {"approved": False, "note": "사용자가 실행을 취소했습니다. 승인 카드를 다시 띄우지 말고, 실행하지 않았음을 알린 뒤 바꿀 내용이 있는지 물어보세요."},
                ensure_ascii=False,
            ))
            return

        task.approved_signatures.append(call_signature(bound_name, bound_args))
        if is_browser and not direct:
            # 모델이 "프로그램 신청" 같은 목적을 먼저 승인받은 경우: 승인 대상이 상세 페이지로 가는 링크이고
            # 실제 '신청' 버튼은 다음 화면에 있다. 같은 사이트에서 변경 작업 1번은 다시 묻지 않는다.
            _grant_intent_credit(task)
        if direct:
            # 대기 중인 tool_call 자체가 변경 작업 → 그 id로 바로 실행
            tool_call_id = pending.tool_call_id
            skipped = pending.payload.get("skipped_call_ids") or []
            task.pending = None
        else:
            self._close_pending(task, json.dumps({"approved": True, "note": "사용자가 승인했습니다. 승인된 작업을 실행합니다."}, ensure_ascii=False))
            tool_call_id = f"call_{uuid4().hex[:12]}"
            skipped = []
            task.messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": bound_name, "arguments": json.dumps(bound_args, ensure_ascii=False)},
                }],
            })

        outcome = CallOutcome()
        if is_browser:
            async for ev in self._execute_browser(task, rt, bound_name, bound_args, tool_call_id, outcome, approved=True):
                yield ev
        else:
            async for ev in self._execute_domain_tool(task, rt, bound_tool, bound_args, tool_call_id, outcome, approved=True):
                yield ev
        if outcome.pending is not None:
            outcome.pending.payload["skipped_call_ids"] = skipped
            async for ev in self._pause(task, outcome):
                yield ev
            return
        task.messages.append({"role": "tool", "tool_call_id": tool_call_id, "name": bound_name, "content": outcome.content or "{}"})
        if outcome.content and '"auth_required": true' not in outcome.content.lower() and '"persisted": false' not in outcome.content.lower():
            task.approved_mutations_turn = _user_turn(task)
        for s in skipped:
            task.messages.append({"role": "tool", "tool_call_id": s["id"], "name": s["name"],
                                  "content": json.dumps({"skipped": True}, ensure_ascii=False)})

    def _preflight_mutation_gate(
        self,
        task: AgentTask,
        rt: RunContext,
        tool_name: str,
        args: Dict[str, Any],
        tool: Optional[BaseTool],
        outcome: CallOutcome,
    ) -> Optional[List[AgentStreamEvent]]:
        """승인 카드를 띄우기 전에 인증 상태와 거절 원장을 검사한다. 차단 시 방출할 이벤트 리스트를 반환."""
        events: List[AgentStreamEvent] = []
        if tool_auth_kind(tool_name, tool) == "intip" and not rt.exec_context.get("auth"):
            res = missing_intip_auth_result(rt.is_app)
            card = CardSynthesizer.synthesize_for_domain(
                domain="INTIP", tool_name=tool_name, data=res, query=task.latest_user_message(), is_app=rt.is_app,
            )
            if card:
                events.append(AgentStreamEvent(event_type="CARD", card=card))
            outcome.content = json.dumps(res, ensure_ascii=False)
            return events

        blocked_reason = check_rejection_guard(task, _user_turn(task), tool_name, args)
        if blocked_reason:
            logger.info(f"[AGENT_TASK] rejection guard blocked {tool_name} in task={task.task_id}")
            outcome.content = json.dumps({
                "rejected_previously": True,
                "error": blocked_reason,
            }, ensure_ascii=False)
            return events
        return None

    def _apply_action_result(
        self,
        task: AgentTask,
        rt: RunContext,
        success: Optional[bool],
        data: Any,
        error_code: Optional[str],
        error_message: Optional[str],
    ) -> List[AgentStreamEvent]:
        from app.orchestrator.engine import AgentOrchestrator

        pending = task.pending
        payload = pending.payload
        if payload.get("browser_op"):
            controller = BrowserController(task.browser, rt.browser_caps, task.task_id)
            content = controller.apply_client_result(payload["browser_op"], success, data, error_code, error_message)
            if task.browser_trace:
                task.browser_trace[-1]["ok"] = bool(success)
                if task.browser.get("url"):
                    task.browser_trace[-1]["url"] = str(task.browser.get("url"))
            events: List[AgentStreamEvent] = []
            if str(error_code or "").upper() in ("AUTH_REQUIRED", "NO_CREDENTIALS"):
                card = CardSynthesizer.synthesize_for_domain(
                    domain="PORTAL", data="AUTH_REQUIRED", query=task.latest_user_message(), is_app=rt.is_app,
                )
                if card:
                    events.append(AgentStreamEvent(event_type="CARD", card=card))
            self._close_pending(task, _truncate(content, BROWSER_RESULT_CHARS))
            return events
        action_id = str(payload.get("action_id") or "")
        is_browse = bool(payload.get("is_browse"))
        domain = "CAMPUS_BROWSE" if is_browse else _domain_for_action(action_id, payload.get("category") or "")
        query = task.latest_user_message()
        events: List[AgentStreamEvent] = []

        if not success:
            code = str(error_code or "").upper()
            result: Dict[str, Any] = {"success": False, "error_code": code or None, "error_message": error_message}
            if code in ("AUTH_REQUIRED", "NO_CREDENTIALS"):
                result["hint"] = "사용자 포털 계정 연동이 필요합니다. 연동 후 다시 요청하도록 짧게 안내하세요. 포털 메뉴 경로는 확인한 것이 아니면 쓰지 마세요."
                card = CardSynthesizer.synthesize_for_domain(domain="PORTAL", data="AUTH_REQUIRED", query=query, is_app=rt.is_app)
                if card:
                    events.append(AgentStreamEvent(event_type="CARD", card=card))
            elif code == "USER_CANCELLED":
                result["hint"] = "사용자가 단말기에서 실행을 취소했습니다. 실행되지 않았습니다."
            else:
                result["hint"] = (
                    "이 조회가 실패했더라도 이미 성공한 다른 조회 결과가 있다면 먼저 정리해 답하고, "
                    "실패한 항목만 따로 안내하세요."
                )
            self._close_pending(task, json.dumps(result, ensure_ascii=False))
            return events

        if is_browse:
            content = AgentOrchestrator._format_browse_snapshot(data if data is not None else {})
        else:
            normalized, parse_error = normalize_action_callback_data(domain, data or {})
            if parse_error:
                content = json.dumps({"success": False, "error_message": parse_error}, ensure_ascii=False)
            else:
                try:
                    card = CardSynthesizer.synthesize_for_domain(
                        domain=domain, tool_name=pending.tool_name, data=normalized, query=query, is_app=rt.is_app,
                    )
                    if card:
                        events.append(AgentStreamEvent(event_type="CARD", card=card))
                except Exception as e:
                    logger.warning(f"[AGENT_TASK] card synthesis failed for {domain}: {e}")
                limit = GRADE_RESULT_CHARS if domain == "GRADE" else MAX_TOOL_RESULT_CHARS
                content = _truncate(
                    _mask(json.dumps({"success": True, "data": normalized}, ensure_ascii=False, default=str)),
                    limit,
                )

        self._close_pending(task, content)
        return events

    # ------------------------------------------------------------------ #
    # 마무리
    # ------------------------------------------------------------------ #
    async def _stream_review(self, task: AgentTask, draft: str, shown: List[str]):
        """검토 답을 줄 단위로 흘린다. 흘린 줄은 shown에 담는다. 아무것도 흘리지 못했으면 shown은 비어 있다."""
        evidence = _turn_evidence(task)
        evidence_norm = _norm_menu(evidence)

        def clean(text: str) -> str:
            text = _EVIDENCE_ID_RE.sub("", _SPECIAL_TOKEN_RE.sub("", text))
            return "\n".join(_check_menu_line(l, evidence_norm) for l in text.split("\n"))

        threshold = len(draft.strip()) * MIN_KEEP_RATIO
        written, pending, started = 0, "", False
        try:
            async for token in stream_review_tokens(
                question=_review_question(task), draft=draft, evidence=evidence, today=today_kst().isoformat(),
            ):
                pending += token
                written += len(token)
                if not started:
                    if written < threshold or not pending.strip():
                        continue
                    started = True
                    pending = pending.lstrip()
                if "\n" in pending:
                    done, pending = pending.rsplit("\n", 1)
                    line = clean(done) + "\n"
                    shown.append(line)
                    yield line
        except Exception as e:
            logger.warning(f"[AGENT] regulation answer review failed in task={task.task_id}: {e}")
            if not started:
                return
        if not started:
            logger.warning(f"[AGENT] regulation answer review looked truncated ({written} < {threshold:.0f}); keeping draft")
            return
        if pending.strip():
            line = clean(pending)
            shown.append(line)
            yield line

    async def _finalize_without_tools(self, task: AgentTask, rt: RunContext, note: str) -> AsyncGenerator[AgentStreamEvent, None]:
        messages = [{"role": "system", "content": self._system_prompt(task, rt)}]
        messages += self._prompt_messages(task)
        messages.append({"role": "system", "content": note + " 도구는 더 호출할 수 없으니 call: 형식을 쓰지 말고 답변 글만 쓰세요."})
        messages = compact_messages_to_budget(messages, max_context_tokens=settings.LLM_CONTEXT_WINDOW)
        chunks: List[str] = []
        sanitizer = _TokenSanitizer()  # 도구 호출 형식이 글자로 새어 나와도 화면에는 내보내지 않는다
        menu_guard = _MenuPathGuard(_turn_evidence(task))
        try:
            async for token in llm_client.stream_chat(messages=messages):
                visible = menu_guard.feed(sanitizer.feed(token))
                if visible:
                    chunks.append(visible)
                    yield AgentStreamEvent(event_type="TOKEN", content=visible)
            tail = menu_guard.feed(sanitizer.flush()) + menu_guard.flush()
            if tail:
                chunks.append(tail)
                yield AgentStreamEvent(event_type="TOKEN", content=tail)
        except Exception as e:
            if not is_context_overflow_error(e):
                raise
            logger.warning(f"[AGENT_TASK] finalize overflow in task={task.task_id}; compacting aggressively")
            chunks = []
            compact_msgs = compact_messages_to_budget(
                messages, max_context_tokens=max(8192, int(settings.LLM_CONTEXT_WINDOW * 0.6))
            )
            async for token in llm_client.stream_chat(messages=compact_msgs):
                visible = menu_guard.feed(sanitizer.feed(token))
                if visible:
                    chunks.append(visible)
                    yield AgentStreamEvent(event_type="TOKEN", content=visible)
            tail = menu_guard.feed(sanitizer.flush()) + menu_guard.flush()
            if tail:
                chunks.append(tail)
                yield AgentStreamEvent(event_type="TOKEN", content=tail)
        text = sanitize_user_facing_text("".join(chunks))
        if contains_prompt_leak(text, user_message=task.latest_user_message()):
            text = PROMPT_LEAK_REFUSAL
            yield AgentStreamEvent(event_type="TOKEN", content=text)
        if not text:
            text = "확인한 정보로 답변을 만들지 못했습니다. 질문을 조금 바꿔서 다시 말씀해 주세요."
            yield AgentStreamEvent(event_type="TOKEN", content=text)
        task.messages.append({"role": "assistant", "content": text})
        if task.plan and any(p.status == "in_progress" for p in task.plan):
            for p in task.plan:
                if p.status == "in_progress":
                    p.status = "pending"
            yield AgentStreamEvent(event_type="PLAN", task_id=task.task_id, plan=task.plan)
        async for ev in self._complete(task):
            yield ev

    async def _complete(self, task: AgentTask) -> AsyncGenerator[AgentStreamEvent, None]:
        task.status = "completed"
        task.pending = None
        if not settings.ROUTE_MEMORY_V2:
            try:
                pb = extract_playbook_from_task(task) if task_source(task) == "prod" else None
                if pb is not None:
                    await playbook_store.record_success(pb)
            except Exception as e:
                logger.warning(f"[AGENT_TASK] playbook save failed: {e}")
        # 에피소드 기록·경로 관찰은 답을 늦추지 않게 뒤에서 한다(임베딩 호출이 있다)
        self._spawn(self._record_turn(task.model_copy(deep=True)))
        if len(task.messages) > MAX_STORED_MESSAGES:
            task.messages = self._trim_to_user_boundary(task.messages[-MAX_STORED_MESSAGES:])
        await agent_task_store.save(task)
        yield self._task_event(task)
        yield AgentStreamEvent(event_type="DONE")

    # ------------------------------------------------------------------ #
    # 경험 기록과 신호 (episodes.py, route_memory.py)
    # ------------------------------------------------------------------ #
    _background: set = set()
    _bg_semaphore: Optional[asyncio.Semaphore] = None

    def _get_bg_semaphore(self) -> asyncio.Semaphore:
        if self._bg_semaphore is None:
            self._bg_semaphore = asyncio.Semaphore(32)
        return self._bg_semaphore

    def _spawn(self, coro) -> None:
        if len(self._background) >= 128:
            coro.close()
            logger.warning("[AGENT_TASK] background queue full; dropping non-critical turn record")
            return

        sem = self._get_bg_semaphore()

        async def _guarded():
            async with sem:
                await coro

        t = asyncio.create_task(_guarded())
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    async def shutdown(self, timeout: float = 10.0) -> None:
        if not self._background:
            return
        pending = list(self._background)
        logger.info(f"[AGENT_TASK] draining {len(pending)} background tasks...")
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        for task in still_pending:
            task.cancel()

    async def _record_turn(self, task: AgentTask) -> None:
        """끝난 턴을 에피소드로 남기고, 운영 요청이면 경로 기억에 '관찰'로 더한다(후보일 뿐 힌트가 되지는 않는다)."""
        try:
            src = task_source(task)
            meta = task.turn_meta or {}
            started = float(meta.get("started") or 0)
            ep = build_episode(
                task, src,
                latency_ms=int((time.time() - started) * 1000) if started else 0,
                draft_len=int(meta.get("draft_len") or 0),
                loop_guard=bool(meta.get("loop_guard")),
                injected_routes=list(meta.get("injected_routes") or []),
            )
            usable = (
                src == "prod" and ep.refs and not ep.auth_blocked and not ep.loop_guard
                and task.declined_turn != ep.turn
                and not _FAIL_ANSWER_RE.search(next(
                    (str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "assistant"), ""))
            )
            if usable:
                pb = extract_playbook_from_task(task)
                rec = await route_memory.observe(task.latest_user_message(), ep.refs, ep.tools, task.task_id,
                                                 pb.steps if pb else None)
                if rec is not None:
                    ep.route_id = rec.route_id
            await episode_store.add_episode(ep)
            if ep.loop_guard:
                for rid in ep.injected_routes or [None]:
                    await submit_signal("loop_guard", task.task_id, ep.turn, src, route_id=rid or ep.route_id or "")
        except Exception as e:
            logger.warning(f"[AGENT_TASK] episode record failed: {e}")

    async def _implicit_signal(self, task: AgentTask, new_message: str) -> None:
        """새 사용자 발화가 앞 답을 바로잡거나 같은 질문을 다시 묻는 것이면 앞 턴에 부정 신호를 남긴다."""
        try:
            prev = task.latest_user_message()
            kind = implicit_signal_kind(new_message)
            if kind is None and prev and len(new_message.strip()) >= 8:
                ratio = difflib.SequenceMatcher(None, _mask_intent(prev), _mask_intent(new_message)).ratio()
                if ratio >= 0.85:
                    kind = "rephrase"
            if kind is None:
                return
            turn = sum(1 for m in task.messages if m.get("role") == "user")
            self._spawn(submit_signal(kind, task.task_id, turn, task_source(task), note=_mask_intent(new_message)))
        except Exception as e:
            logger.warning(f"[AGENT_TASK] implicit signal failed: {e}")

    # ------------------------------------------------------------------ #
    # 보조
    # ------------------------------------------------------------------ #
    async def _select_tools(self, task: AgentTask, rt: RunContext) -> List[BaseTool]:
        if not tool_registry.list_tools():
            await tool_registry.initialize_all_tools()
        if not tool_retriever.is_indexed:
            await tool_retriever.index_tools(tool_registry.list_tools())

        query = self._retrieval_query(task)
        history = self._retrieval_history(task)
        selected: List[BaseTool] = []
        seen = set()
        # 출처 단계: 앱 API로 먼저 답할 턴이면 정본(포털) 도구는 이번 스텝에 내놓지 않는다
        src = self._source_stage(task)
        src_tier = source_tiers.tier_by_kind(src.get("kind") or "")
        if src_tier is not None and src.get("stage") == "fast" and (
            not _has_user_token(rt)
            or not any(_exact_tool(n) for n in src_tier.fast)
            or source_tiers.prefers_canonical(rt.client_context)
        ):
            # 토큰이 없으면 앱 API는 401로 끝나고, 앱 도구가 등록되지 않았으면 쓸 수 없다 → 바로 정본.
            # 학생이 설정에서 '항상 학교 포털 기록으로 확인'을 켰어도 바로 정본
            src["stage"] = "canonical"
        held_back = set(src_tier.canonical) if src_tier and src.get("stage") == "fast" else set()

        def add(t: Optional[BaseTool]) -> None:
            if t is not None and t.name not in seen and t.name not in CONTROL_TOOL_NAMES and t.name not in held_back:
                seen.add(t.name)
                selected.append(t)

        if src_tier is not None:
            for name in (src_tier.fast if src.get("stage") == "fast" else src_tier.canonical):
                add(_exact_tool(name))

        # 핵심 의도 키워드 기반 필수 도구 우선 주입 (임베딩 검색 컷 탈락 방지)
        # "2025년 2학기는?"처럼 짧은 후속 질문은 앞 사용자 발화의 의도를 이어받는다.
        q_lower = f"{self._previous_user_message(task)} {query}".lower()
        intent_tool_map = {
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
            ("키워드", "공지 알림"): ["action_notice_keyword", "action_my_settings"],
            ("자리 나면", "빈자리", "취소표", "감시", "스나이퍼"): ["campus_seat_sniper_and_watch"],
            ("날씨", "미세먼지", "기온", "강수", "초미세먼지"): ["api_weather"],
            ("버스", "정류장", "정류소"): ["api_bus"],
            ("학식", "식당", "메뉴", "점심", "저녁", "조식", "중식", "석식"): ["api_cafeteria"],
            ("등록금", "고지서", "납부"): ["action_portal_get_tuition"],
            ("장학금", "장학"): ["action_portal_get_scholarship"],
            ("시간표", "수업시간표", "수강", "들은 과목", "듣는 과목", "들었던 과목", "학기 과목", "강의 목록"): [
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
        hidden = _hidden_legacy_tools()
        for keywords, aliases in intent_tool_map.items():
            if any(kw in q_lower for kw in keywords):
                for alias in aliases:
                    if alias not in hidden:
                        add(tool_registry.get_tool(alias))

        for name in task.pinned_tools:
            add(tool_registry.get_tool(name))
        try:
            retrieved = await tool_retriever.retrieve(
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
        latest = task.latest_user_message() or ""
        if SCHEDULE_INTENT_RE.search(latest):
            # 예약·알림 요청으로 보이면 예약 작업과 기존 알림 도구를 함께 내놓고 고르기는 모델에 맡긴다(도구 설명에 기준이 있다)
            for name in (SCHEDULE_AGENT_JOB, *ALERT_TOOL_NOTES):
                add(_exact_tool(name))
        selected = [t for t in selected if t.name not in hidden]
        return selected[:MAX_DOMAIN_TOOLS]

    def _source_stage(self, task: AgentTask) -> Dict[str, Any]:
        """이번 사용자 턴의 출처 단계(턴마다 한 번 정하고 task.source_tier에 둔다)."""
        user_turn = _user_turn(task)
        if task.source_tier.get("turn") != user_turn:
            task.source_tier = source_tiers.decide_stage(
                task.source_tier, task.latest_user_message(), user_turn, context=self._previous_user_message(task))
        return task.source_tier

    def _source_prompt_note(self, task: AgentTask) -> str:
        src = self._source_stage(task)
        tier = source_tiers.tier_by_kind(src.get("kind") or "")
        if tier is None:
            return ""
        if src.get("accepted_offer"):
            return source_tiers.accepted_offer_note(tier)
        if src.get("stage") == "fast":
            return f"[출처 안내]: {tier.label}부터 확인하세요. {tier.fast_hint}"
        return ""

    def _apply_source_tier(self, task: AgentTask, tool_name: str, text: str) -> str:
        """앱 API(빠른 출처) 결과 뒤에: 정상이면 정본 확인 제안을, 비었거나 실패면 정본으로 넘어가라는 안내를 붙인다."""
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
            return "\n" + source_tiers.fast_failed_note(tier, expired=source_tiers.auth_expired(text))
        src["offered"] = True
        return "\n" + source_tiers.fast_ok_note(tier)

    @staticmethod
    def _previous_user_message(task: AgentTask) -> str:
        """마지막 사용자 발화 바로 앞의 사용자 발화 (없으면 빈 문자열)."""
        seen_latest = False
        for msg in reversed(task.messages):
            if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
                continue
            if seen_latest:
                return msg["content"]
            seen_latest = True
        return ""

    @staticmethod
    def _retrieval_history(task: AgentTask) -> List[Dict[str, str]]:
        """최근 user/assistant 대화 맥락(마지막 user 발화 제외, 최대 4건)을 도구 검색에 전달한다."""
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

    @staticmethod
    def _retrieval_query(task: AgentTask) -> str:
        """최근 사용자 발화 + ask_user 답변을 합쳐 도구 검색어로 쓴다."""
        parts: List[str] = []
        for msg in reversed(task.messages):
            if msg.get("role") == "user":
                parts.append(str(msg.get("content") or ""))
                break
            if msg.get("role") == "tool" and msg.get("name") == ASK_USER:
                try:
                    parts.append(str(json.loads(msg.get("content") or "{}").get("answer") or ""))
                except Exception:
                    pass
        return " ".join(reversed([p for p in parts if p])) or "인천대학교"

    @staticmethod
    def _assign_call_ids(response: Dict[str, Any]) -> List[Dict[str, Any]]:
        """모델/폴백 파서가 준 id는 턴마다 겹칠 수 있어 항상 새 id를 붙인다."""
        calls = []
        for tc in response.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            args = fn.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except Exception:
                    args = {"query": args}
            calls.append({
                "id": f"call_{uuid4().hex[:12]}",
                "type": "function",
                "function": {"name": name, "arguments": args if isinstance(args, dict) else {}},
            })
        return calls

    @staticmethod
    def _trim_to_user_boundary(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """잘린 앞부분이 tool/assistant(tool_calls)로 시작하지 않도록 첫 user 메시지부터 남긴다."""
        for i, m in enumerate(messages):
            if m.get("role") == "user":
                return messages[i:]
        return messages

    def _prompt_messages(self, task: AgentTask) -> List[Dict[str, Any]]:
        msgs = self._trim_to_user_boundary(task.messages[-MAX_PROMPT_MESSAGES:])
        cutoff = len(msgs) - 20
        out = []
        for i, m in enumerate(msgs):
            if i < cutoff and m.get("role") == "tool" and isinstance(m.get("content"), str):
                m = {**m, "content": _truncate(m["content"], OLD_TOOL_RESULT_CHARS)}
            out.append(m)
        return out

    @staticmethod
    def _system_prompt(task: AgentTask, rt: RunContext) -> str:
        return build_agent_system_prompt(
            rt.client,
            rt.has_action_runner,
            browser_mode=(
                "client" if rt.browser_caps.client_actions else "snapshot" if rt.browser_caps.snapshot else "server"
            ),
            current_url=task.browser.get("url"),
        )

    @staticmethod
    def _task_event(task: AgentTask) -> AgentStreamEvent:
        return AgentStreamEvent(
            event_type="TASK",
            task_id=task.task_id,
            task_status=task.status,
            plan=task.plan or None,
        )


agent_runtime = AgentRuntime()
