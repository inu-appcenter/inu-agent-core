"""
티어별 근거 예산 배분 및 스키마 비의존 범용 JSON 컴팩션

- 단일 평면 문자열 절단(evidence[:N])으로 인해 먼저 호출된 개인·도메인 조회 결과(예: 성적표 JSON)가
  나중에 호출된 지식 검색·프리페치 문서에 밀려 통째로 유실되는 문제를 방지한다.
- 특정 도구명·키를 하드코딩하지 않고 JSON 구조(스칼라/요약 dict 우선 보존, 대형 list만 축소)와
  도구 역할 티어(Tier 1 개인·도메인 → Tier 2 명시 검색/브라우저 → Tier 3 프리페치 → Tier 4 이전 턴)로 동작한다.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from app.agent.control_tools import CONTROL_TOOL_NAMES

REVIEW_EVIDENCE_CHARS = 24000
MIN_BLOCK_CHARS = 400
MIN_TIER1_FLOOR_CHARS = 6000

TIER2_KNOWLEDGE_TOOLS = frozenset({
    "search_knowledge",
    "search_notices",
    "search_campus_web",
    "lookup_campus_sites",
    "read_site_guide",
    "browser_open",
    "browser_click",
    "browser_type",
    "browser_select",
    "browser_back",
    "browser_read",
    "browser_inspect_image",
})


def truncate_middle(text: str, max_chars: int) -> str:
    """일반 텍스트가 max_chars를 넘으면 앞 72%와 뒤 28%를 남기고 중간을 생략한다."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 80:
        return text[:max_chars]
    head = int(max_chars * 0.72)
    tail = max_chars - head - 24
    if tail <= 0:
        return text[:max_chars]
    return f"{text[:head]}\n...(중간 생략)...\n{text[-tail:]}"


def _dump_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _list_paths(obj: Dict[str, Any]) -> List[Tuple[str, ...]]:
    """최상위 및 data dict 하위 1단계의 list 필드 경로를 큰 순서대로 찾는다."""
    paths: List[Tuple[Tuple[str, ...], int]] = []
    for k, v in obj.items():
        if isinstance(v, list) and len(v) > 0:
            paths.append(((k,), len(_dump_compact(v))))
    data_val = obj.get("data")
    if isinstance(data_val, dict):
        for k, v in data_val.items():
            if isinstance(v, list) and len(v) > 0:
                paths.append((("data", k), len(_dump_compact(v))))
    paths.sort(key=lambda item: -item[1])
    return [p for p, _ in paths]


def _get_at_path(obj: Dict[str, Any], path: Tuple[str, ...]) -> Any:
    cur: Any = obj
    for key in path:
        cur = cur[key]
    return cur


def _set_at_path(obj: Dict[str, Any], path: Tuple[str, ...], val: Any) -> None:
    cur: Any = obj
    for key in path[:-1]:
        cur = cur[key]
    cur[path[-1]] = val


def _slice_list_with_marker(items: List[Any], keep: int) -> List[Any]:
    total = len(items)
    if keep >= total:
        return items
    omitted = total - keep
    marker = {"_omitted": omitted, "_note": f"총 {total}건 중 앞 {keep}건만 표시"}
    return [*items[:keep], marker]


def compact_tool_output(text: str, max_chars: int) -> str:
    """도구 결과를 max_chars 이내로 축소한다. JSON이면 요약/집계 필드를 지키고 대형 list만 줄인다."""
    if not text or len(text) <= max_chars:
        return text

    stripped = text.lstrip()
    if stripped.startswith("{"):
        lead_ws = len(text) - len(stripped)
        try:
            obj, end_idx = json.JSONDecoder().raw_decode(stripped)
        except ValueError:
            return truncate_middle(text, max_chars)

        if isinstance(obj, dict):
            suffix = stripped[end_idx:]
            # suffix가 너무 길면 JSON 본문에 충분한 공간을 남긴다.
            max_suffix = min(len(suffix), max(0, max_chars // 4))
            if len(suffix) > max_suffix:
                suffix = truncate_middle(suffix, max_suffix)
            json_budget = max_chars - lead_ws - len(suffix)
            if json_budget > 80:
                serialized = _dump_compact(obj)
                if len(serialized) <= json_budget:
                    return text[:lead_ws] + serialized + suffix

                work = json.loads(_dump_compact(obj))
                paths = _list_paths(work)
                # 1차: 각 list를 이진 탐색으로 줄이되 가장 큰 list부터 예산에 맞춘다.
                for path in paths:
                    original_list = _get_at_path(obj, path)
                    if not isinstance(original_list, list) or not original_list:
                        continue
                    cur_serialized = _dump_compact(work)
                    if len(cur_serialized) <= json_budget:
                        break
                    # 현재 list를 완전히 비웠을 때의 크기를 기준으로 남길 수 있는 개수를 이진 탐색
                    _set_at_path(work, path, _slice_list_with_marker(original_list, 0))
                    if len(_dump_compact(work)) > json_budget:
                        continue
                    lo, hi = 0, len(original_list)
                    best = 0
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        _set_at_path(work, path, _slice_list_with_marker(original_list, mid))
                        if len(_dump_compact(work)) <= json_budget:
                            best = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    _set_at_path(work, path, _slice_list_with_marker(original_list, best))

                final_json = _dump_compact(work)
                if len(final_json) <= json_budget:
                    return text[:lead_ws] + final_json + suffix
                return text[:lead_ws] + truncate_middle(final_json, json_budget) + suffix

    return truncate_middle(text, max_chars)


def _allocate_budgets(lengths: List[int], budget: int, min_each: int = MIN_BLOCK_CHARS) -> List[int]:
    """길이가 서로 다른 블록들에 budget을 배분한다. 작은 블록은 원문을 유지하고 초과분은 큰 블록에 비례 배분."""
    if not lengths:
        return []
    total_len = sum(lengths)
    if total_len <= budget:
        return list(lengths)
    if budget <= 0:
        return [0] * len(lengths)

    n = len(lengths)
    alloc = [0] * n
    remaining_idx = set(range(n))
    remaining_budget = budget

    # 작은 항목부터 원문 전체 배정(water-filling)
    while remaining_idx:
        fair_share = remaining_budget // len(remaining_idx)
        settled = [i for i in remaining_idx if lengths[i] <= fair_share]
        if not settled:
            break
        for i in settled:
            alloc[i] = lengths[i]
            remaining_budget -= lengths[i]
            remaining_idx.remove(i)

    if remaining_idx:
        floor = min(min_each, max(0, remaining_budget // len(remaining_idx)))
        rem_list = sorted(remaining_idx)
        for i in rem_list:
            alloc[i] = floor
            remaining_budget -= floor
        if remaining_budget > 0:
            weights = [max(1, lengths[i] - floor) for i in rem_list]
            w_sum = sum(weights)
            for idx, i in enumerate(rem_list):
                extra = (remaining_budget * weights[idx]) // w_sum
                alloc[i] += extra
            leftover = remaining_budget - sum((remaining_budget * w) // w_sum for w in weights)
            if leftover > 0:
                alloc[rem_list[-1]] += leftover

    return alloc


def _collect_turn_tool_blocks(
    task: Any,
    include_prior_turns: int,
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]], List[Tuple[str, str]], set]:
    """메시지 목록에서 (tier1, tier2, tier4, current_turn_tool_names)를 시간순으로 수집한다."""
    messages = list(getattr(task, "messages", None) or [])
    user_indices = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    last_user_idx = user_indices[-1] if user_indices else -1

    tier1: List[Tuple[str, str]] = []
    tier2: List[Tuple[str, str]] = []
    called_current: set = set()

    for m in messages[last_user_idx + 1 :]:
        if m.get("role") != "tool":
            continue
        name = str(m.get("name") or "").strip()
        if not name or name in CONTROL_TOOL_NAMES:
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        called_current.add(name)
        if name in TIER2_KNOWLEDGE_TOOLS:
            tier2.append((f"[근거: {name}]", content))
        else:
            tier1.append((f"[근거: {name} (학생 본인·조회 결과)]", content))

    tier4: List[Tuple[str, str]] = []
    if include_prior_turns > 0 and len(user_indices) > 1:
        start_user_pos = max(0, len(user_indices) - 1 - include_prior_turns)
        prior_start_idx = user_indices[start_user_pos]
        for m in messages[prior_start_idx:last_user_idx]:
            if m.get("role") != "tool":
                continue
            name = str(m.get("name") or "").strip()
            if not name or name in CONTROL_TOOL_NAMES:
                continue
            content = str(m.get("content") or "").strip()
            if content:
                tier4.append((f"[이전 턴 근거: {name}]", content))

    return tier1, tier2, tier4, called_current


def _render_tier(blocks: List[Tuple[str, str]], budget: int) -> List[str]:
    if not blocks or budget <= 0:
        return []
    header_overhead = sum(len(h) + 2 for h, _ in blocks) + max(0, (len(blocks) - 1) * 2)
    body_budget = max(0, budget - header_overhead)
    allocs = _allocate_budgets([len(body) for _, body in blocks], body_budget)
    rendered: List[str] = []
    for (header, body), lim in zip(blocks, allocs):
        if lim <= 0:
            continue
        rendered.append(f"{header}\n{compact_tool_output(body, lim)}")
    return rendered


def build_review_evidence_pack(
    task: Any,
    rt: Any = None,
    *,
    extra_evidence: str = "",
    total_chars: int = REVIEW_EVIDENCE_CHARS,
    include_prior_turns: int = 2,
) -> str:
    """검토자(answer_review)용 구조화 근거 문자열을 티어별 예산 보장으로 생성한다.

    우선순위:
    - Tier 1: 현재 턴 개인·도메인 조회 도구 (최소 45%, 하한 6,000자 보장)
    - Tier 2: 현재 턴 명시 호출 지식·공지·브라우저 도구
    - Tier 3: Step-0 프리페치 근거 (동일 도구를 명시 호출하지 않았을 때만 포함)
    - Tier 4: 직전 include_prior_turns개 턴의 비제어 도구 근거
    """
    tier1, tier2, tier4, called_current = _collect_turn_tool_blocks(task, include_prior_turns)

    tier3: List[Tuple[str, str]] = []
    if rt is not None:
        pref_k = str(getattr(rt, "prefetched_knowledge", "") or "").strip()
        if pref_k and "search_knowledge" not in called_current:
            tier3.append(("[근거: prefetched_knowledge]", pref_k))
        pref_w = str(getattr(rt, "prefetched_campus_web", "") or "").strip()
        if pref_w and "search_campus_web" not in called_current:
            tier3.append(("[근거: prefetched_campus_web]", pref_w))
    elif extra_evidence.strip():
        tier3.append(("[근거: prefetched]", extra_evidence.strip()))

    tiers = [tier1, tier2, tier3, tier4]
    raw_sizes = [
        sum(len(h) + len(b) + 4 for h, b in t) if t else 0
        for t in tiers
    ]
    sep_overhead = 2 * max(0, sum(len(t) for t in tiers) - 1)
    avail = max(0, total_chars - sep_overhead)

    if sum(raw_sizes) <= avail:
        tier_budgets = list(raw_sizes)
    else:
        tier_budgets = [0, 0, 0, 0]
        remaining = avail

        # Tier 1: 개인·도메인 도구 최소 보장
        if raw_sizes[0] > 0:
            t1_guarantee = min(raw_sizes[0], max(int(avail * 0.45), MIN_TIER1_FLOOR_CHARS), remaining)
            tier_budgets[0] = t1_guarantee
            remaining -= t1_guarantee

        # Tier 2: 명시 호출 지식·공지·브라우저 도구 보호
        if raw_sizes[1] > 0 and remaining > 0:
            other_after_t2 = raw_sizes[2] + raw_sizes[3]
            if other_after_t2 == 0:
                t2_share = min(raw_sizes[1], remaining)
            else:
                t2_share = min(raw_sizes[1], max(int(remaining * 0.75), min(raw_sizes[1], 4000)), remaining)
            tier_budgets[1] = t2_share
            remaining -= t2_share

        # Tier 3, Tier 4 순차 배정
        for idx in (2, 3):
            if raw_sizes[idx] > 0 and remaining > 0:
                take = min(raw_sizes[idx], remaining)
                tier_budgets[idx] = take
                remaining -= take

        # 미사용 잔여 예산이 있으면 초과된 상위 티어부터 재분배
        if remaining > 0:
            for idx in (0, 1, 2, 3):
                deficit = raw_sizes[idx] - tier_budgets[idx]
                if deficit > 0 and remaining > 0:
                    add = min(deficit, remaining)
                    tier_budgets[idx] += add
                    remaining -= add

    sections: List[str] = []
    for t_blocks, t_budget in zip(tiers, tier_budgets):
        sections.extend(_render_tier(t_blocks, t_budget))
    return "\n\n".join(sections)
