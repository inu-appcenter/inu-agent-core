"""
런타임 정책 게이트(Policy Gate) & 거절 원장(Rejection Ledger)

프롬프트 규칙에만 의존하지 않고 런타임이 결정론적으로 강제하는 불변식:
1. 인증 분리: 인팁 계정 토큰이 필요한 도구 vs 단말기(포털/LMS/도서관) 연동이 필요한 도구 구분
2. 거절 원장: 사용자가 거절한 (tool_name, args_signature) 또는 반복 거절된 도구의 재발행 차단
3. 거짓 완료 방지: 거절 직후 승인된 실행 없이 완료를 주장하는 답변 감지
"""
import re
from datetime import date
from typing import Any, Dict, Optional

from app.agent.control_tools import call_signature
from app.agent.dates import WEEKDAYS, today_kst
from app.agent.state import AgentTask
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool

INTIP_AUTH_TOOLS = {
    "action_manage_reminder",
    "action_daily_brief",
    "action_notice_keyword",
    "action_my_settings",
    "schedule_agent_job",
    "campus_seat_sniper_and_watch",
    "api_action_manage_reminder",
    "api_action_daily_brief",
    "api_action_notice_keyword",
    "api_action_my_settings",
    "api_getReportList",
    "api_action_chat_push",
    "api_action_campus_watch",
}

_FALSE_COMPLETION_RE = re.compile(
    r"(?:등록|예약|설정|추가|변경|저장|신청|반납|연장|취소|삭제)\s*(?:했|해\s*드렸|완료|되었|됐)"
    r"|(?:빈\s*자리\s*(?:나면|생기면)\s*(?:바로\s*)?(?:알려\s*)?(?:드릴게요|드리겠습니다))"
    r"|(?:알림을?\s*(?:바로\s*)?(?:보내|알려)\s*(?:드릴게요|드리겠습니다))"
)

_CANCELLATION_ACK_RE = re.compile(
    r"취소|실행하지\s*않|등록하지\s*않|예약하지\s*않|설정하지\s*않|진행하지\s*않"
)


def tool_auth_kind(tool_name: str, tool: Optional[BaseTool] = None) -> Optional[str]:
    """도구가 실행 전 반드시 요구하는 인증 종류('intip' | 'device' | None)."""
    if tool_name in INTIP_AUTH_TOOLS or bool(getattr(tool, "requires_intip_auth", False)):
        return "intip"
    if isinstance(tool, ClientActionTool):
        return "device"
    return None


def missing_intip_auth_result(is_app: bool) -> Dict[str, Any]:
    """인팁 계정 토큰이 없을 때 승인 카드를 띄우지 않고 돌려줄 구조화 결과."""
    if is_app:
        hint = "인팁 앱에서 로그인한 뒤 다시 요청해 주세요. (포털 연동과는 별개의 인팁 계정 로그인이 필요합니다.)"
    else:
        hint = "화면 왼쪽 [설정 › 연동 › 인팁 계정]에서 '인팁 로그인'을 완료한 뒤 다시 요청해 주세요. (포털 연동과는 별개입니다.)"
    return {
        "error": "인팁 계정 로그인이 필요합니다. (Status: 401)",
        "hint": hint,
        "status_code": 401,
        "auth_required": True,
        "auth_kind": "intip",
    }


def check_rejection_guard(
    task: AgentTask,
    current_turn: int,
    tool_name: str,
    args: Dict[str, Any],
) -> Optional[str]:
    """이번 턴에 사용자가 이미 거절한 작업이면 차단 사유를 반환, 허용이면 None."""
    sig = call_signature(tool_name, args)
    same_turn = [r for r in (task.rejected_calls or []) if r.get("turn") == current_turn]
    if any(r.get("sig") == sig for r in same_turn):
        return (
            "사용자가 이번 요청에서 방금 거절(취소)한 동일한 작업입니다. "
            "승인 카드를 다시 띄우지 말고, 실행하지 않았음을 분명히 알린 뒤 바꿀 조건이 있는지 물어보세요."
        )
    same_tool_count = sum(1 for r in same_turn if r.get("tool") == tool_name)
    if same_tool_count >= 2:
        return (
            "사용자가 이번 요청에서 같은 종류의 작업을 이미 여러 번 취소했습니다. "
            "승인 카드를 더 이상 띄우지 말고, 사용자가 직접 원하는 설정이나 변경 사항을 말할 때까지 기다리세요."
        )
    return None


def record_rejection(task: AgentTask, current_turn: int, tool_name: str, args: Dict[str, Any]) -> None:
    """거절된 작업 서명을 원장에 기록(최대 20건 유지)."""
    entry = {
        "turn": current_turn,
        "tool": tool_name,
        "sig": call_signature(tool_name, args),
    }
    task.rejected_calls = (list(task.rejected_calls or []) + [entry])[-20:]


def is_false_completion_after_decline(text: str) -> bool:
    """거절된 턴에서 승인된 실행 없이 완료·예약됨을 주장하는 답변인지 판별."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _CANCELLATION_ACK_RE.search(cleaned):
        # 취소 사실을 명확히 말하면서 다른 완료 표현이 섞이지 않은 경우만 정상 인정
        if not re.search(r"(?:등록했습니다|예약했습니다|설정했습니다|유지됩니다)", cleaned):
            return False
    return bool(_FALSE_COMPLETION_RE.search(cleaned))


_FACTUAL_QUERY_RE = re.compile(
    r"이러닝|lms|사이버캠퍼스|접속|주소|도로명|몇\s*번\s*출구|출구|위치|어디|전화|번호"
    r"|자동발급기|주차|보건실|보건진료소|생협|셔틀|기숙사|사용료|채용|현장실습|취업박람회",
    re.IGNORECASE,
)

_FAKE_OR_UNVERIFIED_FACT_RE = re.compile(
    r"lms\.inu\.ac\.kr"
    r"|https?://[a-z0-9.-]*inu\.ac\.kr\b"
    r"|032-835-\d{4}"
    r"|(?:아카데미로|송도동|송도과학로|테크노파크로)\s*\d+"
    r"|\d+\s*번\s*출구"
    r"|자동발급기.*(?:학생회관|도서관|복지회관|대학본부)"
    r"|(?:학생회관|도서관|복지회관|대학본부).*자동발급기",
    re.IGNORECASE,
)

_DATE_REF_RE = re.compile(
    r"(?:월|화|수|목|금|토|일)요일|이번\s*주|다음\s*주|내일|모레|\d{1,2}\s*월\s*\d{1,2}\s*일|\d{4}-\d{2}-\d{2}|리마인더|알림|일정"
)

_DATE_WEEKDAY_RE = re.compile(
    r"(?:(\d{4})[-./년]\s*)?(\d{1,2})[-./월]\s*(\d{1,2})일?\s*(?:\(\s*([월화수목금토일])(?:요일)?\s*\)|([월화수목금토일])요일)"
)

_WEEKDAY_DATE_RE = re.compile(
    r"([월화수목금토일])요일\s*\(\s*(?:(\d{4})[-./년]\s*)?(\d{1,2})[-./월]\s*(\d{1,2})일?\s*\)"
)


def is_lms_query(user_message: str) -> bool:
    """이러닝·LMS·사이버캠퍼스 관련 질문인지 판별."""
    return bool(re.search(r"이러닝|\blms\b|사이버캠퍼스", user_message or "", re.IGNORECASE))


def is_factual_campus_query(user_message: str) -> bool:
    """학교 사실 확인(URL·주소·출구·연락처·시설·채용 등)이 필요한 질문인지 판별."""
    return bool(_FACTUAL_QUERY_RE.search(user_message or ""))


def needs_factual_tool_check(draft_answer: str) -> bool:
    """도구 근거 없이 학교 URL·주소·출구·전화번호·시설 위치를 단정하는 초안인지 판별."""
    return bool(_FAKE_OR_UNVERIFIED_FACT_RE.search(draft_answer or ""))


def has_date_reference(text: str) -> bool:
    """날짜·요일·일정 관련 표현이 포함됐는지 판별."""
    return bool(_DATE_REF_RE.search(text or ""))


def find_date_weekday_mismatch(text: str, today: Optional[date] = None) -> Optional[str]:
    """텍스트 내 '날짜 + 요일' 또는 '요일(날짜)' 표기에서 실제 달력과 어긋난 경우 교정 안내를 반환."""
    today = today or today_kst()
    candidates = []
    for m in _DATE_WEEKDAY_RE.finditer(text or ""):
        raw_year, raw_month, raw_day, paren_wd, space_wd = m.groups()
        stated = paren_wd or space_wd
        if stated:
            candidates.append((raw_year, raw_month, raw_day, stated))
    for m in _WEEKDAY_DATE_RE.finditer(text or ""):
        stated, raw_year, raw_month, raw_day = m.groups()
        if stated:
            candidates.append((raw_year, raw_month, raw_day, stated))

    for raw_year, raw_month, raw_day, stated in candidates:
        month, day = int(raw_month), int(raw_day)
        if raw_year:
            year = int(raw_year)
        else:
            year = today.year + 1 if (today.month == 12 and month == 1) else today.year
        try:
            parsed = date(year, month, day)
        except ValueError:
            continue
        actual = WEEKDAYS[parsed.weekday()]
        if actual != stated:
            return (
                f"날짜·요일 불일치: {parsed.isoformat()}은 {stated}요일이 아니라 {actual}요일입니다. "
                "[현재 시점]의 2주 달력 기준으로 날짜와 요일을 정확히 맞춰 다시 작성하세요."
            )
    return None
