import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.agent.jobs import recipe as recipe_mod
from app.agent.jobs.recipe import (
    Recipe,
    RecipeError,
    build_recipe,
    fill_placeholders,
    generalize_value,
    successful_calls,
    validate_recipe,
)
from app.agent.jobs.runner import JobRunRequest, extract_items, run_job
from app.agent.jobs.store import JobStateStore
from app.core.config import settings

TODAY = date(2026, 12, 14)  # 월요일


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = JobStateStore(file_path=tmp_path / "jobs.json")
    monkeypatch.setattr(s, "_redis_unavailable", True)
    return s


def notice_recipe(**cond):
    return {
        "goal": "장학 공지 중 새 글이 있으면 알려줘",
        "steps": [{"tool": "search_notices", "args": {"keywords": ["장학"], "boards": ["장학금"]}}],
        "condition": {"type": "new_items", "key": "url", **cond},
    }


def notices(*urls):
    return json.dumps({"results": [{"title": f"글 {u}", "url": f"https://inu.ac.kr/{u}"} for u in urls]},
                      ensure_ascii=False)


# --------------------------------------------------------------------------- 자리표시
def test_placeholders_roundtrip():
    args = {"since": "2026-12-13", "day": "20261214", "week": "2026-12-14", "q": "장학"}
    gen = generalize_value(args, TODAY)
    assert gen["since"] == "{{yesterday}}"
    assert gen["day"] == "{{today:compact}}"
    assert gen["q"] == "장학"
    later = date(2027, 1, 6)  # 수요일
    filled = fill_placeholders(gen, later)
    assert filled["since"] == "2027-01-05"
    assert filled["day"] == "20270106"
    assert fill_placeholders("{{this_week}}", later) == "2027-01-04"


def test_successful_calls_keeps_safe_ok_calls_only():
    turn = [
        {"role": "assistant", "tool_calls": [
            {"id": "a", "function": {"name": "search_notices", "arguments": json.dumps(
                {"keywords": ["장학"], "boards": ["장학금"], "include_closed": True})}},
            {"id": "b", "function": {"name": "action_portal_get_grade_report", "arguments": "{}"}},
            {"id": "c", "function": {"name": "api_getBusArrivals", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "name": "search_notices", "content": notices("1")},
        {"role": "tool", "tool_call_id": "b", "name": "action_portal_get_grade_report", "content": "{}"},
        {"role": "tool", "tool_call_id": "c", "name": "api_getBusArrivals", "content": '{"error": "timeout"}'},
    ]
    steps = successful_calls(turn)
    assert [s.tool for s in steps] == ["search_notices"]
    assert steps[0].args == {"keywords": ["장학"], "boards": ["장학금"]}  # notice:boards|keywords로 일반화


# --------------------------------------------------------------------------- 허용 목록
def test_unsafe_tool_rejected():
    bad = notice_recipe()
    bad["steps"].append({"tool": "action_portal_get_grade_report", "args": {}})
    with pytest.raises(RecipeError):
        validate_recipe(bad)
    with pytest.raises(RecipeError):
        build_recipe("x", [], "new_items")


@pytest.mark.asyncio
async def test_run_rejects_unsafe_recipe(store):
    bad = notice_recipe()
    bad["steps"][0]["tool"] = "action_lib_reserve_seat"
    called = []

    async def ex(name, args, route=None):
        called.append(name)
        return "{}"

    res = await run_job(JobRunRequest(reminderId=1, recipe=bad), executor=ex, store=store)
    assert res.status == "failed" and not res.notify and not called


# --------------------------------------------------------------------------- 중복 제거
@pytest.mark.asyncio
async def test_new_items_dedupe(store):
    async def ex(name, args, route=None):
        return notices("a", "b")

    req = JobRunRequest(reminderId=7, recipe=notice_recipe())
    await store.seed_baseline("7", [])
    first = await run_job(req, executor=ex, store=store, enforce_gap=False)
    second = await run_job(req, executor=ex, store=store, enforce_gap=False)
    assert first.notify and first.status == "ok" and "글 a" in first.body
    assert not second.notify and second.status == "empty"

    async def ex2(name, args, route=None):
        return notices("a", "b", "c")

    third = await run_job(req, executor=ex2, store=store, enforce_gap=False)
    assert third.notify and "글 c" in third.body and "글 a" not in third.body


@pytest.mark.asyncio
async def test_min_gap(store):
    async def ex(name, args, route=None):
        return notices("a")

    req = JobRunRequest(reminderId=8, recipe=notice_recipe())
    assert (await run_job(req, executor=ex, store=store)).status != "skipped"
    assert (await run_job(req, executor=ex, store=store)).status == "skipped"


# --------------------------------------------------------------------------- 실패·다시 만들기
@pytest.mark.asyncio
async def test_three_failures_then_failed(store):
    async def ex(name, args, route=None):
        return '{"error": "게시판 접속 실패"}'

    async def no_recompile(recipe, executor):
        return None

    req = JobRunRequest(reminderId=9, recipe=notice_recipe())
    statuses = [(await run_job(req, executor=ex, recompiler=no_recompile, store=store, enforce_gap=False)).status
                for _ in range(3)]
    assert statuses == ["error", "error", "failed"]


@pytest.mark.asyncio
async def test_success_resets_failures(store):
    async def bad(name, args, route=None):
        return '{"error": "x"}'

    async def good(name, args, route=None):
        return notices("z")

    async def none(recipe, executor):
        return None

    req = JobRunRequest(reminderId=10, recipe=notice_recipe())
    for _ in range(2):
        await run_job(req, executor=bad, recompiler=none, store=store, enforce_gap=False)
    await run_job(req, executor=good, recompiler=none, store=store, enforce_gap=False)
    res = await run_job(req, executor=bad, recompiler=none, store=store, enforce_gap=False)
    assert res.status == "error"


@pytest.mark.asyncio
async def test_broken_recipe_recompiled(store):
    async def ex(name, args, route=None):
        if name == "search_notices":
            return json.dumps({"message": "모양이 바뀜"})  # 항목 목록 없음
        return notices("n1")

    async def recompiler(recipe, executor):
        return Recipe.model_validate({**recipe.model_dump(),
                                      "steps": [{"tool": "api_getDepartmentNotices", "args": {},
                                                 "route": ["GET", "/api/notices/department"]}]})

    await store.seed_baseline("11", [])
    res = await run_job(JobRunRequest(reminderId=11, recipe=notice_recipe()), executor=ex,
                        recompiler=recompiler, store=store, enforce_gap=False)
    assert res.status == "recompiled" and res.notify
    assert res.recipe["steps"][0]["tool"] == "api_getDepartmentNotices"
    assert "확인 방법을 바꿨어요" in res.body


@pytest.mark.asyncio
async def test_llm_check_and_nonempty(store):
    async def ex(name, args, route=None):
        return json.dumps({"results": []})

    async def judge_yes(q, ev):
        return True

    r1 = await run_job(JobRunRequest(reminderId=12, recipe=notice_recipe(type="nonempty")),
                       executor=ex, store=store, enforce_gap=False)
    assert r1.status == "empty" and not r1.notify
    r2 = await run_job(JobRunRequest(reminderId=13, recipe=notice_recipe(type="llm_check", question="마감 임박?")),
                       executor=ex, store=store, judge=judge_yes, enforce_gap=False)
    assert r2.notify


def test_extract_items_shapes():
    assert extract_items({"data": {"content": [{"id": 1}]}}) == [{"id": 1}]
    assert extract_items({"message": "x"}) is None


# --------------------------------------------------------------------------- 내부 API 인증
def test_internal_api_secret(monkeypatch, store):
    from app.api.internal import jobs as jobs_api
    from app.main import app

    async def fake_run(req):
        from app.agent.jobs.runner import JobRunResult
        return JobRunResult(notify=True, title="t", body="b")

    monkeypatch.setattr(jobs_api, "run_job", fake_run)
    client = TestClient(app)
    body = {"reminderId": 1, "memberId": 2, "recipe": notice_recipe()}
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "")
    assert client.post("/internal/agent/jobs/run", json=body, headers={"X-Internal-Secret": "x"}).status_code == 401
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "s3cret")
    assert client.post("/internal/agent/jobs/run", json=body).status_code == 401
    assert client.post("/internal/agent/jobs/run", json=body, headers={"X-Internal-Secret": "nope"}).status_code == 401
    ok = client.post("/internal/agent/jobs/run", json=body, headers={"X-Internal-Secret": "s3cret"})
    assert ok.status_code == 200 and ok.json()["notify"] is True


# --------------------------------------------------------------------------- 예약 의도·승인 카드
def test_schedule_intent_regex():
    from app.tools.agent_job_tool import SCHEDULE_INTENT_RE
    assert SCHEDULE_INTENT_RE.search("매일 오전 8시에 장학 공지 새 글 있으면 알려줘")
    assert SCHEDULE_INTENT_RE.search("컴공 공지 새 글 올라오면 알려줘")
    assert not SCHEDULE_INTENT_RE.search("장학 공지 찾아줘")


def test_job_confirmation_card():
    from app.agent.runtime import AgentRuntime, CallOutcome
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    task = AgentTask(task_id="t1", client="WEB")
    task.messages = [
        {"role": "user", "content": "매일 8시에 장학 공지 중 나한테 해당되는 새 글 있으면 알려줘"},
        {"role": "assistant", "tool_calls": [{"id": "a", "function": {
            "name": "search_notices", "arguments": json.dumps({"keywords": ["장학"]})}}]},
        {"role": "tool", "tool_call_id": "a", "name": "search_notices", "content": notices("1", "2")},
    ]
    out = CallOutcome()
    AgentRuntime()._request_job_confirmation(task, out, "c1", ScheduleAgentJobTool(),
                                            {"goal": "장학 새 글 알림", "targetTime": "08:00"})
    assert out.pending is not None and out.pending.kind == "confirmation"
    payload = out.pending.payload
    assert payload["bound_tool"] == "schedule_agent_job" and payload["direct"]
    assert payload["bound_args"]["recipe"]["steps"][0]["tool"] == "search_notices"
    labels = [d["label"] for d in payload["confirmation"]["details"]]
    assert labels == ["일정", "확인할 것", "알림 조건", "지금 결과"]


def test_job_confirmation_needs_lookup_first():
    from app.agent.runtime import AgentRuntime, CallOutcome
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    task = AgentTask(task_id="t2", client="WEB")
    task.messages = [{"role": "user", "content": "매일 8시에 장학 공지 알려줘"}]
    out = CallOutcome()
    AgentRuntime()._request_job_confirmation(task, out, "c1", ScheduleAgentJobTool(), {"goal": "x", "targetTime": "08:00"})
    assert out.pending is None and "error" in json.loads(out.content)


# --------------------------------------------------------------------------- 작업 탭 API
def test_jobs_api_lists_only_agent_recipes(monkeypatch):
    from app.api.v1 import jobs as jobs_api
    from app.main import app

    calls = []

    async def fake_call(method, path, token, **kw):
        calls.append((method, path, token))
        return [
            {"id": 1, "title": "학식", "targetTool": "CAFETERIA", "toolParamsJson": "{}", "enabled": True},
            {"id": 2, "title": "장학", "targetTool": "AGENT_RECIPE", "enabled": True, "lastStatus": "SENT",
             "toolParamsJson": json.dumps(notice_recipe(), ensure_ascii=False), "targetTime": "08:00"},
        ]

    monkeypatch.setattr(jobs_api, "_call", fake_call)
    res = TestClient(app).get("/api/v1/agent/jobs", headers={"Authorization": "Bearer tok"})
    assert res.status_code == 200
    jobs = res.json()["jobs"]
    assert [j["id"] for j in jobs] == [2]
    assert jobs[0]["goal"] == "장학 공지 중 새 글이 있으면 알려줘" and jobs[0]["lastStatus"] == "SENT"
    assert calls[0][2] == "tok"


def test_jobs_api_requires_token():
    from app.main import app
    assert TestClient(app).get("/api/v1/agent/jobs").status_code == 401


# --------------------------------------------------------------------------- 첫 실행 기준선
@pytest.mark.asyncio
async def test_first_run_without_baseline_is_silent(store):
    async def ex(name, args, route=None):
        return notices("old1", "old2")

    req = JobRunRequest(reminderId=20, recipe=notice_recipe())
    first = await run_job(req, executor=ex, store=store, enforce_gap=False)
    assert not first.notify and first.status == "empty"

    async def ex2(name, args, route=None):
        return notices("old1", "old2", "new1")

    second = await run_job(req, executor=ex2, store=store, enforce_gap=False)
    assert second.notify and "글 new1" in second.body and "old1" not in second.body


@pytest.mark.asyncio
async def test_registration_seeds_preview_items(store, monkeypatch):
    from app.agent.jobs import store as store_mod
    from app.tools import agent_job_tool

    monkeypatch.setattr(store_mod, "job_state_store", store)
    recipe = validate_recipe(notice_recipe())
    await agent_job_tool._seed_seen({"id": 21}, recipe, ["https://inu.ac.kr/a"])

    async def ex(name, args, route=None):
        return notices("a", "b")

    res = await run_job(JobRunRequest(reminderId=21, recipe=notice_recipe()), executor=ex, store=store, enforce_gap=False)
    assert res.notify and "글 b" in res.body and "글 a" not in res.body


def test_confirmation_carries_seen_keys():
    from app.agent.runtime import AgentRuntime, CallOutcome
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    task = AgentTask(task_id="t3", client="WEB")
    task.messages = [
        {"role": "user", "content": "매일 8시에 장학 공지 중 나한테 해당되는 새 글 있으면 알려줘"},
        {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "search_notices", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "name": "search_notices", "content": notices("1", "2")},
    ]
    out = CallOutcome()
    AgentRuntime()._request_job_confirmation(task, out, "c1", ScheduleAgentJobTool(), {"goal": "x", "targetTime": "08:00"})
    assert out.pending.payload["bound_args"]["seen_keys"] == ["https://inu.ac.kr/1", "https://inu.ac.kr/2"]


# --------------------------------------------------------------------------- 수동 실행 간격·시간 초과
@pytest.mark.asyncio
async def test_manual_run_has_short_gap(store):
    async def ex(name, args, route=None):
        return notices("a")

    req = JobRunRequest(reminderId=30, recipe=notice_recipe(), manual=True)
    assert (await run_job(req, executor=ex, store=store)).status != "skipped"
    assert (await run_job(req, executor=ex, store=store)).status == "skipped"
    # 수동 실행은 정기 실행의 1시간 간격과 따로 센다
    sched = JobRunRequest(reminderId=30, recipe=notice_recipe())
    assert (await run_job(sched, executor=ex, store=store)).status != "skipped"


def test_internal_timeout_counts_as_failure(monkeypatch, store):
    import asyncio
    from app.api.internal import jobs as jobs_api
    from app.main import app

    async def slow(req):
        await asyncio.sleep(1)

    monkeypatch.setattr(jobs_api, "run_job", slow)
    monkeypatch.setattr(jobs_api, "RUN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(jobs_api, "job_state_store", store)
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "s3cret")
    client = TestClient(app)
    body = {"reminderId": 31, "recipe": notice_recipe()}
    statuses = [client.post("/internal/agent/jobs/run", json=body, headers={"X-Internal-Secret": "s3cret"}).json()["status"]
                for _ in range(3)]
    assert statuses == ["error", "error", "failed"]


# --------------------------------------------------------------------------- 허용 목록이 실제 도구와 맞는지
@pytest.mark.asyncio
async def test_named_safe_tools_exist(monkeypatch):
    from app.agent.jobs.recipe import JOB_SAFE_NAMED_TOOLS
    from app.tools.registry import ToolRegistry

    reg = ToolRegistry()

    async def no_network():
        return 0

    monkeypatch.setattr(reg, "sync_inu_portal_tools", no_network)
    await reg.initialize_all_tools()
    handled_by_executor = {"search_notices", "search_knowledge"}
    missing = [n for n in JOB_SAFE_NAMED_TOOLS - handled_by_executor
               if reg.get_tool(n) is None or reg.get_tool(n).name != n]
    assert missing == []


class _FakeApiTool:
    def __init__(self, name, method, path):
        self.name, self.method, self.path = name, method, path
        self.category = "API"

    async def execute(self, args, ctx):
        return notices("c1")


@pytest.mark.asyncio
async def test_route_allowlist_survives_rename(monkeypatch):
    from app.agent.jobs.runner import default_executor
    from app.tools.registry import tool_registry

    monkeypatch.setitem(tool_registry._tools, "api_getAllPost_9", _FakeApiTool("api_getAllPost_9", "GET", "/api/councilNotices"))
    monkeypatch.setitem(tool_registry._tools, "api_deletePost", _FakeApiTool("api_deletePost", "DELETE", "/api/councilNotices"))
    # 저장된 레시피의 옛 이름(api_getAllPost_3)이 없어도 같은 경로의 도구로 실행한다
    step = {"tool": "api_getAllPost_3", "args": {}, "route": ["GET", "/api/councilNotices"]}
    recipe = validate_recipe({**notice_recipe(), "steps": [step]})
    raw = await default_executor(recipe.steps[0].tool, {}, recipe.steps[0].route)
    assert "c1" in raw
    # 새로 만드는 레시피는 레지스트리 도구의 경로로 판정하고 경로를 함께 저장한다
    turn = [
        {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "api_getAllPost_9", "arguments": "{}"}},
                                             {"id": "b", "function": {"name": "api_deletePost", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "name": "api_getAllPost_9", "content": notices("x")},
        {"role": "tool", "tool_call_id": "b", "name": "api_deletePost", "content": "{}"},
    ]
    steps = successful_calls(turn)
    assert [(s.tool, s.route) for s in steps] == [("api_getAllPost_9", ["GET", "/api/councilNotices"])]
    with pytest.raises(RecipeError):
        validate_recipe({**notice_recipe(), "steps": [{"tool": "api_deletePost", "args": {}}]})
    with pytest.raises(RecipeError):
        validate_recipe({**notice_recipe(), "steps": [{"tool": "x", "args": {}, "route": ["DELETE", "/api/councilNotices"]}]})


# --------------------------------------------------------------------------- 승인 → 엔진 → 도구 실제 경로
@pytest.mark.asyncio
async def test_approved_job_reaches_tool_with_recipe(monkeypatch):
    from app.agent.runtime import AgentRuntime, CallOutcome, _truncate, build_run_context
    from app.agent.state import AgentTask
    from app.tools import agent_job_tool
    from app.tools.registry import tool_registry

    received = {}

    async def fake_execute(self, arguments, context):
        received.update(arguments)
        return {"ok": True}

    monkeypatch.setattr(agent_job_tool.ScheduleAgentJobTool, "execute", fake_execute)
    tool = agent_job_tool.ScheduleAgentJobTool()
    monkeypatch.setitem(tool_registry._tools, tool.name, tool)

    # 실제 런타임처럼 도구 결과는 잘려서 대화에 남는다
    many = json.dumps({"results": [{"title": f"장학 {i}", "url": f"https://inu.ac.kr/{i}", "body": "가" * 800}
                                   for i in range(15)]}, ensure_ascii=False)
    task = AgentTask(task_id="t_e2e", client="WEB")
    task.messages = [
        {"role": "user", "content": "매일 8시에 장학 공지 중 나한테 해당되는 새 글 있으면 알려줘"},
        {"role": "assistant", "tool_calls": [{"id": "a", "function": {
            "name": "search_notices", "arguments": json.dumps({"keywords": ["장학"]})}}]},
        {"role": "tool", "tool_call_id": "a", "name": "search_notices", "content": _truncate(many, 9000)},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "schedule_agent_job", "arguments": json.dumps({"goal": "장학 새 글", "targetTime": "08:00"})}}]},
    ]
    runtime = AgentRuntime()
    out = CallOutcome()
    runtime._request_job_confirmation(task, out, "c1", tool,
                                      {"goal": "장학 새 글", "targetTime": "08:00", "recipe": {"evil": 1}})
    payload = out.pending.payload
    assert any(d["label"] == "지금 결과" for d in payload["confirmation"]["details"])
    assert payload["bound_args"]["seen_keys"][:2] == ["https://inu.ac.kr/0", "https://inu.ac.kr/1"]
    task.pending = out.pending

    rt = build_run_context("WEB", {"accessToken": "tok"}, "승인")
    async for _ in runtime._apply_confirmation(task, rt, True):
        pass

    assert received.get("recipe", {}).get("steps", [{}])[0].get("tool") == "search_notices"
    assert received["recipe"]["goal"] == "장학 새 글"
    assert received.get("seen_keys", [])[:1] == ["https://inu.ac.kr/0"]


def test_parse_tool_items_truncated():
    from app.agent.jobs.runner import parse_tool_items
    from app.agent.runtime import _truncate

    raw = json.dumps({"results": [{"title": f"글 \"{i}\"", "url": f"https://x/{i}", "body": "나" * 900} for i in range(12)]},
                     ensure_ascii=False)
    items = parse_tool_items(_truncate(raw, 6000))
    assert items and items[0] == {"title": '글 "0"', "url": "https://x/0"}
    assert parse_tool_items(notices("a")) == [{"title": "글 a", "url": "https://inu.ac.kr/a"}]
    assert parse_tool_items("그냥 글") is None


# --------------------------------------------------------------------------- 키워드 알림 vs 예약 작업
SIMPLE = ["매일 오전 9시에 장학 공지 새 글 있으면 알려줘", "컴공 공지 새 글 올라오면 알려줘", "근로장학 공지 올라오면 알려줘"]
JOBS = ["매일 아침 8시에 학교 홈페이지 장학 페이지 바뀌면 알려줘",
        "매일 8시에 장학 공지 중 나한테 해당되는 것만 알려줘",
        "매주 월요일 9시에 이번 주 학사 일정 정리해서 알려줘",
        "매일 11시에 학식 메뉴에 돈까스 있으면 알려줘"]


def test_simple_notice_requests_detected():
    from app.tools.agent_job_tool import is_simple_notice_keyword_request
    assert all(is_simple_notice_keyword_request(m) for m in SIMPLE)
    assert not any(is_simple_notice_keyword_request(m) for m in JOBS)


def _confirm(message):
    from app.agent.runtime import AgentRuntime, CallOutcome
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    task = AgentTask(task_id="t_kw", client="WEB")
    task.messages = [
        {"role": "user", "content": message},
        {"role": "assistant", "tool_calls": [{"id": "a", "function": {
            "name": "search_notices", "arguments": json.dumps({"keywords": ["장학"], "boards": ["장학금"]})}}]},
        {"role": "tool", "tool_call_id": "a", "name": "search_notices", "content": notices("1")},
    ]
    out = CallOutcome()
    AgentRuntime()._request_job_confirmation(task, out, "c1", ScheduleAgentJobTool(), {"goal": message, "targetTime": "09:00"})
    return out


@pytest.mark.parametrize("message", SIMPLE)
def test_simple_notice_request_redirects_to_keyword_alert(message):
    out = _confirm(message)
    assert out.pending is None
    body = json.loads(out.content)
    assert "action_notice_keyword" in body["note"] and "즉시" in body["note"] and "장학" in body["note"]


@pytest.mark.parametrize("message", JOBS[:2])
def test_job_requests_still_get_confirmation(message):
    out = _confirm(message)
    assert out.pending is not None and out.pending.kind == "confirmation"


@pytest.mark.asyncio
async def test_tool_offer_follows_intent(monkeypatch):
    from app.agent.runtime import AgentRuntime, build_run_context
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool
    from app.tools.notification_tools import NoticeKeywordTool
    from app.tools.registry import tool_registry
    from app.orchestrator.retriever import tool_retriever

    monkeypatch.setitem(tool_registry._tools, "schedule_agent_job", ScheduleAgentJobTool())
    monkeypatch.setitem(tool_registry._tools, "action_notice_keyword", NoticeKeywordTool())

    async def no_retrieve(*a, **k):
        return []

    monkeypatch.setattr(tool_retriever, "retrieve", no_retrieve, raising=False)
    monkeypatch.setattr(tool_retriever, "is_indexed", True, raising=False)
    runtime = AgentRuntime()
    names = {}
    for msg in (SIMPLE[0], JOBS[1]):
        task = AgentTask(task_id="t_sel", client="WEB")
        task.messages = [{"role": "user", "content": msg}]
        tools = await runtime._select_tools(task, build_run_context("WEB", {}, msg))
        names[msg] = {t.name for t in tools}
    assert "action_notice_keyword" in names[SIMPLE[0]] and "schedule_agent_job" not in names[SIMPLE[0]]
    assert "schedule_agent_job" in names[JOBS[1]]


# --------------------------------------------------------------------------- 기존 알림 도구로 보내기
ROUTED = {
    "매일 오전 9시에 장학 공지 새 글 있으면 알려줘": "action_notice_keyword",
    "도서관 제1열람실 자리 나면 알려줘": "campus_seat_sniper_and_watch",
    "매일 8시에 스터디룸 비면 알려줘": "campus_seat_sniper_and_watch",
    "평일 11시 반에 학식 알려줘": "action_manage_reminder",
    "매일 아침 7시에 날씨 알려줘": "action_manage_reminder",
    "매일 아침 오늘 일정 정리해줘": "action_daily_brief",
}
STAYS_JOB = [
    "매일 아침 8시에 학교 홈페이지 장학 페이지 바뀌면 알려줘",
    "매일 8시에 장학 공지 중 나한테 해당되는 것만 알려줘",
    "매일 9시에 총학생회 공지 새 글 있으면 알려줘",
    "매일 11시에 학식 메뉴에 돈까스 있으면 알려줘",
]


@pytest.mark.parametrize("message,tool", list(ROUTED.items()))
def test_alert_tool_routing(message, tool):
    from app.tools.agent_job_tool import alert_tool_for
    assert alert_tool_for(message) == tool
    out = _confirm(message)
    assert out.pending is None and tool in json.loads(out.content)["error"]


@pytest.mark.parametrize("message", STAYS_JOB)
def test_requests_that_stay_scheduled_jobs(message):
    from app.tools.agent_job_tool import alert_tool_for
    assert alert_tool_for(message) is None
    out = _confirm(message)
    assert out.pending is not None and out.pending.kind == "confirmation"


@pytest.mark.asyncio
async def test_seat_and_fixed_info_do_not_offer_job_tool(monkeypatch):
    from app.agent.runtime import AgentRuntime, build_run_context
    from app.agent.state import AgentTask
    from app.orchestrator.retriever import tool_retriever
    from app.tools.agent_job_tool import ScheduleAgentJobTool
    from app.tools.registry import tool_registry

    class _T:
        def __init__(self, name):
            self.name, self.category, self.description = name, "X", ""

    monkeypatch.setitem(tool_registry._tools, "schedule_agent_job", ScheduleAgentJobTool())
    for n in set(ROUTED.values()):
        monkeypatch.setitem(tool_registry._tools, n, _T(n))

    async def no_retrieve(*a, **k):
        return []

    monkeypatch.setattr(tool_retriever, "retrieve", no_retrieve, raising=False)
    monkeypatch.setattr(tool_retriever, "is_indexed", True, raising=False)
    runtime = AgentRuntime()
    for msg, tool in ROUTED.items():
        task = AgentTask(task_id="t_r", client="WEB")
        task.messages = [{"role": "user", "content": msg}]
        names = {t.name for t in await runtime._select_tools(task, build_run_context("WEB", {}, msg))}
        assert "schedule_agent_job" not in names, msg
        assert tool in names, msg
