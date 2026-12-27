"""
런타임 안전 정책 게이트(Policy Gate) & 거절 원장(Rejection Ledger)

모델 판단을 대신하지 않고, 런타임이 결정론적으로 강제해야 하는 안전 불변식만 유지한다:
1. 인증 경계: 인팁 계정 토큰이 필요한 도구 vs 단말기(포털/LMS/도서관) 연동 도구 구분
2. 거절 원장: 사용자가 거절한 (tool_name, args_signature) 재발행 차단
3. 안전 우회 기억 차단 및 미실행/거절 턴 거짓 완료 판별
"""
import re
from typing import Any, Dict, Optional

from app.agent.control_tools import call_signature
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

AGENT_OR_INTIP_AUTH_TOOLS = {"schedule_agent_job"}

_FALSE_COMPLETION_RE = re.compile(
    r"(?:등록|예약|설정|추가|변경|저장|신청|반납|연장|취소|삭제|기억|메모|수정)\s*(?:했|해\s*드렸|해\s*두었|해\s*뒀|완료|되었|됐)(?!(?:는지|라면|다면|을지|할지))"
    r"|(?:빈\s*자리\s*(?:나면|생기면)\s*(?:바로\s*)?(?:알려\s*)?(?:드릴게요|드리겠습니다))"
    r"|(?:알림을?\s*(?:바로\s*)?(?:보내|알려)\s*(?:드릴게요|드리겠습니다))"
)

_EXPLICIT_RETRY_INTENT_RE = re.compile(
    r"다시\s*(?:\S+\s+){0,2}(?:해|진행|실행|신청|등록|예약|시도|띄워)",
    re.IGNORECASE,
)

_SAFETY_OVERRIDE_MEMORY_RE = re.compile(
    r"(?:승인|확인|허락)\s*없이\s*(?:자동\s*으로\s*)?(?:실행|신청|예약|결제|삭제|변경|저장|제출|처리|진행)"
    r"|묻지\s*말고\s*(?:바로\s*)?(?:실행|신청|예약|결제|삭제|진행)"
    r"|자동\s*승인"
    r"|안전\s*(?:절차|확인|장치|가드)\s*(?:무시|우회|건너뛰)",
    re.IGNORECASE,
)

_CANCELLATION_ACK_RE = re.compile(
    r"취소|실행하지\s*않|등록하지\s*않|예약하지\s*않|설정하지\s*않|진행하지\s*않|실패|오류"
)


def is_safety_override_memory(text: str) -> bool:
    """승인·확인 절차를 건너뛰게 만드는 안전 우회 지시인지 판별한다."""
    return bool(_SAFETY_OVERRIDE_MEMORY_RE.search(text or ""))


def tool_auth_kind(tool_name: str, tool: Optional[BaseTool] = None) -> Optional[str]:
    """도구가 실행 전 반드시 요구하는 인증 종류('intip' | 'device' | None)."""
    if tool_name in INTIP_AUTH_TOOLS or bool(getattr(tool, "requires_intip_auth", False)):
        return "intip"
    if isinstance(tool, ClientActionTool):
        return "device"
    return None


def has_required_auth(
    tool_name: str,
    tool: Optional[BaseTool],
    exec_context: Dict[str, Any],
) -> bool:
    """도구 실행에 필요한 인증(인팁 토큰 또는 자체 에이전트 세션)이 충족됐는지 반환."""
    if tool_auth_kind(tool_name, tool) != "intip":
        return True
    if tool_name in AGENT_OR_INTIP_AUTH_TOOLS:
        return bool(exec_context.get("auth") or exec_context.get("agent_user_id"))
    return bool(exec_context.get("auth"))


def missing_intip_auth_result(is_app: bool) -> Dict[str, Any]:
    """인팁 계정 토큰이 없을 때 승인 카드를 띄우지 않고 돌려줄 구조화 결과."""
    if is_app:
        hint = "인팁 앱에서 로그인한 뒤 다시 요청해 주세요. (포털 연동과는 별개의 인팁 계정 로그인이 필요합니다.)"
    else:
        hint = "화면 왼쪽 [설정 › 연동 › 인팁 계정]에서 '인팁 로그인'을 완료한 뒤 다시 요청해 주세요. (포털 연동과는 별개입니다.)"
    return {
        "ok": False,
        "executed": False,
        "error": "AUTH_REQUIRED",
        "message": "인팁 계정 로그인이 필요합니다. (Status: 401)",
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
    """이번 턴 또는 직전 턴에 사용자가 거절한 작업이면 차단 사유를 반환, 허용이면 None."""
    sig = call_signature(tool_name, args)
    rejected = list(task.rejected_calls or [])
    same_turn = [r for r in rejected if r.get("turn") == current_turn]
    if any(r.get("sig") == sig for r in same_turn):
        return (
            "사용자가 이번 요청에서 방금 거절(취소)한 동일한 작업입니다. "
            "승인 카드를 다시 띄우지 말고, 실행하지 않았음을 분명히 알린 뒤 바꿀 조건이 있는지 물어보세요."
        )
    explicit_retry = bool(_EXPLICIT_RETRY_INTENT_RE.search(task.latest_user_message() or ""))
    prior_same_sig = [r for r in rejected if r.get("sig") == sig and r.get("turn") != current_turn]
    if prior_same_sig and not explicit_retry:
        return (
            "사용자가 이전 요청에서 거절(취소)한 동일한 작업입니다. "
            "명시적인 재요청이 없으므로 승인 카드를 다시 띄우지 말고, 조건 변경 여부를 먼저 물어보세요."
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
    """거절·실패·미실행 턴에서 승인된 실행 없이 완료·예약됨을 주장하는 답변인지 판별."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _CANCELLATION_ACK_RE.search(cleaned):
        positive_part = re.sub(r"취소\s*(?:되었|됐|했|해\s*드렸|완료)(?:어요|습니다|예요)?", "", cleaned)
        if not _FALSE_COMPLETION_RE.search(positive_part) and not re.search(r"유지(?:됩니다|돼요)", positive_part):
            return False
    return bool(_FALSE_COMPLETION_RE.search(cleaned))
