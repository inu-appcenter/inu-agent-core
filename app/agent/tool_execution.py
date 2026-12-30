"""
에이전트 도구(내장 검색, 브라우저, 도메인 도구) 실행 및 단말기 액션 결과 반영
"""
import html
import inspect
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from app.agent.browser.controller import BrowserController
from app.agent.campus_search import SEARCH_CAMPUS_WEB, campus_search_enabled
from app.agent.control_tools import (
    ASK_USER,
    CONTROL_TOOL_NAMES,
    DISCOVER_TOOLS,
    UPDATE_PLAN,
    call_signature,
    normalize_options,
    normalize_plan,
)
from app.agent.executor import execute_agent_domain_tool
from app.agent.knowledge_search import SEARCH_KNOWLEDGE, knowledge_search_enabled
from app.agent.notice_search import SEARCH_NOTICES
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.tool_selector import _hidden_legacy_tools
from app.agent.turn_context import (
    BROWSER_RESULT_CHARS,
    FULL_LIST_RESULT_CHARS,
    GRADE_RESULT_CHARS,
    KNOWLEDGE_RESULT_CHARS,
    MAX_TOOL_RESULT_CHARS,
    NOTICE_RESULT_CHARS,
    CallOutcome,
    RunContext,
    _NO_CREDIT_RE,
    _browser_status,
    _consume_intent_credit,
    _domain_for_action,
    _extract_anonymized_academic_context,
    _extract_inuchat_history,
    _grant_intent_credit,
    _has_intent_credit,
    _mask,
    _needs_missing_device,
    _no_device_result,
    _truncate,
    find_browser_element,
)
from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.core.ssv_parser import is_internal_do_url, normalize_action_callback_data
from app.llm.schemas import AgentStreamEvent, AskUserPayload, ChatRequest, PlanItemPayload
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.tools.base import BaseTool
from app.tools.openapi import FULL_LIST_TOOLS
from app.tools.registry import tool_registry


def format_browse_snapshot(raw_snapshot: Any) -> str:
    """BROWSER_SNAPSHOT 페이로드를 본문 우선 순서로 정제하고 PII를 마스킹한다."""
    if isinstance(raw_snapshot, dict) and ("text" in raw_snapshot or "links" in raw_snapshot):
        parts: List[str] = []
        url = str(raw_snapshot.get("url") or "").strip()
        title = str(raw_snapshot.get("title") or "").strip()
        if url:
            parts.append(f"URL: {url}")
        if title:
            parts.append(f"Title: {title}")
        body_text = str(raw_snapshot.get("text") or "").strip()
        if body_text:
            lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
            parts.append("[페이지 본문]\n" + "\n".join(lines)[:4500])
        raw_links = raw_snapshot.get("links")
        if isinstance(raw_links, list) and raw_links:
            seen_urls = set()
            link_lines: List[str] = []
            for lk in raw_links:
                if not isinstance(lk, dict):
                    continue
                lk_url = str(lk.get("url") or "").strip()
                lk_text = str(lk.get("text") or "").strip()
                if not lk_url or lk_url in seen_urls:
                    continue
                seen_urls.add(lk_url)
                link_lines.append(f"- {lk_text or '(링크)'}: {lk_url}")
                if len(link_lines) >= 35:
                    break
            if link_lines:
                parts.append("[주요 링크]\n" + "\n".join(link_lines)[:2000])
        formatted = "\n\n".join(parts)
    elif isinstance(raw_snapshot, (dict, list)):
        formatted = json.dumps(raw_snapshot, ensure_ascii=False)[:6500]
    else:
        formatted = str(raw_snapshot)[:6500]

    sanitized = sanitize_text(formatted, preserve_campus_email=True)
    sanitized = re.sub(r"\b(?:19|20)\d{7}\b", "[학번 마스킹]", sanitized)
    return sanitized[:6500]


async def _discover_tools(
    task: AgentTask,
    args: Dict[str, Any],
    *,
    max_results: int = 6,
    max_pinned: int = 24,
) -> Dict[str, Any]:
    """전체 ToolRegistry에서 시맨틱/키워드 매칭으로 도구를 찾아 task.pinned_tools에 편입한다."""
    query = str(args.get("query") or "").strip()
    category_filter = str(args.get("category") or "").strip().upper()
    if not query and not category_filter:
        return {"query": "", "discovered": [], "note": "검색어(query)를 입력해 주세요."}

    hidden = _hidden_legacy_tools()
    all_candidates = [
        t
        for t in tool_registry.list_tools()
        if t.name not in hidden and t.name not in CONTROL_TOOL_NAMES
    ]
    if category_filter:
        filtered = [t for t in all_candidates if str(getattr(t, "category", "")).upper() == category_filter]
        candidates = filtered if filtered else all_candidates
    else:
        candidates = all_candidates

    scores: Dict[str, float] = {t.name: 0.0 for t in candidates}
    if query:
        try:
            from app.orchestrator.retriever import tool_retriever

            if tool_retriever.is_indexed:
                retrieved = await tool_retriever.retrieve(query=query, top_k=8)
                for rank, t in enumerate(retrieved):
                    if t.name in scores:
                        scores[t.name] += max(1.0, 8.0 - rank) * 1.5
        except Exception as exc:
            logger.debug(f"[DISCOVER_TOOLS] semantic retrieve skipped: {exc}")

        tokens = [tok.lower() for tok in query.replace(",", " ").replace("/", " ").split() if len(tok) >= 2]
        if not tokens and len(query) >= 1:
            tokens = [query.lower()]
        for t in candidates:
            haystack = f"{t.name} {t.category} {t.description}".lower()
            hits = sum(1 for tok in tokens if tok in haystack)
            if hits:
                scores[t.name] += hits * 3.0
                if any(tok in t.name.lower() for tok in tokens):
                    scores[t.name] += 2.0
    else:
        for t in candidates:
            scores[t.name] += 1.0

    ranked = sorted(
        (
            t for t in candidates
            if (not query and scores.get(t.name, 0.0) > 0.0)
            or scores.get(t.name, 0.0) >= 9.0
            or (
                any(tok in f"{t.name} {t.category} {t.description}".lower() for tok in tokens)
                if query
                else False
            )
        ),
        key=lambda t: (-scores[t.name], t.name),
    )[:max_results]

    for t in ranked:
        if t.name in task.pinned_tools:
            task.pinned_tools.remove(t.name)
        task.pinned_tools.append(t.name)
    if len(task.pinned_tools) > max_pinned:
        task.pinned_tools = task.pinned_tools[-max_pinned:]

    discovered = [
        {
            "name": t.name,
            "category": t.category,
            "description": str(t.description or "")[:180],
        }
        for t in ranked
    ]
    note = (
        "발견된 도구는 다음 단계에서 바로 호출할 수 있습니다."
        if discovered
        else "일치하는 추가 도구가 없습니다. 기존 도구나 브라우저(browser_open)를 활용하세요."
    )
    return {"query": query, "discovered": discovered, "note": note}


async def handle_control_call(
    task: AgentTask,
    rt: RunContext,
    tc: Dict[str, Any],
    name: str,
    args: Dict[str, Any],
    outcome: CallOutcome,
    *,
    browser_tool_names: frozenset | set,
    preflight_fn: Callable[..., Optional[List[AgentStreamEvent]]],
    execute_browser_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
    request_confirmation_fn: Callable[..., None],
) -> AsyncGenerator[AgentStreamEvent, None]:
    """update_plan, ask_user, request_confirmation, discover_tools 제어 도구를 처리한다."""
    if name == DISCOVER_TOOLS:
        res = await _discover_tools(task, args)
        outcome.content = json.dumps(res, ensure_ascii=False)
        return

    if name == UPDATE_PLAN:
        items = normalize_plan(args.get("items"))
        if not items:
            outcome.content = json.dumps({"ok": False, "error": "유효한 계획 항목이 없습니다.", "items": 0}, ensure_ascii=False)
            return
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

    bound_name = str(args.get("tool_name") or "")
    bound_args = args.get("tool_arguments") if isinstance(args.get("tool_arguments"), dict) else {}
    known = bound_name in browser_tool_names or (
        bound_name and bound_name not in CONTROL_TOOL_NAMES and tool_registry.get_tool(bound_name) is not None
    )
    if not known:
        outcome.content = json.dumps({
            "ok": False,
            "executed": False,
            "error": "UNKNOWN_TOOL",
            "tool_name": bound_name,
            "message": f"'{bound_name}' 작업 도구가 없습니다. 추측으로 다른 도구를 실행하지 않았습니다. 필요한 도구를 discover_tools로 찾거나 브라우저(browser_open)를 사용하세요.",
        }, ensure_ascii=False)
        return
    if bound_name not in browser_tool_names and _needs_missing_device(rt, tool_registry.get_tool(bound_name)):
        outcome.content = _no_device_result()
        return
    gate_events = preflight_fn(task, rt, bound_name, bound_args, tool_registry.get_tool(bound_name), outcome)
    if gate_events is not None:
        for ev in gate_events:
            yield ev
        return
    if bound_name in browser_tool_names and _has_intent_credit(task):
        async for ev in execute_browser_fn(task, rt, bound_name, dict(bound_args), tc["id"], outcome):
            yield ev
        return
    request_confirmation_fn(
        task, outcome, tc["id"], name, bound_name, bound_args,
        title=str(args.get("title") or "작업 실행"),
        summary=str(args.get("summary") or ""),
        details=args.get("details"),
        direct=False,
    )


async def handle_builtin_search(
    task: AgentTask,
    rt: RunContext,
    tc: Dict[str, Any],
    name: str,
    args: Dict[str, Any],
    outcome: CallOutcome,
    *,
    search_notices_fn: Callable[..., Any],
    search_knowledge_fn: Callable[..., Any],
    search_campus_web_fn: Optional[Callable[..., Any]] = None,
) -> AsyncGenerator[AgentStreamEvent, None]:
    """search_notices / search_knowledge / search_campus_web 내장 도구를 실행한다."""
    if name == SEARCH_CAMPUS_WEB:
        if not campus_search_enabled() or search_campus_web_fn is None:
            outcome.content = json.dumps({
                "error": "search_campus_web은 지금 쓸 수 없습니다.",
                "note": "search_notices나 browser_open으로 원문을 확인하세요.",
            }, ensure_ascii=False)
            return
        status_id = f"campus_{tc['id'][-8:] if tc.get('id') else uuid4().hex[:8]}"
        yield AgentStreamEvent(
            event_type="STATUS", status_id=status_id, status_title="인천대 사이트 통합 검색 중...",
            status_category="CAMPUS_BROWSE", status_state="running",
        )
        logger.info(f"[AGENT] search_campus_web args={json.dumps(args, ensure_ascii=False)[:300]}")
        campus_failed = False
        try:
            raw = await search_campus_web_fn(args)
            outcome.content = _truncate(raw, KNOWLEDGE_RESULT_CHARS)
        except Exception as e:
            campus_failed = True
            logger.exception("[AGENT] search_campus_web failed")
            outcome.content = json.dumps(
                {"ok": False, "executed": False, "error": f"인천대 사이트 통합 검색 실패 ({type(e).__name__}). browser_open으로 직접 여세요."},
                ensure_ascii=False,
            )
        yield AgentStreamEvent(
            event_type="STATUS", status_id=status_id,
            status_title="인천대 사이트 검색 실패" if campus_failed else "인천대 사이트 검색 완료",
            status_category="CAMPUS_BROWSE",
            status_state="failed" if campus_failed else "completed",
        )
        return

    if name == SEARCH_NOTICES:
        status_id = f"notice_{tc['id'][-8:] if tc.get('id') else uuid4().hex[:8]}"
        yield AgentStreamEvent(
            event_type="STATUS", status_id=status_id, status_title="학교 공지 게시판을 찾는 중...",
            status_category="CAMPUS_BROWSE", status_state="running",
        )
        logger.info(f"[AGENT] search_notices args={json.dumps(args, ensure_ascii=False)[:300]}")
        notice_failed = False
        try:
            raw = await search_notices_fn(args)
            outcome.content = _truncate(raw, NOTICE_RESULT_CHARS)
        except Exception as e:
            notice_failed = True
            logger.exception("[AGENT] search_notices failed")
            outcome.content = json.dumps(
                {"ok": False, "executed": False, "error": f"공지 검색 실패 ({type(e).__name__}). browser_open으로 게시판을 직접 여세요."}, ensure_ascii=False
            )
        yield AgentStreamEvent(
            event_type="STATUS", status_id=status_id,
            status_title="공지 게시판 확인 실패" if notice_failed else "공지 게시판 확인 완료",
            status_category="CAMPUS_BROWSE",
            status_state="failed" if notice_failed else "completed",
        )
        return

    if not knowledge_search_enabled():
        outcome.content = json.dumps({
            "error": "search_knowledge는 지금 쓸 수 없습니다.",
            "note": "학칙·규정은 search_notices로 공지를 찾거나 browser_open으로 원문을 여세요.",
        }, ensure_ascii=False)
        return

    status_id = f"knowledge_{tc['id'][-8:] if tc.get('id') else uuid4().hex[:8]}"
    yield AgentStreamEvent(
        event_type="STATUS", status_id=status_id, status_title="학칙·학사 자료를 찾는 중...",
        status_category="INU_AI_KNOWLEDGE", status_state="running",
    )
    logger.info(f"[AGENT] search_knowledge args={json.dumps(args, ensure_ascii=False)[:300]}")
    knowledge_failed = False
    try:
        inuchat_ctx = {"inuchat_history": _extract_inuchat_history(task), "session_id": task.task_id}
        if "context" in inspect.signature(search_knowledge_fn).parameters:
            raw = await search_knowledge_fn(args, context=inuchat_ctx)
        else:
            raw = await search_knowledge_fn(args)
        outcome.content = _truncate(raw, KNOWLEDGE_RESULT_CHARS)
        if '"results"' in raw and '"count": 0' not in raw:
            rt.used_knowledge = True
    except Exception as e:
        knowledge_failed = True
        logger.exception("[AGENT] search_knowledge failed")
        outcome.content = json.dumps(
            {"ok": False, "executed": False, "error": f"학칙·규정 검색 실패 ({type(e).__name__})", "note": "search_notices나 browser_open으로 원문을 확인하세요"},
            ensure_ascii=False,
        )
    yield AgentStreamEvent(
        event_type="STATUS", status_id=status_id,
        status_title="학칙·학사 자료 확인 실패" if knowledge_failed else "학칙·학사 자료 확인 완료",
        status_category="INU_AI_KNOWLEDGE",
        status_state="failed" if knowledge_failed else "completed",
    )


async def append_sitemap_hints(url: str, content: str, query: str, *, limit: int = 6) -> str:
    """browser_open 성공 시 SiteMenuMap에서 검증된 직행 메뉴 바로가기를 스냅샷 끝에 붙인다."""
    if not url or not content or content.lstrip().startswith('{"error":'):
        return content
    try:
        import asyncio
        from urllib.parse import urlparse

        from app.agent.site_map import site_menu_map

        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return content
        path = (parsed.path or "/").lower()
        is_root = path in ("/", "/index.do", "/nx/", "/nx", "/main.do") or bool(
            re.fullmatch(r"/sites/[^/]+/index\.do", path) or re.fullmatch(r"/[^/]+/index\.do", path)
        )
        menus = await asyncio.wait_for(
            site_menu_map.lookup_menus([host], query=query, limit=limit),
            timeout=0.8,
        )
        merged: List[Dict[str, str]] = []
        seen_urls: set[str] = set()
        for m in menus or []:
            u = str(m.get("url") or "").strip()
            if u and u not in seen_urls:
                seen_urls.add(u)
                merged.append({"label": str(m.get("label") or "").strip(), "url": u})
        if is_root or query:
            try:
                from app.tools.campus_site_directory import CampusSiteDirectoryTool

                for entry in CampusSiteDirectoryTool.entry_urls_for_host(host, path=path, query=query):
                    u = entry["url"]
                    if u not in seen_urls:
                        seen_urls.add(u)
                        merged.append(entry)
            except Exception:
                pass
        if not merged:
            return content
        if host == "www.inu.ac.kr":
            parts = [p for p in path.split("/") if p]
            subsite = parts[1] if len(parts) >= 2 and parts[0] == "sites" else (parts[0] if parts else "")
            if subsite and subsite not in ("inu", "bbs", "index.do", "main.do"):
                merged = [
                    m for m in merged
                    if f"/{subsite}/" in str(m.get("url") or "").lower()
                    or f"/sites/{subsite}/" in str(m.get("url") or "").lower()
                ]
                if not merged:
                    return content
        q_tokens = [t for t in re.findall(r"[a-z0-9가-힣]{2,}", (query or "").lower())]
        if not is_root and q_tokens:
            matched = [
                m for m in merged
                if any(tok in f"{m.get('label', '')} {m.get('url', '')}".lower() for tok in q_tokens)
            ]
            merged = matched
        elif not is_root:
            return content
        if not merged:
            return content
        # 이미 스냅샷 본문에 들어 있는 동일한 URL은 중복 표시하지 않는다
        filtered = [m for m in merged if m.get("url") and m["url"] not in content]
        if not filtered:
            return content
        lines = ["[자동 확인된 사이트 메뉴 바로가기]"]
        for m in filtered[:limit]:
            lines.append(f"- {m['label']}: {m['url']}")
        return _truncate(content + "\n\n" + "\n".join(lines), BROWSER_RESULT_CHARS)
    except Exception as exc:
        logger.debug(f"[AGENT] append_sitemap_hints skipped: {exc}")
        return content


async def execute_browser_tool(
    task: AgentTask,
    rt: RunContext,
    name: str,
    args: Dict[str, Any],
    tool_call_id: str,
    outcome: CallOutcome,
    *,
    approved: bool = False,
    request_confirmation_fn: Callable[..., None],
) -> AsyncGenerator[AgentStreamEvent, None]:
    """브라우저 도구를 실행하고 승인 필요/단말기 액션/스냅샷 결과를 outcome에 기록한다."""
    bound_url = args.pop("_url", None)
    if approved and bound_url and bound_url != task.browser.get("url"):
        outcome.content = json.dumps(
            {"error": "승인받은 뒤 페이지가 바뀌어 실행하지 않았습니다. 현재 페이지를 다시 확인하고 필요하면 다시 승인을 요청하세요."},
            ensure_ascii=False,
        )
        return

    if rt.exec_context.get("agent_user_id"):
        task.browser["observer_id"] = str(rt.exec_context["agent_user_id"])
    else:
        task.browser.pop("observer_id", None)
    controller = BrowserController(task.browser, rt.browser_caps, task.task_id)
    el = find_browser_element(task, args.get("ref"))
    trace_op = name.replace("browser_", "") if name.startswith("browser_") else name
    trace_entry: Dict[str, Any] = {
        "op": trace_op,
        "url": str(args.get("url") or task.browser.get("url") or ""),
        "element_kind": el.get("kind") if el else None,
        "element_label": el.get("name") if el else None,
        "ok": False,
    }
    explicit = approved or call_signature(name, {**args, "_url": task.browser.get("url")}) in task.approved_signatures
    status_id = f"browser_{tool_call_id[-8:] if tool_call_id else uuid4().hex[:8]}"
    yield _browser_status(status_id, name, args, task.browser.get("url"), "running")
    result = await controller.run(name, args, approved=False)
    if result.confirmation is not None and (explicit or _consume_intent_credit(task, result.confirmation)):
        if explicit and not _NO_CREDIT_RE.search(json.dumps(result.confirmation, ensure_ascii=False)):
            _grant_intent_credit(task)
        result = await controller.run(name, args, approved=True)
    yield _browser_status(
        status_id, name, args, task.browser.get("url"), "handoff" if result.action is not None else "completed",
    )

    if result.confirmation is not None:
        request_confirmation_fn(
            task, outcome, tool_call_id, name, name, {**args, "_url": task.browser.get("url")},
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
            kind="client_action", tool_call_id=tool_call_id, tool_name=name,
            payload={"action_id": result.action.action_id, "browser_op": result.op, "url": result.action.request.url},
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
    if not is_err and trace_op == "open":
        content_text = await append_sitemap_hints(
            str(task.browser.get("url") or trace_entry["url"]),
            content_text,
            task.latest_user_message() or "",
        )
    outcome.content = content_text


async def execute_domain_tool(
    task: AgentTask,
    rt: RunContext,
    tool: BaseTool,
    args: Dict[str, Any],
    tool_call_id: str,
    outcome: CallOutcome,
    *,
    approved: bool = False,
) -> AsyncGenerator[AgentStreamEvent, None]:
    """공유 ToolExecutor를 통해 도메인 도구를 실행하고 결과를 정규화한다."""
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

    call_exec_ctx = dict(rt.exec_context or {})
    call_academic_ctx: Dict[str, Any] = {}
    if str(getattr(tool, "category", "")).upper() == "INU_AI_KNOWLEDGE":
        call_academic_ctx = _extract_anonymized_academic_context(task)
        call_exec_ctx["inuchat_history"] = _extract_inuchat_history(task)
        call_exec_ctx["session_id"] = task.task_id

    async for event, summary, raw in execute_agent_domain_tool(
        tool=tool,
        tool_args=args,
        request=request,
        exec_context=call_exec_ctx,
        academic_context=call_academic_ctx,
    ):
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
            kind="client_action", tool_call_id=tool_call_id, tool_name=tool.name,
            payload={
                "action_id": dispatched.action_id, "category": tool.category,
                "is_browse": is_browse, "url": dispatched.request.url if is_browse else None,
            },
        )
        return

    text = "".join(summary_parts).strip()
    if not text and raw_last is not None:
        try:
            text = json.dumps(raw_last, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(raw_last)
    limit = FULL_LIST_RESULT_CHARS if tool.name in FULL_LIST_TOOLS else MAX_TOOL_RESULT_CHARS
    outcome.content = _truncate(_mask(text), limit) if text else json.dumps({"ok": True, "data": None}, ensure_ascii=False)


_PORTAL_BROWSER_FALLBACK_URLS: Dict[str, str] = {
    "PORTAL_GET_GRADUATION_PROGRESS": "https://erp.inu.ac.kr:8443/nx/#menu=M003440",
}


def _record_failed_action(
    task: AgentTask,
    action_id: str,
    tool_name: str,
    domain: str,
    error_code: str,
    stage: str,
) -> None:
    """개인정보 없이 실패한 액션 메타데이터를 turn_meta.failed_actions에 기록한다."""
    meta = task.turn_meta if isinstance(task.turn_meta, dict) else {}
    entries = list(meta.get("failed_actions") or [])
    if len(entries) < 10:
        entries.append(
            {
                "action_id": action_id,
                "tool": tool_name,
                "domain": domain,
                "error_code": error_code,
                "stage": stage,
            }
        )
    meta["failed_actions"] = entries
    task.turn_meta = meta


def _failure_fallback_hint(action_id: str, domain: str) -> str:
    """비인증 실패 시 포기 대신 브라우저 우회 또는 부분 결과 정리를 안내하는 힌트."""
    url = _PORTAL_BROWSER_FALLBACK_URLS.get(action_id.upper())
    if url:
        return (
            f"정형 조회가 실패했습니다. 바로 포기하지 말고 browser_open(\"{url}\")으로 "
            "해당 화면을 직접 열어 확인해 보세요. 이미 성공한 다른 조회 결과가 있다면 함께 정리해 답하세요."
        )
    if domain in ("PORTAL", "GRADE", "TIMETABLE"):
        return (
            "정형 조회가 실패했습니다. 통합정보시스템 화면으로 확인 가능한 항목이면 "
            'browser_open("https://erp.inu.ac.kr:8443/nx/")로 직접 확인을 시도하세요. '
            "이미 성공한 다른 조회 결과가 있다면 먼저 정리해 답하고, 실패한 항목만 따로 안내하세요."
        )
    return "이 조회가 실패했더라도 이미 성공한 다른 조회 결과가 있다면 먼저 정리해 답하고, 실패한 항목만 따로 안내하세요."


_KST = timezone(timedelta(hours=9))
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _epoch_to_kst_str(value: Any) -> str:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return ""
    if ts > 1_000_000_000:
        try:
            return datetime.fromtimestamp(ts, tz=_KST).strftime("%Y-%m-%d %H:%M KST")
        except (OverflowError, OSError, ValueError):
            return ""
    return ""


def _compact_action_data_for_llm(domain: str, data: Any) -> Any:
    """카드 합성 이후 LLM에 전달할 때만 LMS 이벤트의 비대한 메타데이터를 압축하고 내부 SSV/.do 경로를 제거한다."""
    if isinstance(data, dict):
        drop_keys = set()
        if "ssv" in data:
            drop_keys.add("ssv")
        if "rawSsv" in data:
            drop_keys.add("rawSsv")
        if is_internal_do_url(data.get("url")):
            drop_keys.add("url")
        if drop_keys:
            data = {k: v for k, v in data.items() if k not in drop_keys}
    if domain == "LMS" and isinstance(data, dict) and isinstance(data.get("events"), list):
        compact_events: List[Dict[str, Any]] = []
        for ev in data["events"]:
            if not isinstance(ev, dict):
                continue
            course_obj = ev.get("course") if isinstance(ev.get("course"), dict) else {}
            course_name = str(
                course_obj.get("fullname")
                or course_obj.get("fullnamedisplay")
                or ev.get("coursename")
                or ""
            ).strip()
            formatted_raw = html.unescape(str(ev.get("formattedtime") or ""))
            formatted_time = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", formatted_raw)).strip()
            due_kst = _epoch_to_kst_str(ev.get("timesort")) or _epoch_to_kst_str(ev.get("timestart"))
            compact_events.append({
                "name": str(ev.get("name") or ev.get("activityname") or "").strip(),
                "course": course_name,
                "modulename": str(ev.get("modulename") or "").strip(),
                "eventtype": str(ev.get("eventtype") or "").strip(),
                "due_kst": due_kst,
                "formatted_time": formatted_time,
                "overdue": bool(ev.get("overdue")),
                "activity_str": str(ev.get("activitystr") or "").strip(),
                "url": str(ev.get("url") or "").strip(),
            })
        out: Dict[str, Any] = {**{k: v for k, v in data.items() if k != "events"}, "events": compact_events}
        if not compact_events:
            out["empty"] = True
            out["note"] = "현재 마감 예정이거나 미제출로 잡힌 이러닝 과제·퀴즈 일정이 0건입니다."
        return out
    return data


def resolve_action_result(
    task: AgentTask,
    rt: RunContext,
    success: Optional[bool],
    data: Any,
    error_code: Optional[str],
    error_message: Optional[str],
) -> Tuple[List[AgentStreamEvent], str]:
    """단말기 액션 콜백 결과를 정규화·카드화해 (방출할 이벤트 목록, 대기 tool_call에 붙일 내용)을 반환한다."""
    pending = task.pending
    payload = pending.payload
    if payload.get("browser_op"):
        if rt.exec_context.get("agent_user_id") or task.task_id:
            task.browser["observer_id"] = str(rt.exec_context.get("agent_user_id") or task.task_id)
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
        return events, _truncate(content, BROWSER_RESULT_CHARS)

    action_id = str(payload.get("action_id") or "")
    is_browse = bool(payload.get("is_browse"))
    domain = "CAMPUS_BROWSE" if is_browse else _domain_for_action(action_id, payload.get("category") or "")
    query = task.latest_user_message()
    events = []

    if not success:
        code = str(error_code or "").upper()
        safe_err = sanitize_text(str(error_message or ""))[:300]
        logger.warning(
            f"[AGENT_ACTION_FAIL] task={task.task_id} action_id={action_id} "
            f"tool={pending.tool_name} domain={domain} error_code={code or 'UNKNOWN'} "
            f"error_message={safe_err}"
        )
        _record_failed_action(task, action_id, pending.tool_name, domain, code or "UNKNOWN", "client_action")
        result: Dict[str, Any] = {"success": False, "error_code": code or None, "error_message": error_message}
        if code in ("AUTH_REQUIRED", "NO_CREDENTIALS"):
            result["hint"] = "사용자 포털 계정 연동이 필요합니다. 연동 후 다시 요청하도록 짧게 안내하세요. 포털 메뉴 경로는 확인한 것이 아니면 쓰지 마세요."
            card = CardSynthesizer.synthesize_for_domain(domain="PORTAL", data="AUTH_REQUIRED", query=query, is_app=rt.is_app)
            if card:
                events.append(AgentStreamEvent(event_type="CARD", card=card))
        elif code == "USER_CANCELLED":
            result["hint"] = "사용자가 단말기에서 실행을 취소했습니다. 실행되지 않았습니다."
        else:
            result["hint"] = _failure_fallback_hint(action_id, domain)
        return events, json.dumps(result, ensure_ascii=False)

    if is_browse:
        return events, format_browse_snapshot(data if data is not None else {})

    normalized, parse_error = normalize_action_callback_data(domain, data or {}, action_id=action_id)
    if parse_error:
        data_keys = sorted(str(k) for k in data.keys())[:15] if isinstance(data, dict) else []
        logger.warning(
            f"[AGENT_ACTION_PARSE_FAIL] task={task.task_id} action_id={action_id} "
            f"tool={pending.tool_name} domain={domain} data_type={type(data).__name__} "
            f"keys={data_keys} parse_error={sanitize_text(str(parse_error))[:300]}"
        )
        _record_failed_action(task, action_id, pending.tool_name, domain, "PARSE_ERROR", "server_parse")
        return events, json.dumps(
            {
                "success": False,
                "error_code": "PARSE_ERROR",
                "error_message": parse_error,
                "hint": _failure_fallback_hint(action_id, domain),
            },
            ensure_ascii=False,
        )

    try:
        card = CardSynthesizer.synthesize_for_domain(
            domain=domain, tool_name=pending.tool_name, data=normalized, query=query, is_app=rt.is_app,
        )
        if card:
            events.append(AgentStreamEvent(event_type="CARD", card=card))
    except Exception as e:
        logger.warning(f"[AGENT_TASK] card synthesis failed for {domain}: {e}")
    limit = GRADE_RESULT_CHARS if domain == "GRADE" else MAX_TOOL_RESULT_CHARS
    llm_data = _compact_action_data_for_llm(domain, normalized)
    content = _truncate(_mask(json.dumps({"success": True, "data": llm_data}, ensure_ascii=False, default=str)), limit)
    return events, content
