import pytest

from app.agent.browser.controller import BrowserCapabilities, BrowserController
from app.agent.playbook import (
    NavigationPlaybook,
    PlaybookStep,
    PlaybookStore,
    extract_playbook_from_task,
    format_playbook_hints,
)
from app.agent.state import AgentTask
from app.core.config import settings


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_BACKEND", "mock")
    store = PlaybookStore(file_path=tmp_path / "playbooks.json")
    store._redis_unavailable = True
    return store


def test_extract_playbook_masks_pii_and_excludes_input_values():
    task = AgentTask(status="completed")
    task.messages = [
        {"role": "user", "content": "202012345 학번인데 출석인정 신청 화면 열어줘 연락처 010-1234-5678"},
        {"role": "assistant", "content": "출석인정 신청 화면을 확인했습니다."},
    ]
    task.browser_trace = [
        {"op": "open", "url": "https://erp.inu.ac.kr:8443/nx/?secret=123", "element_kind": None, "element_label": None, "ok": True},
        {"op": "click", "url": "https://erp.inu.ac.kr:8443/nx/#menu=M001977", "element_kind": "button", "element_label": "출석인정신청", "ok": True},
        {"op": "type", "url": "https://erp.inu.ac.kr:8443/nx/#menu=M001977", "element_kind": "input", "element_label": "신청사유", "ok": True},
    ]

    pb = extract_playbook_from_task(task)
    assert pb is not None
    assert "202012345" not in pb.intent_text
    assert "010-1234-5678" not in pb.intent_text
    assert pb.menu_id == "M001977"
    assert pb.domain == "erp.inu.ac.kr"
    assert pb.steps[0].url_path == "erp.inu.ac.kr:8443/nx/"
    assert "secret=123" not in pb.steps[0].url_path
    assert pb.steps[2].element_label == "신청사유"


def test_extract_playbook_skips_failed_or_declined_tasks():
    task = AgentTask(status="completed", declined_turn=1)
    task.messages = [{"role": "user", "content": "출석인정 신청해줘"}]
    task.browser_trace = [{"op": "open", "url": "https://erp.inu.ac.kr:8443/nx/", "ok": True}]
    assert extract_playbook_from_task(task) is None

    task2 = AgentTask(status="completed")
    task2.messages = [
        {"role": "user", "content": "출석인정 신청해줘"},
        {"role": "assistant", "content": "해당 메뉴를 찾지 못했습니다."},
    ]
    task2.browser_trace = [{"op": "open", "url": "https://erp.inu.ac.kr:8443/nx/", "ok": True}]
    assert extract_playbook_from_task(task2) is None


@pytest.mark.asyncio
async def test_playbook_store_search_merge_and_expire(isolated_store):
    pb = NavigationPlaybook(
        intent_text="출석인정 신청 화면 확인해줘",
        domain="erp.inu.ac.kr",
        entry_url="https://erp.inu.ac.kr:8443/nx/",
        menu_id="M001977",
        steps=[
            PlaybookStep(op="open", url_path="erp.inu.ac.kr:8443/nx/"),
            PlaybookStep(op="click", url_path="erp.inu.ac.kr:8443/nx/#menu=M001977", element_kind="button", element_label="출석인정신청"),
        ],
    )
    saved = await isolated_store.record_success(pb)
    assert saved.success_count == 1

    # 동일 경로 재성공 시 병합되어 success_count 증가
    pb2 = NavigationPlaybook(
        intent_text="출석인정 신청 화면 확인해줘",
        domain="erp.inu.ac.kr",
        entry_url="https://erp.inu.ac.kr:8443/nx/",
        menu_id="M001977",
        steps=pb.steps,
    )
    merged = await isolated_store.record_success(pb2)
    assert merged.playbook_id == saved.playbook_id
    assert merged.success_count == 2
    assert len(await isolated_store.list_all()) == 1

    # 표현이 약간 다른 동일 menu_id 요청도 완화 기준(MENU_MERGE_SIMILARITY)으로 병합
    pb3 = NavigationPlaybook(
        intent_text="출석인정 신청 화면 열어줘",
        domain="erp.inu.ac.kr",
        entry_url="https://erp.inu.ac.kr:8443/nx/",
        menu_id="M001977",
        steps=pb.steps,
    )
    merged2 = await isolated_store.record_success(pb3)
    assert merged2.playbook_id == saved.playbook_id
    assert merged2.success_count == 3
    assert len(await isolated_store.list_all()) == 1

    hits = await isolated_store.search("출석인정 신청 화면", top_k=2, min_score=0.3)
    assert len(hits) == 1
    hint = format_playbook_hints(hits)
    assert "https://erp.inu.ac.kr:8443/nx/#menu=M001977" in hint
    assert "출석인정신청" in hint

    # 실패 누적 시 자동 만료되어 검색에서 제외
    for _ in range(4):
        await isolated_store.record_failure([saved.playbook_id])
    hits_after_fail = await isolated_store.search("출석인정 신청 화면", top_k=2, min_score=0.3)
    assert hits_after_fail == []


def test_erp_empty_snapshot_returns_legacy_device_note():
    ctrl = BrowserController({}, BrowserCapabilities(client_actions=True, snapshot=True), "t1")
    out = ctrl.apply_client_result(
        "open",
        True,
        {"url": "https://erp.inu.ac.kr:8443/nx/", "title": "통합정보", "text": "", "elements": []},
        None,
        None,
    )
    assert "최신 버전으로 업데이트" in out


def test_nav_menu_click_does_not_require_confirmation_but_body_mutation_does():
    from app.agent.browser.controller import BROWSER_CLICK, mutation_reason

    state = {
        "elements": [
            {"ref": "e1", "kind": "button", "name": "등록", "nav": True},
            {"ref": "e2", "kind": "button", "name": "출석인정신청", "nav": True},
            {"ref": "e3", "kind": "button", "name": "신청"},
            {"ref": "e4", "kind": "button", "name": "저장", "nav": False},
        ],
        "dialogs": [],
    }
    assert mutation_reason(state, BROWSER_CLICK, {"ref": "e1"}) is None
    assert mutation_reason(state, BROWSER_CLICK, {"ref": "e2"}) is None
    assert mutation_reason(state, BROWSER_CLICK, {"ref": "e3"}) is not None
    assert mutation_reason(state, BROWSER_CLICK, {"ref": "e4"}) is not None

