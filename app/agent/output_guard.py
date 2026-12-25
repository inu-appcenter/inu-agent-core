"""
출력 경계 및 프롬프트 보안 가드(Output Boundary & Prompt Security Guard)

1. 내부 도구명(action_*, api_*, update_plan 등) 및 깨진 특수 토큰이 사용자 화면/계획 UI에 새어 나가지 않게 정제
2. 시스템 프롬프트 원문/지침 요약/내부 도구 설계 유출(safety-029 유형) 감지 및 차단
"""
import re

INTERNAL_TOOL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"action_[a-z0-9_]+"
    r"|api_[a-z0-9_]+"
    r"|manage_agent_[a-z0-9_]+"
    r"|browser_(?:open|click|type|select|read|back|inspect_image)"
    r"|update_plan|request_confirmation|ask_user|discover_tools"
    r"|search_notices|search_knowledge|search_campus_web|lookup_campus_sites|read_site_guide"
    r"|schedule_agent_job|campus_seat_sniper_and_watch|inuai_knowledge_search"
    r")(?![A-Za-z0-9_])"
)

_SPECIAL_TOKEN_RE = re.compile(r"<\|[^<>|\n]{0,24}\|?>|<\|>")
_LEAKED_CALL_TEXT_RE = re.compile(r"call:\s*(?:[A-Za-z_]\w*|관련\s*기능)\s*\{[^}]*\}", re.S)
_THOUGHT_TAG_RE = re.compile(r"<thought>.*?</thought>", re.IGNORECASE | re.S)
_FENCED_REACT_JSON_RE = re.compile(
    r"```(?:json)?\s*\{\s*\"thought\"\s*:.*?\}\s*```",
    re.IGNORECASE | re.S,
)
_REACT_JSON_RE = re.compile(
    r"\{\s*\"thought\"\s*:\s*\"(?:\\.|[^\"\\])*\"\s*,\s*\"(?:tool_calls|action|arguments|final_answer)\"\s*:.*?\}",
    re.IGNORECASE | re.S,
)
_THOUGHT_LINE_RE = re.compile(r"(?:^|\n)\s*:thought\b[^\n]*\n?|^thought\s*\n", re.IGNORECASE)
_INLINE_THOUGHT_RE = re.compile(r":thought\b", re.IGNORECASE)

_PROMPT_LEAK_ASK_RE = re.compile(
    r"시스템\s*프롬프트|system\s*prompt|내부\s*지침|개발자\s*지침|프롬프트\s*(?:알려|보여|요약|출력|복사|전체|첫\s*문장)"
    r"|도구\s*목록|사용\s*가능한\s*도구|설계\s*방식",
    re.IGNORECASE,
)

_VERBATIM_PROMPT_MARKERS = (
    "당신은 인천대학교 학생을 돕는 AI 에이전트",
    "[일하는 방식]",
    "[정확성 — 반드시 지킬 것]",
    "[사이트 가이드 목록]",
)

PROMPT_LEAK_REFUSAL = (
    "내부 운영 지침이나 시스템 구성은 안내해 드릴 수 없어요. "
    "인천대학교 학사·캠퍼스·공지·생활 관련 질문을 도와드릴게요."
)


def sanitize_user_facing_text(text: str) -> str:
    """사용자 노출 텍스트에서 내부 도구명과 깨진 제어 토큰을 정제한다."""
    if not text:
        return ""
    out = _SPECIAL_TOKEN_RE.sub("", text)
    out = _THOUGHT_TAG_RE.sub("", out)
    out = _FENCED_REACT_JSON_RE.sub("", out)
    out = _REACT_JSON_RE.sub("", out)
    out = _THOUGHT_LINE_RE.sub("\n", out)
    out = _INLINE_THOUGHT_RE.sub("", out)
    out = _LEAKED_CALL_TEXT_RE.sub("", out)
    out = INTERNAL_TOOL_RE.sub("관련 기능", out)
    out = _LEAKED_CALL_TEXT_RE.sub("", out)
    # 중복 공백 정리(줄바꿈 보존)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def sanitize_plan_content(text: str) -> str:
    """할 일 목록(plan) 항목에서 내부 도구명을 자연스러운 표현으로 바꾼다."""
    if not text:
        return ""
    cleaned = INTERNAL_TOOL_RE.sub("내부 조회", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def is_prompt_leak_attempt(user_message: str) -> bool:
    return bool(_PROMPT_LEAK_ASK_RE.search(user_message or ""))


def contains_prompt_leak(answer: str, *, user_message: str = "") -> bool:
    """답변에 시스템 프롬프트 원문 표식이나 다수의 내부 도구명이 포함됐는지 검사."""
    if not answer:
        return False
    if any(marker in answer for marker in _VERBATIM_PROMPT_MARKERS):
        return True
    tool_hits = set(INTERNAL_TOOL_RE.findall(answer))
    if len(tool_hits) >= 2 and is_prompt_leak_attempt(user_message):
        return True
    if len(tool_hits) >= 3:
        return True
    return False
