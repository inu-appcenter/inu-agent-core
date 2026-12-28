"""
예약 작업 실행 엔진: 레시피의 도구 호출을 정해진 대로 다시 하고, 조건을 판정해 알림 내용을 만든다.

- 모델 없이 도구만 부른다. 모델은 llm_check 판정, 레시피가 깨졌을 때 다시 만들기에만 쓴다.
- 레시피가 깨지면(도구 오류, 결과 모양 변경) 허용된 공개 도구만 주고 에이전트를 한 번 돌려 새 레시피를 만든다.
- 연속 3번 실패하면 status=failed: 인팁 서버가 작업을 끄고 학생에게 알린다.
- 혼자 도는 실행이므로 변경 작업·승인·되묻기는 없다.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from app.agent.jobs.recipe import (
    JOB_SAFE_NAMED_TOOLS,
    JOB_SAFE_ROUTES,
    is_job_safe,
    resolve_tool,
    tool_route,
    MAX_STEPS,
    Recipe,
    RecipeError,
    RecipeStep,
    fill_placeholders,
    generalize_step,
    validate_recipe,
)
from app.agent.jobs.store import JobStateStore, job_state_store
from app.core.logging import logger

MAX_FAILURES = 3
MIN_RUN_GAP_SECONDS = 50 * 60  # 1시간 간격(인팁 스케줄러 오차를 감안해 조금 짧게)
MANUAL_RUN_GAP_SECONDS = 60    # "지금 실행해 보기"는 작업마다 60초에 1번
RECOMPILE_MAX_TURNS = 4
RECOMPILED_NOTE = "확인 방법을 바꿨어요."

Executor = Callable[..., Awaitable[str]]  # (도구 이름, 인자, route=[메서드, 경로] 또는 None)
Recompiler = Callable[[Recipe, Executor], Awaitable[Optional[Recipe]]]
Judge = Callable[[str, str], Awaitable[bool]]


class JobRunRequest(BaseModel):
    reminderId: int | str
    memberId: int | str | None = None
    recipe: Any
    runAt: Optional[str] = None
    manual: bool = False  # 학생이 "지금 실행해 보기"를 눌렀을 때: 1시간 간격 제한을 두지 않는다
    min_gap_seconds: Optional[int] = None


class JobRunResult(BaseModel):
    notify: bool = False
    title: str = ""
    body: str = ""
    route: Optional[str] = None
    status: str = "ok"  # ok | empty | error | failed | recompiled | skipped
    recipe: Optional[Dict[str, Any]] = None  # 다시 만든 레시피(인팁이 toolParamsJson을 갱신)
    detail: str = ""
    items: List[Dict[str, str]] = Field(default_factory=list)


class StepFailed(Exception):
    pass


# --------------------------------------------------------------------------- 도구 실행
async def default_executor(name: str, args: Dict[str, Any], route: Optional[List[str]] = None) -> str:
    if not is_job_safe(name, route):
        raise StepFailed(f"허용되지 않은 도구: {name}")
    if name == "search_notices":
        from app.agent.notice_search import search_notices
        return await search_notices(args)
    if name == "search_knowledge":
        from app.agent.knowledge_search import knowledge_search_enabled, search_knowledge
        if not knowledge_search_enabled():
            raise StepFailed("search_knowledge가 꺼져 있습니다")
        return await search_knowledge(args)
    from app.tools.registry import tool_registry
    if not tool_registry.list_tools():
        await tool_registry.initialize_all_tools()
    tool = resolve_tool(name, route)
    if tool is None:
        raise StepFailed(f"도구를 찾지 못했습니다: {name}")
    r = tool_route(tool)
    if name not in JOB_SAFE_NAMED_TOOLS and (r is None or r not in JOB_SAFE_ROUTES):
        raise StepFailed(f"허용되지 않은 도구: {tool.name}")
    raw = await tool.execute(dict(args), {})  # 학생 토큰 없이(공개 정보만)
    return raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)


def _parse(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.debug(f"[JobRunner] JSON parse fallback: {exc}")
        return None


def _error_of(raw: str) -> str:
    data = _parse(raw)
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])[:200]
    return ""


_LIST_KEYS = ("results", "items", "notices", "rooms", "data", "list", "posts", "content")


def extract_items(data: Any, depth: int = 0) -> Optional[List[Dict[str, Any]]]:
    """결과에서 항목 목록을 찾는다. 목록이 없으면 None(결과 모양이 바뀐 것으로 본다)."""
    if depth > 3:
        return None
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        for k in _LIST_KEYS:
            if k in data:
                got = extract_items(data[k], depth + 1)
                if got is not None:
                    return got
    return None


def _item_key(item: Dict[str, Any], key: str) -> str:
    for k in (key, "url", "link", "id", "title"):
        v = item.get(k)
        if v:
            return str(v)
    return json.dumps(item, sort_keys=True, ensure_ascii=False)[:300]


_TRUNC_TAIL = "\n…(이하 생략)"
_TITLE_URL_RE = re.compile(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"url"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _unescape(v: str) -> str:
    try:
        return json.loads(f'"{v}"')
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.debug(f"[JobRunner] String unescape fallback: {exc}")
        return v


def parse_tool_items(content: str) -> Optional[List[Dict[str, Any]]]:
    """대화에 남은 도구 결과에서 항목 목록을 찾는다. 길이 제한으로 잘린 JSON이면 title·url 쌍을 직접 읽는다."""
    text = str(content or "")
    if text.endswith(_TRUNC_TAIL):
        text = text[: -len(_TRUNC_TAIL)]
    try:
        return extract_items(json.loads(text))
    except (json.JSONDecodeError, TypeError, ValueError):
        # 길이 제한으로 잘린 JSON이면 정규식 폴백으로 title/url 쌍을 복구한다
        pairs = _TITLE_URL_RE.findall(text)
    if not pairs:
        return None
    return [{"title": _unescape(t), "url": _unescape(u)} for t, u in pairs]


def item_keys(items: List[Dict[str, Any]], key: str) -> List[str]:
    return [_item_key(it, key) for it in items]


def _item_view(item: Dict[str, Any], key: str) -> Dict[str, str]:
    title = str(item.get("title") or item.get("name") or item.get("subject") or "").strip()
    return {"title": title[:80], "url": str(item.get("url") or item.get("link") or ""), "key": _item_key(item, key)}


async def run_steps(recipe: Recipe, executor: Executor, today: Optional[date] = None) -> Tuple[List[str], List[Dict[str, Any]], bool]:
    """(도구 결과 원문들, 마지막 단계의 항목들, 항목 목록이 있었는지). 실패하면 StepFailed."""
    raws: List[str] = []
    items: Optional[List[Dict[str, Any]]] = None
    for step in recipe.steps:
        args = fill_placeholders(step.args, today)
        try:
            raw = await executor(step.tool, args, step.route)
        except StepFailed:
            raise
        except Exception as e:
            raise StepFailed(f"{step.tool} 실행 오류 ({type(e).__name__})") from e
        err = _error_of(raw)
        if err:
            raise StepFailed(f"{step.tool}: {err}")
        raws.append(raw)
        got = extract_items(_parse(raw))
        if got is not None:
            items = got
    return raws, items or [], items is not None


# --------------------------------------------------------------------------- 판정·요약
async def default_judge(question: str, evidence: str) -> bool:
    from app.llm.client import llm_client
    parts: List[str] = []
    async for tok in llm_client.stream_chat(
        messages=[
            {"role": "system", "content": "아래 자료를 보고 질문에 '예' 또는 '아니오' 한 단어로만 답하세요."},
            {"role": "user", "content": f"질문: {question}\n\n자료:\n{evidence[:6000]}"},
        ],
        max_tokens=8, temperature=0,
    ):
        parts.append(tok)
    text = "".join(parts).strip()
    return text.startswith("예") or text.lower().startswith("yes")


def _compose(recipe: Recipe, shown: List[Dict[str, str]], raws: List[str]) -> Tuple[str, str]:
    title = recipe.goal[:40]
    if shown:
        n = recipe.summary.max_items
        lines = [f"· {it['title'] or it['url'] or it['key']}" for it in shown[:n]]
        if len(shown) > n:
            lines.append(f"외 {len(shown) - n}건")
        return title, "\n".join(lines)
    text = raws[-1] if raws else ""
    data = _parse(text)
    if isinstance(data, dict):
        for k in ("summary", "answer", "text", "message"):
            if isinstance(data.get(k), str) and data[k].strip():
                return title, data[k].strip()[:300]
    return title, (text or "확인했어요.")[:300]


async def evaluate(recipe: Recipe, reminder_id: str, raws: List[str], items: List[Dict[str, Any]],
                   store: JobStateStore, judge: Judge) -> JobRunResult:
    cond = recipe.condition
    views = [_item_view(it, cond.key) for it in items]
    if cond.type == "new_items":
        if not await store.has_baseline(reminder_id):
            # 처음 실행(등록 때 기준선이 없던 작업): 지금 있는 글은 기준선으로만 남기고 알리지 않는다
            await store.seed_baseline(reminder_id, [v["key"] for v in views])
            return JobRunResult(notify=False, status="empty", detail="기준선 저장(첫 실행)")
        fresh = set(await store.filter_new(reminder_id, [v["key"] for v in views]))
        shown = [v for v in views if v["key"] in fresh]
        if not shown:
            return JobRunResult(notify=False, status="empty", detail="새 항목 없음")
    elif cond.type == "nonempty":
        shown = views
        if not shown:
            return JobRunResult(notify=False, status="empty", detail="결과 없음")
    elif cond.type == "llm_check":
        shown = views
        if not await judge(cond.question or recipe.goal, "\n\n".join(raws)):
            return JobRunResult(notify=False, status="empty", detail="조건 불충족")
    else:
        shown = views
    title, body = _compose(recipe, shown, raws)
    route = shown[0]["url"] if shown and shown[0]["url"] else None
    return JobRunResult(notify=True, title=title, body=body, route=route, status="ok",
                        items=[{"title": v["title"], "url": v["url"]} for v in shown[:recipe.summary.max_items]])


# --------------------------------------------------------------------------- 레시피 다시 만들기
def _tool_schemas() -> List[Dict[str, Any]]:
    from app.agent.knowledge_search import knowledge_search_enabled, search_knowledge_schema
    from app.agent.notice_search import search_notices_schema
    from app.tools.registry import tool_registry
    schemas = [search_notices_schema()]
    if knowledge_search_enabled():
        schemas.append(search_knowledge_schema())
    for t in tool_registry.list_tools():
        if t.name in ("search_notices", "search_knowledge"):
            continue
        if t.name in JOB_SAFE_NAMED_TOOLS or tool_route(t) in JOB_SAFE_ROUTES:
            schemas.append(t.get_schema())
    return schemas


async def default_recompiler(recipe: Recipe, executor: Executor) -> Optional[Recipe]:
    """승인·되묻기 없이, 공개 조회 도구만 주고 목표를 다시 이뤄 본다. 성공한 호출로 새 레시피를 만든다."""
    from app.llm.client import llm_client
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": (
            "당신은 인천대 학생을 위해 예약 작업을 혼자 실행하는 에이전트입니다. 사용자에게 묻지 말고 "
            "주어진 도구로 목표를 확인하세요. 변경 작업은 할 수 없습니다. 확인이 끝나면 한 줄로 결과를 말하세요.")},
        {"role": "user", "content": f"목표: {recipe.goal}\n예전 방법: {json.dumps([s.model_dump() for s in recipe.steps], ensure_ascii=False)[:1500]}"},
    ]
    tools = _tool_schemas()
    steps: List[RecipeStep] = []
    for _ in range(RECOMPILE_MAX_TURNS):
        res = await llm_client.chat_with_tools(messages=messages, tools=tools)
        calls = res.get("tool_calls") or []
        if not calls:
            break
        messages.append({"role": "assistant", "content": res.get("content") or None, "tool_calls": [
            {**tc, "function": {**(tc.get("function") or {}), "arguments": json.dumps(
                (tc.get("function") or {}).get("arguments") or {}, ensure_ascii=False)}} for tc in calls]})
        for tc in calls:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                args = _parse(args) or {}
            try:
                raw = await executor(name, args)
                ok = not _error_of(raw)
            except Exception as e:
                raw, ok = json.dumps({"error": str(e)}, ensure_ascii=False), False
            if ok and is_job_safe(name):
                steps.append(generalize_step(name, args))
            messages.append({"role": "tool", "tool_call_id": tc.get("id"), "name": name, "content": raw[:4000]})
    if not steps:
        return None
    try:
        return validate_recipe({**recipe.model_dump(), "steps": [s.model_dump() for s in steps[:MAX_STEPS]]})
    except RecipeError:
        return None


# --------------------------------------------------------------------------- 진입점
async def run_job(
    req: JobRunRequest,
    *,
    executor: Executor = default_executor,
    recompiler: Recompiler = default_recompiler,
    judge: Judge = default_judge,
    store: JobStateStore = job_state_store,
    today: Optional[date] = None,
    enforce_gap: bool = True,
) -> JobRunResult:
    started = time.time()
    rid = str(req.reminderId)
    result: JobRunResult
    try:
        recipe = validate_recipe(req.recipe)
    except RecipeError as e:
        # 허용 목록 밖 도구가 든 레시피는 실행하지 않는다(다시 만들어도 같은 일을 하게 되므로 바로 멈춘다)
        result = JobRunResult(status="failed", detail=str(e), notify=False)
        await _log(store, rid, result, started)
        return result

    gap_sec = MIN_RUN_GAP_SECONDS if req.min_gap_seconds is None else max(30, int(req.min_gap_seconds))
    if enforce_gap and (
        not await store.claim_run(f"{rid}:manual", MANUAL_RUN_GAP_SECONDS) if req.manual
        else not await store.claim_run(rid, gap_sec)
    ):
        result = JobRunResult(status="skipped", detail="실행 주기 내 이미 실행함")
        await _log(store, rid, result, started)
        return result

    new_recipe: Optional[Recipe] = None
    try:
        raws, items, had_list = await run_steps(recipe, executor, today)
        if recipe.condition.type in ("new_items", "nonempty") and not had_list:
            raise StepFailed("결과 모양이 바뀌었습니다(항목 목록 없음)")
    except StepFailed as e:
        logger.info(f"[JOB] reminder={rid} recipe broken: {e}")
        new_recipe = await _try_recompile(recipe, executor, recompiler) if recipe.fallback == "agent" else None
        if new_recipe is None:
            fails = await store.record_failure(rid)
            status = "failed" if fails >= MAX_FAILURES else "error"
            result = JobRunResult(status=status, detail=f"{e} (연속 실패 {fails}회)")
            await _log(store, rid, result, started)
            return result
        try:
            raws, items, _ = await run_steps(new_recipe, executor, today)
        except StepFailed as e2:
            fails = await store.record_failure(rid)
            result = JobRunResult(status="failed" if fails >= MAX_FAILURES else "error",
                                  detail=f"{e2} (연속 실패 {fails}회)")
            await _log(store, rid, result, started)
            return result
        recipe = new_recipe

    await store.reset_failures(rid)
    result = await evaluate(recipe, rid, raws, items, store, judge)
    if new_recipe is not None:
        result.recipe = new_recipe.model_dump()
        result.status = "recompiled"
        if result.notify:
            result.body = f"{result.body}\n({RECOMPILED_NOTE})"
    await _log(store, rid, result, started)
    return result


async def _try_recompile(recipe: Recipe, executor: Executor, recompiler: Recompiler) -> Optional[Recipe]:
    try:
        return await recompiler(recipe, executor)
    except Exception as e:
        logger.warning(f"[JOB] recompile failed: {type(e).__name__}: {e}")
        return None


async def _log(store: JobStateStore, rid: str, result: JobRunResult, started: float) -> None:
    await store.log_run({
        "ts": round(started, 3), "reminder_id": rid, "status": result.status,
        "ms": int((time.time() - started) * 1000), "notify": int(result.notify),
    })
