"""자율 브라우징 고속화 · SiteMenuMap · RouteMemory v2.1 · 영속화 · 복합 실패 가드 단위 테스트."""
from datetime import datetime
import json
import pytest

from app.agent.browser.controller import (
    BROWSER_BATCH,
    BrowserCapabilities,
    BrowserController,
    format_snapshot,
    mutation_reason,
)
from app.agent.dates import get_current_semester
from app.agent.persistence import wrap_stream_with_persistence
from app.agent.route_memory import is_trivial_followup, resolve_goal_question
from app.agent.site_map import SiteMenuMap, normalize_menu_url
from app.agent.state import AgentTask
from app.agent.turn_context import _turn_has_failed_mutation
from app.llm.schemas import AgentStreamEvent


def test_format_snapshot_does_not_annotate_select_options_and_shows_context():
    state = {
        "url": "https://lib.inu.ac.kr/library-services/smuf/rooms",
        "title": "스터디룸 예약",
        "text": "2026년 12월 29일 예약 현황입니다.",
        "elements": [
            {
                "ref": "e1",
                "kind": "select",
                "name": "날짜",
                "value": "12-29",
                "options": [
                    {"text": "12월 28일", "value": "12-28"},
                    {"text": "12월 29일", "value": "12-29"},
                ],
            },
            {
                "ref": "e2",
                "kind": "button",
                "name": "예약가능",
                "context": "205호 · 14:00",
            },
        ],
    }
    out = format_snapshot(state)
    body_part, elements_part = out.split("[조작 가능한 요소]", 1)
    # 본문은 날짜 주석이 붙을 수 있으나, 요소 영역의 <select> 보기 원문은 변조되면 안 된다.
    assert '보기: 12월 28일, 12월 29일' in elements_part
    assert '12월 29일(' not in elements_part
    assert '(문맥: 205호 · 14:00)' in elements_part
    assert '스터디룸 예약' in body_part


def test_mutation_reason_skips_entry_button_without_form_inputs():
    entry_state = {
        "url": "https://lib.inu.ac.kr/",
        "elements": [
            {"ref": "e1", "kind": "button", "name": "스터디룸 예약"},
            {"ref": "e2", "kind": "link", "name": "홈", "href": "https://lib.inu.ac.kr/"},
        ],
    }
    assert mutation_reason(entry_state, "browser_click", {"ref": "e1"}) is None

    form_state = {
        "url": "https://lib.inu.ac.kr/library-services/smuf/rooms",
        "elements": [
            {"ref": "e1", "kind": "select", "name": "날짜", "options": [{"text": "12월 29일", "value": "12-29"}]},
            {"ref": "e2", "kind": "button", "name": "예약하기"},
        ],
    }
    assert mutation_reason(form_state, "browser_click", {"ref": "e2"}) is not None


@pytest.mark.asyncio
async def test_browser_batch_truncates_before_mutation_and_emits_batch_op():
    state = {
        "backend": "client",
        "url": "https://lib.inu.ac.kr/library-services/smuf/rooms",
        "elements": [
            {"ref": "e1", "kind": "select", "name": "날짜", "options": [{"text": "12월 29일", "value": "12-29"}]},
            {"ref": "e2", "kind": "input", "name": "목적"},
            {"ref": "e3", "kind": "button", "name": "예약하기"},
        ],
    }
    ctrl = BrowserController(state, BrowserCapabilities(client_actions=True, browser_batch=True), "t_batch")
    res = await ctrl.run(
        BROWSER_BATCH,
        {
            "steps": [
                {"op": "select", "ref": "e1", "value": "12월 29일"},
                {"op": "type", "ref": "e2", "text": "팀 스터디", "submit": False},
                {"op": "click", "ref": "e3"},
            ]
        },
    )
    assert res.action is not None
    assert res.op == "batch"
    assert len(res.action.request.body["steps"]) == 2
    assert res.action.request.body["steps"][0]["op"] == "select"
    assert res.action.request.body["steps"][1]["op"] == "type"


@pytest.mark.asyncio
async def test_site_menu_map_normalizes_pii_verifies_k2_and_drops_404():
    sm = SiteMenuMap()
    sm._local_fallback.clear()
    sm.invalidate()

    assert normalize_menu_url("https://starinu.inu.ac.kr/bbs/123/456/artclView.do") is None
    assert normalize_menu_url("https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do?token=abc") is None
    assert (
        normalize_menu_url("https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do?foo=bar")
        == "https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do"
    )
    assert (
        normalize_menu_url("https://erp.inu.ac.kr:8443/nx/#menu=M003440&tab=1")
        == "https://erp.inu.ac.kr:8443/nx/#menu=M003440"
    )

    els = [
        {"nav": True, "name": "장학(유니)포인트 내역", "href": "https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do"},
        {"nav": True, "name": "202012345 님", "href": "https://starinu.inu.ac.kr/my/info.do"},
    ]
    await sm.ingest_snapshot_menus("https://starinu.inu.ac.kr/index.do", els, observer_seed="user_a")
    # K=1일 때는 아직 미검증이라 노출되지 않는다.
    assert await sm.lookup_menus(["starinu.inu.ac.kr"], query="유니포인트") == []

    await sm.ingest_snapshot_menus("https://starinu.inu.ac.kr/index.do", els, observer_seed="user_b")
    found = await sm.lookup_menus(["starinu.inu.ac.kr"], query="유니포인트")
    assert len(found) == 1
    assert found[0]["url"] == "https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do"

    await sm.record_url_failure("https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do")
    await sm.record_url_failure("https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do")
    assert await sm.lookup_menus(["starinu.inu.ac.kr"], query="유니포인트") == []


def test_route_memory_goal_resolution_and_dates():
    assert is_trivial_followup("응") is True
    assert is_trivial_followup("보여줘") is True
    assert is_trivial_followup("직접 조작을 마쳤어요. 이어서 해 주세요.") is True
    assert is_trivial_followup("내 STARinU 유니포인트 현황 알려줘") is False

    msgs = [
        {"role": "user", "content": "내 STARinU 유니포인트 현황 알려줘"},
        {"role": "assistant", "content": "메뉴를 찾아볼게요."},
        {"role": "user", "content": "응"},
        {"role": "user", "content": "다음엔 헤매지마"},
    ]
    assert resolve_goal_question(msgs) == "내 STARinU 유니포인트 현황 알려줘"

    assert "동계 계절학기" in get_current_semester(datetime(2026, 12, 28, 12, 0))
    assert "term=WINTER" in get_current_semester(datetime(2027, 1, 10, 12, 0))
    assert "하계 계절학기" in get_current_semester(datetime(2026, 7, 1, 12, 0))
    assert "term=SUMMER" in get_current_semester(datetime(2026, 6, 25, 12, 0))


def test_turn_has_failed_mutation_catches_mixed_search_and_failed_schedule():
    task = AgentTask(
        task_id="t_mix",
        client="WEB",
        messages=[
            {"role": "user", "content": "현장실습 공지 올라오면 알려줘"},
            {"role": "tool", "name": "search_notices", "content": json.dumps({"matches": [{"title": "채용"}]})},
            {"role": "tool", "name": "schedule_agent_job", "content": json.dumps({"ok": False, "error": "예약할 확인 방법이 없습니다"})},
        ],
    )
    assert _turn_has_failed_mutation(task) is True


@pytest.mark.asyncio
async def test_persistence_skips_empty_assistant_on_interrupt_and_dup_user_on_resume(monkeypatch):
    saved_rows = []

    async def fake_save(user_id, role, content, source_type="CHAT", cards=None, actions=None):
        saved_rows.append((role, content, bool(cards)))
        return len(saved_rows)

    monkeypatch.setattr("app.agent.persistence.is_db_enabled", lambda: True)
    monkeypatch.setattr("app.agent.persistence.save_agent_message", fake_save)

    async def paused_stream():
        yield AgentStreamEvent(event_type="TASK", task_id="t1", task_status="awaiting_action")
        yield AgentStreamEvent(event_type="DONE")

    async for _ in wrap_stream_with_persistence(paused_stream(), "u1", "내 이수학점 알려줘"):
        pass
    assert saved_rows == [("USER", "내 이수학점 알려줘", False)]

    async def resume_stream():
        yield AgentStreamEvent(event_type="TOKEN", content="총 이수학점은 120학점입니다.")
        yield AgentStreamEvent(event_type="TASK", task_id="t1", task_status="completed")
        yield AgentStreamEvent(event_type="DONE")

    async for _ in wrap_stream_with_persistence(
        resume_stream(), "u1", "", is_resume=True, resume_kind="client_action"
    ):
        pass
    assert saved_rows == [
        ("USER", "내 이수학점 알려줘", False),
        ("ASSISTANT", "총 이수학점은 120학점입니다.", False),
    ]
