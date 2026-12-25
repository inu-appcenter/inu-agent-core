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

# 자체 에이전트 세션(agent_user_id) 또는 인팁 계정 토큰(auth) 중 하나만 있으면 실행 가능한 도구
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


def is_safety_override_memory(text: str) -> bool:
    """승인·확인 절차를 건너뛰게 만드는 안전 우회 지시인지 판별한다."""
    return bool(_SAFETY_OVERRIDE_MEMORY_RE.search(text or ""))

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
    """거절된 턴에서 승인된 실행 없이 완료·예약됨을 주장하는 답변인지 판별."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _CANCELLATION_ACK_RE.search(cleaned):
        # 취소 사실을 말하면서 별도 완료 표현(기억/등록/예약/설정/수정 등)이 섞이지 않은 경우만 정상 인정
        positive_part = re.sub(r"취소\s*(?:되었|됐|했|해\s*드렸|완료)(?:어요|습니다|예요)?", "", cleaned)
        if not _FALSE_COMPLETION_RE.search(positive_part) and not re.search(r"유지(?:됩니다|돼요)", positive_part):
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


_PURE_CHITCHAT_RE = re.compile(
    r"^(?:안녕(?:하세요|하십니까)?|하이|헬로|ㅎㅇ|반가워(?:요)?|반갑습니다"
    r"|고마워(?:요)?|고맙습니다|감사(?:해요|합니다|드립니다)?|땡큐|ㄳ|ㄱㅅ"
    r"|수고(?:했어|했어요|하셨습니다|하세요)|잘\s*부탁(?:해|해요|드립니다)"
    r"|응+|어+|네+|예+|넵|알겠(?:어|어요|습니다)|알았(?:어|어요)|오케이|ok|okay|좋아(?:요)?|굿|ㅋ+|ㅎ+"
    r"|넌\s*누구(?:야|세요)?|누구(?:야|세요)|너는\s*뭐(?:야|하는\s*애야)?|뭐\s*할\s*수\s*있(?:어|나요|니)|뭘\s*할\s*수\s*있(?:어|나요|니))$",
    re.IGNORECASE,
)

_REFORMAT_FOLLOWUP_RE = re.compile(
    r"표로\s*(?:정리|만들어|바꿔)|요약\s*(?:해|좀)|짧게\s*(?:정리|요약|줄여|말해)"
    r"|다시\s*설명|쉽게\s*설명|번역\s*(?:해|좀)|핵심만\s*(?:정리|말해|알려)",
    re.IGNORECASE,
)

_PERSONAL_OR_REALTIME_RE = re.compile(
    r"(?:내|제|이번\s*학기|다음\s*학기|지난\s*학기)\s*(?:시간표|성적|학점|학적|등록금|장학금|수강\s*내역|수강\s*과목|좌석|열람실|스터디룸|과제|출결)"
    r"|좌석\s*(?:연장|반납|예약|배정|남은|취소)|열람실\s*(?:빈|좌석|예약)|스터디룸\s*(?:예약|취소|내역)"
    r"|(?:오늘|내일|지금|이번\s*주)?\s*(?:학식|식당|메뉴|조식|중식|석식|날씨|미세먼지|기온|강수|버스|정류장|도착)"
    r"|알림\s*(?:등록|추가|설정|목록|삭제|취소|해제)|리마인더|브리핑|선톡|방해금지|기억(?:해|목록|삭제)|잊어"
    r"|메모해|기억하고|오픈\s*루프|마감\s*항목|할\s*일|예약\s*작업|예약\s*목록|외박\s*신청|빈\s*자리|스나이퍼|감시|키워드\s*알림|공지\s*알림",
    re.IGNORECASE,
)

_KNOWLEDGE_INTENT_OVERRIDE_RE = re.compile(
    r"규정|기준|요건|졸업|방법|어떻게|앱|어플|장바구니|신청\s*방법|주의사항|학칙"
    r"|가능(?:해|한가|하나요|합니까|할까)|되나요|돼요|수강\s*신청|수강신청",
    re.IGNORECASE,
)

_TOPIC_SWITCH_KNOWLEDGE_RE = re.compile(
    r"휴학|복학|장학금|기숙사|등록금|셔틀|이러닝|도서관",
    re.IGNORECASE,
)

_ANAPHORIC_ANCHOR_RE = re.compile(
    r"(?:그|저|이)\s*(?:중|거|것|링크|원문|항목)|아까|방금|위에서|그걸로|첫\s*번째|두\s*번째|세\s*번째",
    re.IGNORECASE,
)

_CONTEXT_FOLLOWUP_RE = re.compile(
    r"(?:그|저|이)\s*중|그거|그것|저거|이거|아까|방금|위에서|첫\s*번째|두\s*번째|세\s*번째|나머지"
    r"|(?:제일|가장)\s*(?:싼|빠른|높은|낮은|많은|적은)\s*(?:거|것|메뉴|과목)"
    r"|더\s*자세히|자세히\s*알려|(?:그|저|이|아까|방금|해당)\s*(?:링크|원문|항목)|그걸로|다른\s*건|또\s*뭐",
    re.IGNORECASE,
)

_ALLOWED_ZERO_TOOL_DRAFT_RE = re.compile(
    r"인천대학교와\s*(?:관련|무관)|학교\s*관련\s*질문|범위\s*밖|(?:도움을?|답해)\s*드리기\s*(?:어렵|어려워)"
    r"|지원하지\s*않|확인하지\s*못했|확인할\s*수\s*없|자료에서\s*찾지\s*못했",
    re.IGNORECASE,
)


def is_pure_chitchat_or_meta(user_message: str) -> bool:
    """짧은 인사·감사·호응 및 순수 메타 질문인지 판별한다."""
    normalized = re.sub(r"[\s!?.,~^]+", "", (user_message or "").strip())
    if not normalized or len(normalized) > 28:
        return False
    return bool(_PURE_CHITCHAT_RE.match(normalized))


def is_reformat_followup(user_message: str) -> bool:
    """이전 턴 근거를 단순히 재정리·요약·번역해 달라는 요청인지 판별한다."""
    return bool(_REFORMAT_FOLLOWUP_RE.search(user_message or ""))


def is_context_dependent_followup(user_message: str) -> bool:
    """직전 턴 결과를 지시·필터링·확장하는 후속 질문인지 판별한다."""
    text = (user_message or "").strip()
    if not text:
        return False
    if _KNOWLEDGE_INTENT_OVERRIDE_RE.search(text):
        return False
    if _TOPIC_SWITCH_KNOWLEDGE_RE.search(text) and not _ANAPHORIC_ANCHOR_RE.search(text):
        return False
    return bool(_CONTEXT_FOLLOWUP_RE.search(text))


def is_personal_or_realtime_only_query(user_message: str) -> bool:
    """규정/방법/앱 질의가 섞이지 않은 순수 개인·실시간 도구 전용 요청인지 판별한다."""
    text = (user_message or "").strip()
    if not text:
        return False
    if _KNOWLEDGE_INTENT_OVERRIDE_RE.search(text):
        return False
    return bool(_PERSONAL_OR_REALTIME_RE.search(text))


def should_prefetch_knowledge(user_message: str, has_prior_evidence: bool = False) -> bool:
    """0단계 병렬 지식 프리페치를 실행할 질문인지 결정론적으로 판별한다."""
    text = (user_message or "").strip()
    if not text:
        return False
    if is_pure_chitchat_or_meta(text):
        return False
    if is_personal_or_realtime_only_query(text):
        return False
    if has_prior_evidence and (is_reformat_followup(text) or is_context_dependent_followup(text)):
        return False
    return True


def is_zero_tool_allowed_turn(
    user_message: str,
    draft_answer: str,
    has_prior_evidence: bool = False,
) -> bool:
    """근거(evidence) 없이 도구 호출 0회로 답변을 내보내도 안전한 턴인지 판별한다."""
    if is_pure_chitchat_or_meta(user_message):
        return True
    if has_prior_evidence and (is_reformat_followup(user_message) or is_context_dependent_followup(user_message)):
        return True
    if _ALLOWED_ZERO_TOOL_DRAFT_RE.search(draft_answer or ""):
        return True
    return False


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
