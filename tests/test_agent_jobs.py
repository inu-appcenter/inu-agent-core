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
            "name": "search_notices", "arguments": json.dumps({"keywords": ["장학"], "boards": ["생활원"]})}}]},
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
    assert labels == ["일정", "실행 위치", "확인할 것", "알림 조건", "지금 결과"]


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
def test_jobs_api_lists_native_agent_jobs(monkeypatch):
    import asyncio
    from app.core.config import settings
    from app.core.jwt_auth import issue_agent_jwt
    from app.db.base import close_db, get_sessionmaker, init_db
    from app.db.models import AgentJob, AgentUser
    from app.main import app

    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "jobs-api-test-secret-key-at-least-32-chars")
    asyncio.run(close_db())
    asyncio.run(init_db())

    async def _seed():
        sm = get_sessionmaker()
        async with sm() as session:
            user = AgentUser(identity_hash="hash-jobs-api-test", status="ACTIVE")
            session.add(user)
            await session.flush()
            session.add(AgentJob(
                user_id=user.id,
                title="장학",
                goal="장학 공지 중 새 글이 있으면 알려줘",
                recipe_json=notice_recipe(),
                target_time="08:00",
                repeat_type="EVERYDAY",
                enabled=True,
                last_status="SENT",
            ))
            await session.commit()
            return user.id

    try:
        uid = asyncio.run(_seed())
        token, _ = issue_agent_jwt(uid)
        res = TestClient(app).get("/api/v1/agent/jobs", headers={"X-Agent-Auth": f"Bearer {token}"})
        assert res.status_code == 200
        jobs = res.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["goal"] == "장학 공지 중 새 글이 있으면 알려줘"
        assert jobs[0]["lastStatus"] == "SENT"
    finally:
        asyncio.run(close_db())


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
    # 원격 MCP 공개 도구는 네트워크 동기화 시 등록되므로 로컬 검증에서 제외한다
    missing = [n for n in JOB_SAFE_NAMED_TOOLS - handled_by_executor
               if not n.startswith("api_") and (reg.get_tool(n) is None or reg.get_tool(n).name != n)]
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

    monkeypatch.setattr(
        tool_registry,
        "_tools",
        {
            "api_getAllPost_9": _FakeApiTool("api_getAllPost_9", "GET", "/api/councilNotices"),
            "api_deletePost": _FakeApiTool("api_deletePost", "DELETE", "/api/councilNotices"),
        },
    )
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
            "name": "search_notices", "arguments": json.dumps({"keywords": ["장학"], "boards": ["생활원"]})}}]},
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



# --------------------------------------------------------------------------- 기존 알림이 같은 일을 하면 그쪽으로(레시피 모양으로 판정)
class _RouteTool:
    def __init__(self, name, path):
        self.name, self.method, self.path, self.category, self.description = name, "GET", path, "API", ""


@pytest.fixture
def app_api_tools(monkeypatch):
    from app.tools.registry import tool_registry
    for name, path in [("api_getMenu", "/api/cafeterias"), ("api_getWeather", "/api/weathers"),
                       ("api_getScheduleByMonth", "/api/schedules"), ("api_getAllPost_3", "/api/councilNotices")]:
        monkeypatch.setitem(tool_registry._tools, name, _RouteTool(name, path))


def _confirm_calls(calls, args=None):
    """이번 턴에 calls[(도구, 인자)]를 성공적으로 부른 뒤 예약 작업을 요청했을 때의 결과."""
    from app.agent.runtime import AgentRuntime, CallOutcome
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    task = AgentTask(task_id="t_shape", client="WEB")
    task.messages = [{"role": "user", "content": "아무 말투"}]
    for i, (name, a) in enumerate(calls):
        task.messages.append({"role": "assistant", "tool_calls": [{"id": f"c{i}", "function": {"name": name, "arguments": json.dumps(a)}}]})
        task.messages.append({"role": "tool", "tool_call_id": f"c{i}", "name": name, "content": notices(str(i))})
    out = CallOutcome()
    AgentRuntime()._request_job_confirmation(task, out, "x", ScheduleAgentJobTool(),
                                            {"goal": "목표", "targetTime": "09:00", **(args or {})})
    return out


DIRECT_JOB_CASES = [
    ([("search_notices", {"keywords": ["장학"], "boards": ["장학금"]})], {}, "EVERYDAY"),
    ([("search_notices", {"keywords": ["수강신청"]})], {}, "EVERYDAY"),
    ([("library_reading_rooms_status", {})], {"condition": "nonempty"}, "INTERVAL"),
    ([("api_getMenu", {})], {"condition": "always"}, "EVERYDAY"),
    ([("api_getWeather", {})], {"condition": "always"}, "EVERYDAY"),
    ([("api_getScheduleByMonth", {})], {"condition": "always"}, "EVERYDAY"),
    ([("campus_web_fetch", {"url": "https://www.inu.ac.kr/x"})], {"condition": "llm_check", "conditionQuestion": "바뀌었나?"}, "EVERYDAY"),
    ([("search_notices", {"keywords": ["장학"]})], {"condition": "llm_check", "conditionQuestion": "나한테 해당되나?"}, "EVERYDAY"),
    ([("api_getAllPost_3", {})], {}, "EVERYDAY"),
    ([("search_notices", {"keywords": ["장학"]}), ("api_getScheduleByMonth", {})], {}, "EVERYDAY"),
]


@pytest.mark.parametrize("calls,args,expected_repeat", DIRECT_JOB_CASES)
def test_recipe_shape_creates_native_scheduled_job(app_api_tools, calls, args, expected_repeat):
    out = _confirm_calls(calls, args)
    assert out.pending is not None and out.pending.kind == "confirmation"
    bound = out.pending.payload["bound_args"]
    if expected_repeat == "INTERVAL":
        assert bound["repeatType"] == "INTERVAL"
        assert bound["intervalMinutes"] == 1
        assert bound["oneShot"] is True
        assert bound["recipe"]["steps"][0]["args"].get("only_available") is True


def test_device_job_confirmation_without_prior_lookup():
    from app.agent.runtime import AgentRuntime, CallOutcome
    from app.agent.state import AgentTask
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    task = AgentTask(task_id="t_dev", client="WEB")
    task.messages = [{"role": "user", "content": "성적 나오면 알려줘"}]
    out = CallOutcome()
    AgentRuntime()._request_job_confirmation(
        task, out, "c_dev", ScheduleAgentJobTool(),
        {"goal": "성적 공개 알림", "executionSide": "DEVICE", "deviceActionId": "PORTAL_GET_PROVISIONAL_GRADES"},
    )
    assert out.pending is not None and out.pending.kind == "confirmation"
    assert out.pending.payload["bound_args"]["recipe"]["execution_side"] == "DEVICE"


@pytest.mark.asyncio
async def test_schedule_intent_offers_native_job_tools(monkeypatch):
    from app.agent.runtime import AgentRuntime, build_run_context
    from app.agent.state import AgentTask
    from app.orchestrator.retriever import tool_retriever
    from app.tools.agent_job_tool import ScheduleAgentJobTool
    from app.tools.registry import tool_registry

    monkeypatch.setitem(tool_registry._tools, "schedule_agent_job", ScheduleAgentJobTool())
    monkeypatch.setitem(tool_registry._tools, "manage_agent_jobs", _RouteTool("manage_agent_jobs", "/x"))

    async def no_retrieve(*a, **k):
        return []

    monkeypatch.setattr(tool_retriever, "retrieve", no_retrieve, raising=False)
    monkeypatch.setattr(tool_retriever, "is_indexed", True, raising=False)
    msg = "매일 8시에 도서관 자리 있으면 알려줘"
    task = AgentTask(task_id="t_o", client="WEB")
    task.messages = [{"role": "user", "content": msg}]
    names = {t.name for t in await AgentRuntime()._select_tools(task, build_run_context("WEB", {}, msg))}
    assert {"schedule_agent_job", "manage_agent_jobs"} <= names


@pytest.mark.asyncio
async def test_seat_watch_min_gap_seconds_allows_one_minute_runs(store):
    async def ex(name, args, route=None):
        return json.dumps({"rooms": [{"id": 107, "name": "힐링존", "title": "힐링존 (잔여 2/40석)", "url": "https://lib.inu.ac.kr"}]}, ensure_ascii=False)

    seat_recipe = {
        "goal": "힐링존 빈자리 알림",
        "steps": [{"tool": "library_reading_rooms_status", "args": {"room_name": "힐링존", "only_available": True}}],
        "condition": {"type": "nonempty", "key": "id"},
    }
    r1 = await run_job(JobRunRequest(reminderId=99, recipe=seat_recipe, min_gap_seconds=40), executor=ex, store=store)
    assert r1.notify is True and r1.status == "ok"
    assert r1.title == "힐링존에 자리가 생겼어요"
    r2 = await run_job(JobRunRequest(reminderId=99, recipe=seat_recipe, min_gap_seconds=40), executor=ex, store=store)
    assert r2.status == "skipped"


@pytest.mark.asyncio
async def test_compose_natural_notification_phrasing(store):
    from app.agent.jobs.runner import humanize_goal_to_notification_title

    # 1) 단일 열람실 빈자리
    async def ex_one_room(name, args, route=None):
        return json.dumps({
            "rooms": [{
                "id": 107,
                "name": "힐링존",
                "title": "힐링존 (잔여 3/13석)",
                "url": "https://lib.inu.ac.kr",
                "available_seats": 3,
                "total_seats": 13,
            }]
        }, ensure_ascii=False)

    seat_recipe = {
        "goal": "학산도서관 힐링존(ID: 107)에 빈자리가 생기면 알려줘",
        "steps": [{"tool": "library_reading_rooms_status", "args": {"room_name": "힐링존", "only_available": True}}],
        "condition": {"type": "nonempty", "key": "id"},
    }
    res_one = await run_job(JobRunRequest(reminderId=101, recipe=seat_recipe), executor=ex_one_room, store=store, enforce_gap=False)
    assert res_one.title == "힐링존에 자리가 생겼어요"
    assert "3석 남아 있어요 (전체 13석)" in res_one.body
    assert "ID:" not in res_one.title and "ID:" not in res_one.body

    # 2) 여러 열람실 빈자리
    async def ex_multi_rooms(name, args, route=None):
        return json.dumps({
            "rooms": [
                {"id": 1, "name": "제1열람실", "available_seats": 12, "total_seats": 246, "url": "https://lib.inu.ac.kr"},
                {"id": 2, "name": "힐링존", "available_seats": 2, "total_seats": 13, "url": "https://lib.inu.ac.kr"},
            ]
        }, ensure_ascii=False)

    res_multi = await run_job(JobRunRequest(reminderId=102, recipe=seat_recipe), executor=ex_multi_rooms, store=store, enforce_gap=False)
    assert res_multi.title == "제1열람실 외 1곳에 자리가 생겼어요"
    assert "제1열람실 (12/246석 남음)" in res_multi.body
    assert "힐링존 (2/13석 남음)" in res_multi.body

    # 3) 공지 새 글
    async def ex_notice(name, args, route=None):
        return notices("n1")

    n_recipe = {
        "goal": "장학 게시판에 해외연수 새 공지 올라오면 알려줘",
        "steps": [{"tool": "search_notices", "args": {"keywords": ["해외연수"], "boards": ["장학금"]}}],
        "condition": {"type": "new_items", "key": "url"},
    }
    await store.seed_baseline("103", [])
    res_notice = await run_job(JobRunRequest(reminderId=103, recipe=n_recipe), executor=ex_notice, store=store, enforce_gap=False)
    assert res_notice.title == "'해외연수' 새 공지가 올라왔어요"

    # 4) 학식 정기 루틴
    async def ex_cafeteria(name, args, route=None):
        return json.dumps({"summary": "제육덮밥 5,000원"}, ensure_ascii=False)

    c_recipe = {
        "goal": "평일 오전 11시 20분마다 오늘 학식 메뉴 알림 보내줘",
        "steps": [{"tool": "api_cafeteria", "args": {}}],
        "condition": {"type": "always"},
    }
    res_cafe = await run_job(JobRunRequest(reminderId=104, recipe=c_recipe), executor=ex_cafeteria, store=store, enforce_gap=False)
    assert res_cafe.title == "오늘 학식 메뉴 알려드려요"

    # 5) fallback 휴머나이즈: (ID: 107) 제거
    humanized = humanize_goal_to_notification_title("학산도서관 힐링존(ID: 107)에 빈자리가 생기면 알려줘")
    assert "ID:" not in humanized
    assert "힐링존" in humanized and "자리가 생겼어요" in humanized


def test_fast_seat_watch_forces_one_shot_unless_continuous():
    from app.agent.confirmation import build_job_confirmation
    from app.agent.state import AgentTask
    from app.agent.turn_context import CallOutcome
    from app.tools.agent_job_tool import ScheduleAgentJobTool

    def _run_confirm(goal: str, extra_args: dict):
        task = AgentTask(task_id="t_seat", client="WEB")
        task.messages = [
            {"role": "user", "content": goal},
            {
                "role": "assistant",
                "tool_calls": [{
                    "id": "call_1",
                    "function": {
                        "name": "library_reading_rooms_status",
                        "arguments": json.dumps({"room_name": "힐링존", "only_available": True}, ensure_ascii=False),
                    },
                }],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "library_reading_rooms_status",
                "content": json.dumps({"rooms": [{"id": 107, "name": "힐링존", "title": "힐링존 (잔여 0/13석)"}]}, ensure_ascii=False),
            },
        ]
        out = CallOutcome()
        build_job_confirmation(task, out, "call_2", ScheduleAgentJobTool(), {"goal": goal, "condition": "nonempty", **extra_args})
        return out

    # LLM이 repeatType="INTERVAL"과 oneShot=False를 명시해도 기본 1회 종료
    out_once = _run_confirm("힐링존 빈자리 나면 바로 푸시로 알려줘.", {"repeatType": "INTERVAL", "intervalMinutes": 1, "oneShot": False})
    assert out_once.pending is not None
    assert out_once.pending.payload["bound_args"]["oneShot"] is True
    details = out_once.pending.payload["confirmation"]["details"]
    assert any(d["label"] == "일정" and "1회 알림 후 자동 종료" in d["value"] for d in details)

    # 사용자가 명시적으로 "계속"을 요청하면 반복 유지
    out_cont = _run_confirm("힐링존 빈자리 나면 계속 알려줘.", {"repeatType": "INTERVAL", "intervalMinutes": 1, "oneShot": False})
    assert out_cont.pending is not None
    assert out_cont.pending.payload["bound_args"]["oneShot"] is False


def test_device_jobs_returns_empty_title_and_humanizes_report_fallback(monkeypatch):
    import inspect
    from app.api.v1 import jobs as jobs_api

    src_list = inspect.getsource(jobs_api.list_device_jobs)
    assert '"title": ""' in src_list
    src_report = inspect.getsource(jobs_api.report_device_job)
    assert "humanize_goal_to_notification_title" in src_report


def test_lms_skill_uses_new_lms_domain():
    from app.agent.skills import get_guide_body

    body = get_guide_body("lms")
    assert body is not None
    assert "https://lms.inu.ac.kr" in body
    assert 'browser_open("https://cyber.inu.ac.kr"' not in body
    assert "구 사이트이므로 접속하거나 안내하지 마세요" in body
