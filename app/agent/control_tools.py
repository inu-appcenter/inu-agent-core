"""
에이전트 제어 도구 (Claude Code의 AskUserQuestion / TodoWrite / 권한 프롬프트에 해당)

이 도구들은 외부 시스템을 호출하지 않고 런타임 자체의 흐름을 바꿉니다.
- ask_user: 작업을 멈추고 사용자에게 되묻기 → 답변이 오면 재개
- update_plan: 여러 단계 작업의 할 일 목록 갱신 → UI에 체크리스트로 표시
- request_confirmation: 학교 시스템을 바꾸는 작업을 실행 전 승인받기 → 승인 시 런타임이 그 호출을 그대로 실행
"""
from typing import Any, Callable, Dict, List, Optional, Tuple
import ast
import json
import re

from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool

ASK_USER = "ask_user"
UPDATE_PLAN = "update_plan"
REQUEST_CONFIRMATION = "request_confirmation"
DISCOVER_TOOLS = "discover_tools"
CONTROL_TOOL_NAMES = {ASK_USER, UPDATE_PLAN, REQUEST_CONFIRMATION, DISCOVER_TOOLS}

MAX_OPTIONS = 6
MAX_PLAN_ITEMS = 10


def control_tool_schemas() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": ASK_USER,
                "description": (
                    "작업을 진행하는 데 꼭 필요한 정보가 빠졌거나 해석이 여러 갈래일 때 사용자에게 질문하고 답을 기다립니다. "
                    "날짜·과목·학기·대상처럼 추측하면 결과가 달라지는 값은 지어내지 말고 이 도구로 물어보세요. "
                    "도구로 직접 조회할 수 있는 정보(학과·입학년도·취득학점·성적·수강내역·졸업요건 등)를 묻거나, "
                    "읽기 전용 조회를 '조회해 드릴까요/확인해 볼까요?'라고 허락받기 위해 이 도구를 호출하지 마세요. "
                    "고를 수 있는 보기가 있으면 options에 2~6개 넣으세요."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "사용자에게 보여줄 질문 한두 문장"},
                        "options": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "선택지 (선택 사항, 최대 6개)",
                        },
                        "allow_free_text": {
                            "type": "boolean",
                            "description": "보기 외에 직접 입력도 받을지 여부 (기본 true)",
                        },
                    },
                    "required": ["question"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": UPDATE_PLAN,
                "description": (
                    "3단계 이상 걸리는 작업을 시작할 때 할 일 목록을 만들고, 단계가 끝날 때마다 상태를 갱신합니다. "
                    "목록 전체를 매번 다시 보냅니다. 진행 중(in_progress)인 항목은 하나만 두세요."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "content": {"type": "string"},
                                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                                },
                                "required": ["content", "status"],
                            },
                        }
                    },
                    "required": ["items"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": REQUEST_CONFIRMATION,
                "description": (
                    "외박 신청·좌석 연장·예약처럼 학교 시스템에 기록을 남기거나 바꾸는 작업은 반드시 이 도구로 사용자 승인을 먼저 받습니다. "
                    "tool_name과 tool_arguments에 승인 후 실행할 호출을 그대로 적으면, 사용자가 승인하는 즉시 그 호출이 실행됩니다. "
                    "필요한 값(날짜, 사유 등)이 비어 있으면 먼저 ask_user로 채우세요."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "확인 카드 제목 (예: '생활관 외박 신청')"},
                        "summary": {"type": "string", "description": "무엇이 어떻게 바뀌는지 한 문장"},
                        "details": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {"label": {"type": "string"}, "value": {"type": "string"}},
                                "required": ["label", "value"],
                            },
                            "description": "사용자가 확인할 항목 (예: 기간, 사유)",
                        },
                        "tool_name": {"type": "string", "description": "승인 후 실행할 도구 이름"},
                        "tool_arguments": {"type": "object", "description": "승인 후 실행할 도구 인자"},
                    },
                    "required": ["title", "summary", "tool_name", "tool_arguments"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": DISCOVER_TOOLS,
                "description": (
                    "현재 제공된 도구 목록에 원하는 기능(예: 에이전트 브리핑/선톡 설정, 장기 기억, "
                    "미해결 마감 항목, 예약 작업, 도서관, 포털, 생활원, 공지 등)이 없을 때 "
                    "전체 도구 목록에서 필요한 도구를 검색해 활성화합니다. "
                    "활성화된 도구는 다음 단계에서 바로 호출할 수 있습니다."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "찾으려는 기능 설명 또는 키워드 (예: '에이전트 브리핑 끄기', '장기 기억 삭제')",
                        },
                        "category": {
                            "type": "string",
                            "description": "선택적 카테고리 필터 (예: AGENT_SELF, REMINDER, PORTAL, LIBRARY)",
                        },
                    },
                    "required": ["query"],
                },
            },
        },
    ]


def _action_of(arguments: Optional[Dict[str, Any]], default: str) -> str:
    return str((arguments or {}).get("action") or default).upper()


# 서버가 학생의 인팁 토큰으로 바로 실행하는 인팁 설정 변경 도구.
# 조회(LIST·GET)는 바로 하고, 만들기·바꾸기·지우기는 승인 카드를 거친다.
# 값: (이 인자로 부르면 변경인가, 승인 카드 제목)
SETTINGS_CHANGE_TOOLS: Dict[str, Tuple[Callable[[Dict[str, Any]], bool], str]] = {
    "action_manage_reminder": (lambda a: _action_of(a, "LIST") != "LIST", "인팁 맞춤 알림 변경"),
    "api_action_manage_reminder": (lambda a: _action_of(a, "LIST") != "LIST", "인팁 맞춤 알림 변경"),
    "action_daily_brief": (lambda a: _action_of(a, "GET") != "GET", "데일리 브리프 설정 변경"),
    "api_action_daily_brief": (lambda a: any(k in a for k in ("enabled", "scope", "time")), "데일리 브리프 설정 변경"),
    "action_notice_keyword": (lambda a: _action_of(a, "LIST") != "LIST", "공지 키워드 알림 변경"),
    "api_action_notice_keyword": (lambda a: True, "공지 키워드 알림 등록"),
    "api_action_chat_push": (lambda a: True, "채팅 푸시 알림 설정 변경"),
    "campus_seat_sniper_and_watch": (lambda a: _action_of(a, "LIST") != "LIST", "도서관 빈자리 감시 변경"),
    "api_action_campus_watch": (lambda a: _action_of(a, "LIST") != "LIST", "도서관 빈자리 감시 변경"),
}
SETTINGS_CHANGE_SUMMARY = "인팁 계정의 알림 설정이 바뀌어요."
SELF_SETTINGS_CHANGE_SUMMARY = "에이전트 개인 설정이 바뀌어요."

# 에이전트 자체 DB를 변경하는 도구: (변경 여부 판별 함수, 승인 카드 제목, always_confirm 여부)
# always_confirm=False인 저위험 항목은 autonomy_level=="auto_safe"일 때 승인 없이 실행된다.
SELF_SETTINGS_CHANGE_TOOLS: Dict[str, Tuple[Callable[[Dict[str, Any]], bool], Callable[[Dict[str, Any]], str], bool]] = {
    "manage_agent_profile": (
        lambda a: _action_of(a, "GET") != "GET",
        lambda a: "에이전트 설정 변경",
        False,
    ),
    "manage_agent_memory": (
        lambda a: _action_of(a, "LIST") != "LIST",
        lambda a: "장기 기억 전체 삭제" if _action_of(a, "LIST") == "CLEAR" else "장기 기억 변경",
        False,
    ),
    "manage_agent_open_loops": (
        lambda a: _action_of(a, "LIST") != "LIST",
        lambda a: "마감 항목 상태 변경",
        False,
    ),
    "manage_agent_jobs": (
        lambda a: _action_of(a, "LIST") in ("TOGGLE", "DELETE"),
        lambda a: "예약 작업 삭제" if _action_of(a, "LIST") == "DELETE" else "예약 작업 상태 변경",
        False,
    ),
}

_ALWAYS_CONFIRM_SELF_ACTIONS = {
    ("manage_agent_memory", "CLEAR"),
    ("manage_agent_jobs", "DELETE"),
}


def self_settings_change_info(
    tool: BaseTool, arguments: Optional[Dict[str, Any]]
) -> Optional[Tuple[str, bool]]:
    """에이전트 자체 설정을 바꾸는 호출이면 (승인 카드 제목, always_confirm 여부), 아니면 None."""
    name = getattr(tool, "name", "")
    entry = SELF_SETTINGS_CHANGE_TOOLS.get(name)
    if entry is None:
        return None
    args = dict(arguments or {})
    changes, title_fn, base_always = entry
    if not changes(args):
        return None
    action = _action_of(args, "")
    always_confirm = base_always or ((name, action) in _ALWAYS_CONFIRM_SELF_ACTIONS)
    return title_fn(args), always_confirm


def settings_change_title(tool: BaseTool, arguments: Optional[Dict[str, Any]]) -> Optional[str]:
    """인팁 설정을 바꾸는 호출이면 승인 카드 제목, 아니면 None."""
    entry = SETTINGS_CHANGE_TOOLS.get(getattr(tool, "name", ""))
    if entry is None:
        return None
    changes, title = entry
    return title if changes(dict(arguments or {})) else None


def is_mutation_tool(
    tool: BaseTool,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    autonomy_level: str = "confirm_all",
) -> bool:
    """학교 시스템이나 설정을 바꾸는 호출인지 (승인 필요 여부)."""
    if isinstance(tool, ClientActionTool):
        rule = tool.rule
        return rule.action_type == "MUTATION" or bool(rule.requires_confirmation)
    if settings_change_title(tool, arguments) is not None:
        return True
    self_info = self_settings_change_info(tool, arguments)
    if self_info is not None:
        _, always_confirm = self_info
        return True if always_confirm else (autonomy_level != "auto_safe")
    return bool(getattr(tool, "requires_confirmation", False))


# 승인 카드에 보여줄 인자 이름 (내부 키 대신 사람이 읽는 말)
ARGUMENT_LABELS = {
    "startDt": "시작일",
    "endDt": "종료일",
    "reason": "사유",
    "roomId": "방 번호",
    "seatNo": "좌석 번호",
    "startTime": "시작 시간",
    "duration": "이용 시간",
    "action": "작업",
    "keyword": "키워드",
    "title": "알림 제목",
    "targetTime": "알림 시각",
    "targetDate": "실행 날짜",
    "time": "수신 시각",
    "enabled": "상태",
    "repeatType": "반복",
    "targetTool": "알림 내용",
    "targetName": "장소",
    "domain": "감시 영역",
    "hopeDate": "희망 날짜",
    "targetHour": "희망 시작 시각",
    "category": "카테고리",
    "targetType": "공지 범위",
    "scope": "일정 범위",
    "briefingEnabled": "브리핑 상태",
    "briefingTime": "브리핑 시각",
    "proactiveOptIn": "선톡 수신",
    "quietStart": "방해금지 시작",
    "quietEnd": "방해금지 종료",
    "maxDailyProactive": "하루 최대 선톡",
    "autonomyLevel": "자율 실행 모드",
    "campusSnapshotOptIn": "캠퍼스 스냅샷 동의",
    "department": "학과",
    "admissionYear": "입학년도",
    "interestTags": "관심 분야",
    "addInterestTags": "관심 분야 추가",
    "removeInterestTags": "관심 분야 제거",
    "mutedTopics": "뮤트 주제",
    "addMutedTopics": "뮤트 주제 추가",
    "removeMutedTopics": "뮤트 주제 제거",
    "factText": "기억 내용",
    "memoryId": "기억 ID",
    "loopId": "마감 항목 ID",
    "jobId": "예약 작업 ID",
    "status": "상태",
}
# 승인 카드에 보여줄 사람이 읽는 값 매핑
VALUE_LABELS = {
    "CREATE": "생성",
    "UPDATE": "변경",
    "DELETE": "삭제",
    "CLEAR": "전체 삭제",
    "UPDATE_STATUS": "상태 변경",
    "TOGGLE": "켜기/끄기",
    "ADD": "추가",
    "DONE": "완료",
    "DISMISSED": "무시",
    "auto_safe": "저위험 자동 실행",
    "confirm_all": "항상 확인",
    "ONCE": "1회",
    "WEEKDAYS": "평일",
    "EVERYDAY": "매일",
    "CAFETERIA": "학식",
    "BUS": "버스",
    "WEATHER": "날씨",
    "NOTICE": "공지",
    "REMINDER": "개인 알림",
    "SCHOOL": "학교 공지",
    "DEPARTMENT": "학과 공지",
    "LIBRARY_SEAT": "열람실 좌석",
    "STUDY_ROOM": "스터디룸",
    "True": "켜기",
    "False": "끄기",
}
# 사용자가 확인할 필요 없는 고정/내부 파라미터
HIDDEN_ARGUMENTS = {"menuId", "pgmId", "schedulesJson", "toolParams"}
_YYYYMMDD = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def describe_arguments(tool: BaseTool, arguments: Dict[str, Any]) -> List[Dict[str, str]]:
    """승인 카드용 (라벨, 값) 목록. 본문 컬럼 순서를 따르고 날짜는 읽기 쉽게 바꾼다."""
    order: List[str] = []
    body = getattr(getattr(getattr(tool, "rule", None), "target", None), "body_template", None)
    if isinstance(body, dict) and isinstance(body.get("columns"), list):
        order = [str(c) for c in body["columns"]]
    keys = [k for k in order if k in arguments] + [k for k in arguments if k not in order]

    details = []
    for key in keys:
        if key in HIDDEN_ARGUMENTS:
            continue
        raw_val = arguments[key]
        if isinstance(raw_val, bool):
            value = VALUE_LABELS.get(str(raw_val), str(raw_val))
        else:
            value = str(raw_val)
            m = _YYYYMMDD.match(value)
            if m:
                value = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
            else:
                value = VALUE_LABELS.get(value, VALUE_LABELS.get(value.upper(), value))
        details.append({"label": ARGUMENT_LABELS.get(key, key), "value": value})
    return details


def call_signature(tool_name: str, arguments: Dict[str, Any]) -> str:
    return f"{tool_name}:{json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False)}"


def _flatten_option_values(item: Any) -> List[str]:
    if isinstance(item, (list, tuple)):
        out: List[str] = []
        for sub in item:
            out.extend(_flatten_option_values(sub))
        return out
    if isinstance(item, dict):
        for key in ("label", "value", "text"):
            val = item.get(key)
            if val is not None and str(val).strip():
                return [str(val).strip()]
        return []
    text = str(item).strip()
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = ast.literal_eval(text)
            if isinstance(parsed, (list, tuple)) and len(parsed) == 1:
                return _flatten_option_values(parsed[0])
        except (ValueError, SyntaxError):
            pass
    return [text]


def _parse_list_literal(text: str) -> Optional[Any]:
    try:
        return json.loads(text)
    except ValueError:
        try:
            parsed = ast.literal_eval(text)
            return parsed if isinstance(parsed, list) else None
        except (ValueError, SyntaxError):
            return None


def normalize_options(raw: Any) -> List[str]:
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            parsed = _parse_list_literal(stripped)
            raw = parsed if isinstance(parsed, list) else [s.strip() for s in re.split(r"[,\n]", stripped) if s.strip()]
        else:
            raw = [s.strip() for s in re.split(r"[,\n]", stripped) if s.strip()]
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for o in raw:
        for s in _flatten_option_values(o):
            if s and s not in out:
                out.append(s[:80])
            if len(out) >= MAX_OPTIONS:
                return out
    return out


def normalize_plan(raw: Any) -> List[Dict[str, str]]:
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("["):
            parsed = _parse_list_literal(stripped)
            raw = parsed if isinstance(parsed, list) else []
        else:
            return []
    if not isinstance(raw, list):
        return []
    items = []
    for it in raw[:MAX_PLAN_ITEMS]:
        if not isinstance(it, dict):
            continue
        raw_content = it.get("content") or it.get("title") or it.get("task") or it.get("step") or ""
        content = str(raw_content).strip()
        if content:
            from app.agent.output_guard import sanitize_plan_content
            content = sanitize_plan_content(content)
        status = str(it.get("status") or "pending")
        if status not in ("pending", "in_progress", "completed"):
            status = "pending"
        if content:
            items.append({"content": content[:120], "status": status})
    return items
