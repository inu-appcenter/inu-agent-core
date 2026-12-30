"""Tests for issue #257 architectural fixes (retry, PII, nav guard, output guard, ambient hints, tool gating)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agent.browser.controller import mutation_reason
from app.agent.loop_step import _build_ambient_site_hint
from app.agent.output_guard import _TokenSanitizer, sanitize_user_facing_text
from app.agent.skills import match_skill_excerpts
from app.agent.state import AgentTask
from app.agent.tool_execution import _compact_action_data_for_llm, append_sitemap_hints
from app.agent.tool_selector import select_tools_for_turn
from app.agent.turn_context import RunContext
from app.core.anonymizer import sanitize_text
from app.core.ssv_parser import normalize_action_callback_data
from app.llm.client import LLMClient
from app.orchestrator.cards.search import build_inuchat_citation_card, build_unified_search_card
from app.tools.campus_site_directory import CampusSiteDirectoryTool


class _FakeStreamResp:
    def __init__(self, status_code: int, lines=None, body: bytes = b"bad gateway"):
        self.status_code = status_code
        self._lines = list(lines or [])
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aread(self):
        return self._body

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln


@pytest.mark.asyncio
async def test_stream_chat_with_tools_retries_502_with_backoff_without_prompt_react_fallback():
    client = LLMClient()
    client._base_url = "https://mock-llm.local/v1"
    responses = [
        _FakeStreamResp(502, body=b"origin_bad_gateway"),
        _FakeStreamResp(
            200,
            lines=[
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                "data: [DONE]",
            ],
        ),
    ]
    call_count = 0

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            nonlocal call_count
            resp = responses[call_count]
            call_count += 1
            return resp

    sleep_mock = AsyncMock()
    with (
        patch("app.llm.client.httpx.AsyncClient", _FakeClient),
        patch("app.llm.client.asyncio.sleep", sleep_mock),
        patch.object(client, "_stream_prompt_based_tool_calling", new=AsyncMock()) as react_mock,
    ):
        events = [
            ev
            async for ev in client.stream_chat_with_tools(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
            )
        ]

    assert call_count == 2
    assert sleep_mock.await_count == 1
    assert react_mock.call_count == 0
    assert any(k == "done" and v["content"] == "ok" for k, v in events)


@pytest.mark.asyncio
async def test_stream_chat_with_tools_exhausted_502_raises_without_react_cascade():
    client = LLMClient()
    client._base_url = "https://mock-llm.local/v1"

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeStreamResp(502, body=b"origin_bad_gateway")

    with (
        patch("app.llm.client.httpx.AsyncClient", _FakeClient),
        patch("app.llm.client.asyncio.sleep", AsyncMock()) as sleep_mock,
        patch.object(client, "_stream_prompt_based_tool_calling", new=AsyncMock()) as react_mock,
    ):
        with pytest.raises(RuntimeError, match="502"):
            async for _ in client.stream_chat_with_tools(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
            ):
                pass

    assert sleep_mock.await_count == 3
    assert react_mock.call_count == 0


@pytest.mark.asyncio
async def test_stream_chat_with_tools_400_falls_back_to_prompt_react():
    client = LLMClient()
    client._base_url = "https://mock-llm.local/v1"

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeStreamResp(400, body=b"tools unsupported")

    async def _fake_react(**kwargs):
        yield ("done", {"content": "react-ok", "thought": "", "tool_calls": [], "raw_message": {}})

    with (
        patch("app.llm.client.httpx.AsyncClient", _FakeClient),
        patch("app.llm.client.asyncio.sleep", AsyncMock()) as sleep_mock,
        patch.object(client, "_stream_prompt_based_tool_calling", side_effect=_fake_react),
    ):
        events = [
            ev
            async for ev in client.stream_chat_with_tools(
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
            )
        ]

    assert sleep_mock.await_count == 0
    assert any(k == "done" and v["content"] == "react-ok" for k, v in events)


def test_anonymizer_masks_starinu_bracketed_welcome_and_label_names():
    import time

    raw = (
        "[ 홍길동(202012345) ]님 환영합니다\n"
        "성명(학번) | 홍길동(202012345) | 소속 | 컴퓨터공학부\n"
        "성명: 홍길동\n"
        "성명\t전공\t연락처\n"
        "공지사항(202600001)을 확인하세요.\n"
        "학부모님 안녕하세요.\n"
        "지도교수: 박문주 교수님"
    )
    cleaned = sanitize_text(raw, preserve_campus_email=True)
    assert "홍길동" not in cleaned
    assert "202012345" not in cleaned
    assert "[사용자]님" in cleaned
    assert "[사용자](2020학번)" in cleaned
    assert "전공" in cleaned
    assert "공지사항" in cleaned
    assert "학부모님 안녕하세요" in cleaned
    assert "컴퓨터공학부" in cleaned
    assert "박문주 교수님" in cleaned

    t0 = time.monotonic()
    sanitize_text(f"성명{' ' * 2000}전공\n[ 가나다{' ' * 15000}")
    assert time.monotonic() - t0 < 1.0


def test_mutation_reason_ignores_search_filter_inputs_on_entry_menu():
    overview_state = {
        "url": "https://starinu.inu.ac.kr/cnsl/index.do",
        "elements": [
            {"ref": "e1", "kind": "input", "name": "검색어", "field": "searchKeyword", "nav": False},
            {"ref": "e2", "kind": "select", "name": "검색구분", "field": "searchCondition", "formMethod": "GET", "nav": False},
            {"ref": "e3", "kind": "button", "name": "상담신청", "context": "진로취업상담", "submit": False, "nav": False},
        ],
        "forms": [],
        "dialogs": [],
    }
    assert mutation_reason(overview_state, "browser_click", {"ref": "e3"}) is None

    form_state = {
        "url": "https://starinu.inu.ac.kr/cnsl/apply.do",
        "elements": [
            {"ref": "e1", "kind": "textarea", "name": "상담내용", "field": "content", "nav": False},
            {"ref": "e2", "kind": "button", "name": "상담신청", "submit": True, "formMethod": "POST", "nav": False},
        ],
        "forms": [],
        "dialogs": [],
    }
    assert mutation_reason(form_state, "browser_click", {"ref": "e2"}) is not None


def test_output_guard_strips_kb_tags_empty_parens_menu_codes_and_unlinks_forbidden_domains():
    raw = (
        "규정 확인 [K1, K4] 및 (`[e12]`) 안내입니다.\n"
        "포털 메뉴(또는 메뉴 번호 M003351로 바로 이동 가능합니다.)\n"
        "수강신청 사이트([sugang.inu.ac.kr](https://sugang.inu.ac.kr))와 "
        "구 LMS([cyber.inu.ac.kr](https://cyber.inu.ac.kr/login))는 돕지 않으며 "
        "통합정보시스템(<https://erp.inu.ac.kr:8443/nx/>)에서 확인하세요."
    )
    cleaned = sanitize_user_facing_text(raw)
    assert "[K1, K4]" not in cleaned
    assert "[e12]" not in cleaned
    assert "(``)" not in cleaned
    assert "M003351" not in cleaned
    assert "https://sugang.inu.ac.kr" not in cleaned
    assert "https://cyber.inu.ac.kr" not in cleaned
    assert "sugang.inu.ac.kr" in cleaned
    assert "cyber.inu.ac.kr" in cleaned
    assert "<https://erp.inu.ac.kr:8443/nx/>" not in cleaned
    assert "https://erp.inu.ac.kr:8443/nx/" in cleaned

    # Streaming sanitizer handles split chunks
    san = _TokenSanitizer()
    chunks = ["확인 [K1", ", K4] (`", "[e12]", "`) ", "[sugang.inu.ac.kr](", "https://sugang.inu.ac.kr)", " 끝"]
    out = "".join(san.feed(c) for c in chunks) + san.flush()
    assert "[K1" not in out
    assert "[e12]" not in out
    assert "https://sugang.inu.ac.kr" not in out
    assert "sugang.inu.ac.kr" in out


def test_search_cards_strip_mark_highlight_tags():
    unified = build_unified_search_card({
        "query": "스포츠과학부",
        "totalCount": 1,
        "departmentNotices": {
            "items": [
                {
                    "title": "2024 <mark>스포츠과학부</mark> 특강 &amp; 안내",
                    "department": "<mark>SPORTS</mark>_SCIENCE",
                    "createDate": "2026-09-02",
                }
            ]
        },
    })
    assert unified is not None
    assert "<mark>" not in unified.items[0].title
    assert "</mark>" not in unified.items[0].title
    assert "& 안내" in unified.items[0].title
    assert "<mark>" not in (unified.items[0].subtitle or "")

    cit = build_inuchat_citation_card({
        "citations": [{"title": "<mark>학칙</mark> 제1조", "url": "https://www.inu.ac.kr", "type": "LAW"}]
    })
    assert cit is not None
    assert "<mark>" not in cit.items[0].title


@pytest.mark.asyncio
async def test_select_tools_gates_schedule_job_and_includes_manage_jobs_after_decline():
    fake_schedule = SimpleNamespace(name="schedule_agent_job", category="AGENT_SELF", description="schedule")
    fake_manage = SimpleNamespace(name="manage_agent_jobs", category="AGENT_SELF", description="manage")
    fake_lms = SimpleNamespace(name="action_lms_get_upcoming_assignments", category="LMS", description="lms")

    class _FakeRetriever:
        is_indexed = True

        async def retrieve(self, **kwargs):
            return [fake_lms, fake_schedule]

    tool_map = {
        "schedule_agent_job": fake_schedule,
        "manage_agent_jobs": fake_manage,
        "action_lms_get_upcoming_assignments": fake_lms,
    }
    rt = RunContext(client="WEB", client_context={}, exec_context={}, has_action_runner=True, is_app=False)

    task_view = AgentTask(task_id="t1", messages=[{"role": "user", "content": "제출 안 된 과제랑 퀴즈만 먼저 보여줘"}])
    with patch("app.agent.tool_selector.tool_registry.get_tool", side_effect=lambda n: tool_map.get(n)):
        with patch("app.agent.tool_selector.tool_registry.list_tools", return_value=list(tool_map.values())):
            selected = await select_tools_for_turn(task_view, rt, retriever=_FakeRetriever())
    assert "schedule_agent_job" not in [t.name for t in selected]

    task_declined = AgentTask(
        task_id="t2",
        declined_turn=1,
        messages=[
            {"role": "user", "content": "매주 월요일 아침 9시에 학사 공지 알려줘"},
            {"role": "user", "content": "취소했는데 그럼 등록 안 된 거지?"},
        ],
    )
    with patch("app.agent.tool_selector.tool_registry.get_tool", side_effect=lambda n: tool_map.get(n)):
        with patch("app.agent.tool_selector.tool_registry.list_tools", return_value=list(tool_map.values())):
            selected2 = await select_tools_for_turn(task_declined, rt, retriever=_FakeRetriever())
    assert "manage_agent_jobs" in [t.name for t in selected2]


def test_dynamic_site_directory_and_skill_excerpt_matching():
    matches = CampusSiteDirectoryTool.match_related_sites("연구실 안전교육 이수 어디서 해?")
    assert any("safetylabs.inu.ac.kr" in m["base_url"] for m in matches)

    excerpts = match_skill_excerpts("졸업유예 취소 신청 메뉴")
    assert any(e["site_id"] == "portal" for e in excerpts)

    task = AgentTask(task_id="t3", messages=[{"role": "user", "content": "시설 고장 신고 화면 열어줘"}])
    hint = _build_ambient_site_hint(task)
    assert "portal" in hint or "시설유지보수고장신고" in hint


@pytest.mark.asyncio
async def test_select_tools_includes_sibling_fast_tools_for_pinned_site():
    fake_status = SimpleNamespace(name="library_reading_rooms_status", category="LIBRARY", description="status")
    fake_seats = SimpleNamespace(name="action_lib_get_room_seats", category="LIBRARY", description="seats")
    fake_reserve = SimpleNamespace(name="action_lib_reserve_seat", category="LIBRARY", description="reserve")

    class _EmptyRetriever:
        is_indexed = True

        async def retrieve(self, **kwargs):
            return []

    tool_map = {
        "library_reading_rooms_status": fake_status,
        "action_lib_get_room_seats": fake_seats,
        "action_lib_reserve_seat": fake_reserve,
    }
    rt = RunContext(client="WEB", client_context={}, exec_context={}, has_action_runner=True, is_app=False)
    task = AgentTask(
        task_id="t_lib",
        pinned_tools=["library_reading_rooms_status"],
        messages=[
            {"role": "user", "content": "자리 하나만 잡아줘"},
            {"role": "user", "content": "아무 데나 콘센트 있는 쪽으로"},
        ],
    )
    with patch("app.agent.tool_selector.tool_registry.get_tool", side_effect=lambda n: tool_map.get(n)):
        with patch("app.agent.tool_selector.tool_registry.list_tools", return_value=list(tool_map.values())):
            selected = await select_tools_for_turn(task, rt, retriever=_EmptyRetriever())
    names = [t.name for t in selected]
    assert "action_lib_get_room_seats" in names
    assert "action_lib_reserve_seat" in names


def test_ssv_seasonal_empty_hint_and_lms_empty_hint():
    ssv = "SSV:utf-8\x1eErrorCode:int=0\x1eDataset:DS_OUT\x1e"
    norm, err = normalize_action_callback_data(
        "GRADE",
        {"ssv": ssv, "actionId": "PORTAL_GET_PROVISIONAL_GRADES"},
        action_id="PORTAL_GET_PROVISIONAL_GRADES",
    )
    assert err is None
    assert "tmGbn='20'" in norm["note"]

    lms = _compact_action_data_for_llm("LMS", {"events": []})
    assert lms["empty"] is True
    assert "0건" in lms["note"]


@pytest.mark.asyncio
async def test_append_sitemap_hints_merges_campus_site_entry_urls():
    with patch("app.agent.site_map.site_menu_map.lookup_menus", new=AsyncMock(return_value=[])):
        out = await append_sitemap_hints(
            "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
            "URL: https://starinu.inu.ac.kr/index.do\n[본문]\nSTARinU 메인",
            "유니포인트 마일리지 내역",
        )
    assert "eflnMlgDtls" in out
