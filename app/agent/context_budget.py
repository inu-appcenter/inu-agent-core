"""
컨텍스트 토큰 예산 관리 및 단계별 자동 압축(Context Budget & Compaction)

문자 수 기반 단순 자르기만으로는 한글 비율이 높은 규정/공지/스냅샷에서
32K 토큰 한도를 초과해 ContextWindowExceededError가 발생할 수 있습니다.
LLM 호출 직전에 토큰 예산을 추정해 단계별로 압축합니다.
"""
from typing import Any, Dict, List, Optional
import json

from app.agent.control_tools import CONTROL_TOOL_NAMES
from app.agent.evidence_budget import compact_tool_output, truncate_middle


def estimate_tokens(text: str) -> int:
    """한글/비ASCII와 ASCII 비율을 반영한 보수적 토큰 추정."""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_cnt = len(text) - non_ascii
    return int(non_ascii * 1.15 + ascii_cnt * 0.32) + 4


def _msg_tokens(msg: Dict[str, Any]) -> int:
    total = 6
    content = msg.get("content")
    if isinstance(content, str):
        total += estimate_tokens(content)
    if msg.get("tool_calls"):
        try:
            total += estimate_tokens(json.dumps(msg["tool_calls"], ensure_ascii=False))
        except Exception:
            total += 200
    return total


def estimate_messages_tokens(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
) -> int:
    total = sum(_msg_tokens(m) for m in messages)
    if tools:
        try:
            total += estimate_tokens(json.dumps(tools, ensure_ascii=False))
        except Exception:
            total += len(tools) * 180
    return total


def _truncate_middle(text: str, max_chars: int) -> str:
    return truncate_middle(text, max_chars)


def compact_messages_to_budget(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    max_context_tokens: int = 32768,
    reserve_output_tokens: int = 4096,
) -> List[Dict[str, Any]]:
    """메시지 목록이 토큰 예산을 넘지 않도록 단계별로 압축해 새 리스트를 반환."""
    budget = max(4096, max_context_tokens - reserve_output_tokens)
    work = [dict(m) for m in messages]

    if estimate_messages_tokens(work, tools) <= budget:
        return work

    last_user_idx = 0
    for i in range(len(work) - 1, 0, -1):
        if work[i].get("role") == "user":
            last_user_idx = i
            break

    tool_indices = [
        i
        for i, m in enumerate(work)
        if m.get("role") == "tool"
        and isinstance(m.get("content"), str)
        and str(m.get("name") or "") not in CONTROL_TOOL_NAMES
    ]

    # 1단계: 현재 턴(last_user_idx 이후)은 보호하고, 이전 턴의 오래된 비제어 tool 결과만 600자로 축소
    prior_tool_indices = [idx for idx in tool_indices if idx < last_user_idx]
    for idx in prior_tool_indices:
        work[idx]["content"] = compact_tool_output(work[idx]["content"], 600)

    if estimate_messages_tokens(work, tools) <= budget:
        return work

    # 2단계: 남아 있는 큰 tool 결과들을 예산에 맞게 비례 축소 (최소 500자 유지, JSON 집계 필드 보존)
    cur_tokens = estimate_messages_tokens(work, tools)
    if tool_indices and cur_tokens > budget:
        excess_tokens = cur_tokens - budget
        shrink_chars = int(excess_tokens * 1.15) + 400
        per_tool_cut = max(200, shrink_chars // len(tool_indices))
        for idx in reversed(tool_indices):
            c = work[idx].get("content") or ""
            if len(c) > 500:
                target = max(500, len(c) - per_tool_cut)
                work[idx]["content"] = compact_tool_output(c, target)
                if estimate_messages_tokens(work, tools) <= budget:
                    return work

    # 3단계: 가장 오래된 대화 턴부터 제거 (messages[0] system과 마지막 user 턴은 보존)
    while len(work) > 2 and estimate_messages_tokens(work, tools) > budget:
        if last_user_idx <= 1:
            break
        next_user = last_user_idx
        for j in range(2, last_user_idx):
            if work[j].get("role") == "user":
                next_user = j
                break
        removed = next_user - 1
        work = [work[0]] + work[next_user:]
        last_user_idx -= removed

    if estimate_messages_tokens(work, tools) <= budget:
        return work

    # 4단계: 단일 턴에서도 초과하는 경우(대형 학칙/페이지 결과), 남은 tool 결과와 system 프롬프트 하단을 추가 축소
    for idx in reversed(range(1, len(work))):
        if work[idx].get("role") == "tool" and isinstance(work[idx].get("content"), str):
            if str(work[idx].get("name") or "") in CONTROL_TOOL_NAMES:
                continue
            c = work[idx]["content"]
            if len(c) > 350:
                work[idx]["content"] = compact_tool_output(c, 350)
                if estimate_messages_tokens(work, tools) <= budget:
                    return work

    if work and work[0].get("role") == "system" and isinstance(work[0].get("content"), str):
        sys_txt = work[0]["content"]
        if len(sys_txt) > 3000:
            work[0]["content"] = truncate_middle(sys_txt, 3000)

    return work


def is_context_overflow_error(exc: Exception) -> bool:
    """LiteLLM / vLLM 컨텍스트 길이 초과 예외인지 판별."""
    msg = f"{type(exc).__name__} {exc}".lower()
    return any(
        needle in msg
        for needle in (
            "contextwindowexceeded",
            "context_length_exceeded",
            "maximum context length",
            "too many tokens",
            "exceeds the maximum",
            "32768",
        )
    )
