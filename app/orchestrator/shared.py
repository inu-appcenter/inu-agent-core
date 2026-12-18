"""
오케스트레이터 및 실행기 공용 헬퍼 (단말기 판별, 학적 문맥 포맷, 히스토리 변환, LLM 스트리밍 합성)
"""
from typing import Any, AsyncGenerator, Dict, List, Optional

from app.core.errors import safe_stream_error
from app.core.logging import logger
from app.llm.client import llm_client
from app.llm.schemas import AgentStreamEvent
from app.tools.base import BaseTool

SYLLABUS_KEYWORDS = ("강의계획서", "실라버스", "수업계획", "syllabus")
DOWNLOAD_KEYWORDS = ("다운로드", "다운", "pdf", "저장", "다운받")
CONTACT_KEYWORDS = (
    "연락처", "전화번호", "전화", "연구실", "번호", "이메일", "메일",
    "교수님", "교수", "담임교수", "지도교수", "과사", "사무실", "찾아줘",
)


def has_action_runner(client_ctx: Optional[Dict[str, Any]]) -> bool:
    """클라이언트 컨텍스트가 앱 또는 브라우저 확장 액션 러너를 보유하는지 확인한다."""
    ctx = client_ctx or {}
    return bool(ctx.get("hasActionRunner") or ctx.get("hasExtension") or ctx.get("isApp"))


def is_timetable_tool(tool: BaseTool) -> bool:
    """시간표/수강신청 도메인 도구 여부를 판별한다."""
    name_lower = tool.name.lower()
    return (
        tool.category == "TIMETABLE"
        or "timetable" in name_lower
        or "sukang" in name_lower
        or "tlsn" in name_lower
    )


def is_syllabus_download_query(message: str) -> bool:
    q = message.lower()
    return any(k in q for k in SYLLABUS_KEYWORDS) and any(k in q for k in DOWNLOAD_KEYWORDS)


def is_contact_query(message: str) -> bool:
    return any(kw in message for kw in CONTACT_KEYWORDS)


def portal_auth_prompt_text(is_app: bool) -> str:
    if is_app:
        return "포털 계정 연동이 필요합니다. 화면의 [포털 계정 연동하기] 버튼을 눌러 1회 연동을 완료한 뒤 다시 질문해 주세요."
    return "포털 계정 연동이 필요합니다. 화면의 연동 카드 또는 상단 [포털 연동] 버튼을 눌러 연동을 완료한 뒤 다시 질문해 주세요."


def format_academic_context_suffix(academic_context: Optional[Dict[str, Any]]) -> str:
    """비식별 학적 정보를 지식베이스 질의용 참고 문구로 직렬화한다."""
    if not academic_context:
        return ""
    ac_parts = []
    for key, fmt in (
        ("entryYear", "입학연도={}학번"),
        ("departmentName", "학과={}"),
        ("enrollmentStatus", "학적상태={}"),
        ("acquiredCredits", "취득학점={}학점"),
        ("gradeAverage", "평점평균={}"),
    ):
        if academic_context.get(key):
            ac_parts.append(fmt.format(academic_context[key]))
    return f"\n\n[비식별 학적 참고정보: {', '.join(ac_parts)}]" if ac_parts else ""


def append_history_messages(messages: List[Dict[str, Any]], history: Optional[List[Any]], limit: int = 6) -> None:
    """최근 대화 이력을 OpenAI 메시지 형식으로 추가한다."""
    if not history:
        return
    for h in history[-limit:]:
        role = getattr(h, "role", None) or (h.get("role") if isinstance(h, dict) else "user")
        content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
        if content:
            messages.append({"role": "assistant" if role == "assistant" else "user", "content": content})


async def stream_llm_synthesis(
    synthesis_messages: List[Dict[str, Any]],
    *,
    empty_fallback_text: str,
    error_log_prefix: str,
    emit_done: bool = True,
) -> AsyncGenerator[AgentStreamEvent, None]:
    """최종 LLM 응답을 TOKEN/DONE/ERROR SSE 이벤트로 스트리밍한다."""
    try:
        tokens_emitted = 0
        async for token in llm_client.stream_chat(messages=synthesis_messages):
            tokens_emitted += 1
            yield AgentStreamEvent(event_type="TOKEN", content=token)
        if tokens_emitted == 0:
            yield AgentStreamEvent(event_type="TOKEN", content=empty_fallback_text)
        if emit_done:
            yield AgentStreamEvent(event_type="DONE")
    except Exception as exc:
        logger.error(f"{error_log_prefix} Synthesis error: {exc}", exc_info=True)
        yield AgentStreamEvent(event_type="ERROR", error=safe_stream_error(exc))
