"""
에이전트 브라우저 테스트

- HTML 스냅샷: 메뉴/본문 분리, 요소 번호, 폼
- 서버 백엔드: 링크 이동, GET 검색 양식, 로그인 화면 → 단말기 전환
- 런타임 통합: 위험 버튼은 승인 카드로 바뀌고, 승인 후 단말기 BROWSER_ACTION으로 실행된다
"""
import json
from typing import Any, Dict, List

import pytest

from app.agent import runtime as runtime_module
from app.agent.browser import controller as controller_module
from app.agent.browser.controller import BrowserCapabilities, BrowserController, mutation_reason
from app.agent.browser.snapshot import parse_html
from tests.test_agent_task_runtime import (  # noqa: F401  (픽스처 재사용)
    ScriptedLLM,
    of_type,
    resume,
    setup_runtime,
    start,
    task_status,
    tool_step,
    answer_step,
    use_llm,
)

BOARD_HTML = """
<html><head><title>공지사항</title></head><body>
<header class="main-header"><nav class="gnb"><ul>
  <li><a href="/inu/651/subview.do">학사일정</a></li>
  <li><a href="/inu/643/subview.do">식당메뉴</a></li>
</ul></nav></header>
<div id="contents">
  <p>공지사항 전체 게시판입니다. 학사, 장학, 일반 공지를 모아 보여 줍니다.</p>
  <form action="/inu/1534/subview.do" method="get">
    <select name="srchColumn"><option value="sj">제목</option><option value="writer">작성자</option></select>
    <input type="text" name="srchWrd" placeholder="검색어를 입력하세요.">
    <button type="submit">검색</button>
  </form>
  <table><tr><th>제목</th><th>작성일</th></tr>
    <tr><td><a href="/bbs/inu/2006/1/artclView.do">장학금 신청 안내</a></td><td>2026.12.04</td></tr>
  </table>
</div>
<footer><a href="/inu/8007/subview.do">찾아오시는 길</a></footer>
<a href="https://www.google.com">외부</a>
</body></html>
"""

POST_HTML = """<html><head><title>장학금 신청 안내</title></head><body>
<div class="contents"><h2>장학금 신청 안내</h2><p>신청기간: 12월 10일까지</p></div></body></html>"""

SEARCH_HTML = """<html><head><title>공지사항</title></head><body><div id="contents">
<p>검색 결과 1건</p><a href="/bbs/inu/2006/9/artclView.do">국가근로 장학생 모집</a></div></body></html>"""

LOGIN_HTML = """<html><head><title>로그인</title></head><body>
<form method="post"><input name="id"><input type="password" name="pw"><button>로그인</button></form></body></html>"""

APPLY_HTML = """<html><head><title>프로그램 신청</title></head><body><div id="contents">
<p>모집 인원 30명</p>
<form action="/apply.do" method="post"><input name="phone" placeholder="연락처"><button type="submit">신청하기</button></form>
<button type="button" onclick="x()">신청내역 조회</button>
</div></body></html>"""


def test_snapshot_resolves_k2web_script_links():
    """학교 CMS 게시판은 글·페이지 링크를 스크립트로 연다 → 실제 주소로 바꿔 노출해야 클릭할 수 있다"""
    html = """
    <html><head><title>입퇴사 공지</title></head><body><div id="contents">
      <p>생활원 입퇴사 공지 게시판입니다. 선발과 납부 일정을 안내합니다.</p>
      <table><tr><td><a href="#" class="js-view-artcl" data-site-id="dorm" data-fnct-no="2003"
          data-bbs-artcl-seq="433689"><strong>동계방학 기숙사생 신규 선발 안내</strong></a></td></tr></table>
      <div class="paging"><a href="javascript:page_link('2')" title="2페이지">2</a></div>
    </div></body></html>"""
    snap = parse_html(html, "https://www.inu.ac.kr/dorm/6521/subview.do")
    hrefs = {e["name"]: e.get("href") for e in snap["elements"]}
    assert hrefs["동계방학 기숙사생 신규 선발 안내"] == "https://www.inu.ac.kr/bbs/dorm/2003/433689/artclView.do"
    assert hrefs["2페이지 2"] == "https://www.inu.ac.kr/bbs/dorm/2003/artclList.do?page=2"

    # 이미 목록 주소(검색 결과)면 검색 조건을 유지한 채 페이지만 바꾼다
    listed = parse_html(html, "https://www.inu.ac.kr/bbs/dorm/2003/artclList.do?srchWrd=%EB%8F%99%EA%B3%84&page=1")
    page2 = [e for e in listed["elements"] if e["name"] == "2페이지 2"][0]["href"]
    assert page2 == "https://www.inu.ac.kr/bbs/dorm/2003/artclList.do?srchWrd=%EB%8F%99%EA%B3%84&page=2"


def test_snapshot_separates_menu_and_main_content():
    snap = parse_html(BOARD_HTML, "https://www.inu.ac.kr/inu/1534/subview.do")
    assert snap["title"] == "공지사항"
    assert "학사일정" not in snap["text"]  # 메뉴 글자는 본문에서 빠진다
    assert "장학금 신청 안내 | 2026.12.04" in snap["text"]  # 표의 한 행은 한 줄
    main = [e for e in snap["elements"] if not e.get("nav")]
    nav = [e for e in snap["elements"] if e.get("nav")]
    assert [e["kind"] for e in main] == ["select", "input", "button", "link"]
    assert main[0]["ref"] == "e1"  # 본문 요소가 먼저 번호를 받는다
    assert {e["name"] for e in nav} == {"학사일정", "식당메뉴", "찾아오시는 길"}
    assert all("google" not in (e.get("href") or "") for e in snap["elements"])  # 학교 밖 링크 제외
    assert snap["forms"][0]["method"] == "GET"


class FakeFetcher:
    def __init__(self, pages: Dict[str, str]):
        self.pages = pages
        self.requests: List[str] = []

    async def __call__(self, controller, url, data=None):
        self.requests.append(url)
        for prefix, html in self.pages.items():
            if url.startswith(prefix):
                return parse_html(html, url), ""
        return {}, "페이지 응답 오류 (HTTP 404)"


@pytest.fixture
def fake_web(monkeypatch):
    def install(pages):
        fetcher = FakeFetcher(pages)
        monkeypatch.setattr(BrowserController, "_fetch", lambda self, url, data=None: fetcher(self, url, data))
        return fetcher
    return install


async def test_server_backend_follows_links_and_submits_get_forms(fake_web):
    fetcher = fake_web({
        "https://www.inu.ac.kr/inu/1534/subview.do?": SEARCH_HTML,
        "https://www.inu.ac.kr/inu/1534/subview.do": BOARD_HTML,
        "https://www.inu.ac.kr/bbs/inu/2006/1/": POST_HTML,
    })
    state: Dict[str, Any] = {}
    c = BrowserController(state, BrowserCapabilities(), "task_x")

    out = (await c.run("browser_open", {"url": "https://www.inu.ac.kr/inu/1534/subview.do"})).content
    assert "[e4] 링크 \"장학금 신청 안내\"" in out
    assert "[사이트 메뉴]" in out

    out = (await c.run("browser_click", {"ref": "e4"})).content
    assert "신청기간: 12월 10일까지" in out

    await c.run("browser_back", {})
    await c.run("browser_select", {"ref": "e1", "value": "작성자"})
    out = (await c.run("browser_type", {"ref": "e2", "text": "장학", "submit": True})).content
    assert "국가근로 장학생 모집" in out
    assert "srchWrd=%EC%9E%A5%ED%95%99" in fetcher.requests[-1]
    assert "srchColumn=writer" in fetcher.requests[-1]


async def test_login_wall_switches_to_device_browser(fake_web):
    fake_web({"https://job.inu.ac.kr/": LOGIN_HTML})
    state: Dict[str, Any] = {}
    c = BrowserController(state, BrowserCapabilities(client_actions=True, snapshot=True), "task_x")
    result = await c.run("browser_open", {"url": "https://job.inu.ac.kr/apply"})
    assert result.action is not None
    assert result.action.protocol == "BROWSER_ACTION"
    assert result.action.request.body["op"] == "open"
    assert result.action.request.body["tabKey"] == "task_x"


async def test_login_only_host_goes_straight_to_device_and_degrades_without_it(fake_web):
    fetcher = fake_web({})
    c = BrowserController({}, BrowserCapabilities(client_actions=True, snapshot=True), "t")
    r = await c.run("browser_open", {"url": "https://starinu.inu.ac.kr/index.do"})
    assert r.action.protocol == "BROWSER_ACTION"
    assert fetcher.requests == []  # 서버로 먼저 가 보지 않는다

    c = BrowserController({}, BrowserCapabilities(snapshot=True), "t")
    r = await c.run("browser_open", {"url": "https://starinu.inu.ac.kr/index.do"})
    assert r.action.protocol == "BROWSER_SNAPSHOT"


async def test_risky_buttons_need_confirmation_and_safe_ones_do_not(fake_web):
    fake_web({"https://www.inu.ac.kr/prog": APPLY_HTML})
    c = BrowserController({}, BrowserCapabilities(client_actions=True), "t")
    await c.run("browser_open", {"url": "https://www.inu.ac.kr/prog"})
    refs = {e["name"]: e["ref"] for e in c.state["elements"]}

    await c.run("browser_type", {"ref": refs["연락처"], "text": "010-0000-0000"})
    r = await c.run("browser_click", {"ref": refs["신청하기"]})
    assert r.confirmation is not None and r.action is None
    assert any(d["label"] == "연락처" for d in r.confirmation["details"])

    r = await c.run("browser_click", {"ref": refs["신청내역 조회"]})
    assert r.confirmation is None  # 조회 버튼은 바로 (서버에서 못 누르면 단말기로 넘김)
    assert r.action is not None and r.op == "open_escalated"


def test_site_confirm_dialog_makes_the_next_click_need_approval():
    state = {"url": "https://starinu.inu.ac.kr/detail.do", "backend": "client",
             "elements": [{"ref": "e1", "kind": "button", "name": "다음"}],
             "dialogs": ["확인창(취소함): 프로그램을 신청하시겠습니까?"]}
    reason = mutation_reason(state, "browser_click", {"ref": "e1"})
    assert reason and "신청하시겠습니까" in reason
    state["dialogs"] = []
    assert mutation_reason(state, "browser_click", {"ref": "e1"}) is None


async def test_password_and_logout_are_blocked():
    state = {"backend": "client", "url": "https://portal.inu.ac.kr/x", "elements": [
        {"ref": "e1", "kind": "password", "name": "비밀번호"},
        {"ref": "e2", "kind": "link", "name": "로그아웃", "href": "https://portal.inu.ac.kr/logout"},
    ]}
    c = BrowserController(state, BrowserCapabilities(client_actions=True), "t")
    assert "비밀번호" in (await c.run("browser_type", {"ref": "e1", "text": "x"})).content
    assert "로그아웃" in (await c.run("browser_click", {"ref": "e2"})).content


def test_client_result_updates_state_and_formats_dialogs():
    c = BrowserController({}, BrowserCapabilities(client_actions=True), "t")
    text = c.apply_client_result("click", True, {
        "url": "https://starinu.inu.ac.kr/detail.do", "title": "프로그램 상세",
        "text": "신청이 완료되었습니다", "dialogs": ["신청되었습니다."],
        "elements": [{"ref": "e1", "kind": "button", "name": "신청취소"}],
    }, None, None)
    assert "[페이지 알림창]" in text and "신청되었습니다." in text
    assert c.state["backend"] == "client"
    assert c.state["elements"][0]["ref"] == "e1"

    text = c.apply_client_result("open", False, None, "AUTH_REQUIRED", None)
    assert "연동" in text


# --------------------------------------------------------------------------- #
# 런타임 통합
# --------------------------------------------------------------------------- #
DEVICE_CTX = {"hasExtension": True, "browserActions": True}


def test_runtime_browser_click_requires_approval_then_runs_on_device(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("browser_open", {"url": "https://starinu.inu.ac.kr/pgm.do"})),
        tool_step(("browser_click", {"ref": "e1"})),
        answer_step("신청을 완료했습니다."),
    ])

    events = start("STARinU에서 리더십 특강 신청해줘", ctx=DEVICE_CTX)
    action = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert action["protocol"] == "BROWSER_ACTION"
    assert action["request"]["body"]["op"] == "open"
    task_id = action["session_id"]
    assert task_status(events) == "awaiting_action"

    page = {
        "url": "https://starinu.inu.ac.kr/pgm.do", "title": "리더십 특강",
        "text": "모집 인원 50명", "elements": [{"ref": "e1", "kind": "button", "name": "신청하기"}],
    }
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=action["action_id"], success=True, data=page)
    # 모델이 신청 버튼을 누르려 하자 승인 카드가 뜬다
    confirm = of_type(events, "CONFIRM_REQUIRED")[0]["confirmation"]
    assert "신청하기" in confirm["title"]
    assert not of_type(events, "ACTION_REQUIRED")
    assert task_status(events) == "awaiting_confirmation"

    events = resume(task_id, "confirmation", ctx=DEVICE_CTX, approved=True)
    click = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert click["request"]["body"] == {
        "op": "click", "tabKey": task_id, "currentUrl": "https://starinu.inu.ac.kr/pgm.do", "ref": "e1", "approved": True,
    }
    assert click["user_confirmed"] is True

    done = {**page, "text": "신청되었습니다", "dialogs": ["신청이 완료되었습니다."]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=click["action_id"], success=True, data=done)
    assert task_status(events) == "completed"
    last_tool = [m for m in llm.calls[-1] if m.get("role") == "tool"][-1]
    assert "신청이 완료되었습니다." in last_tool["content"]
    # 대화 기록 순서가 유효하다
    transcript = llm.calls[-1]
    call_ids = [tc["id"] for m in transcript if m.get("tool_calls") for tc in m["tool_calls"]]
    assert call_ids == [m["tool_call_id"] for m in transcript if m.get("role") == "tool"]


def test_runtime_upfront_approval_covers_the_next_submit_button_once(monkeypatch):
    """모델이 목록 화면에서 '신청'을 먼저 승인받으면, 상세 화면의 신청 버튼은 다시 묻지 않는다.
    삭제처럼 되돌리기 어려운 버튼은 승인 범위를 이어 쓰지 않는다."""
    use_llm(monkeypatch, [
        tool_step(("browser_open", {"url": "https://starinu.inu.ac.kr/list.do"})),
        tool_step(("request_confirmation", {
            "title": "프로그램 신청", "summary": "리더십 캠프를 신청합니다.",
            "tool_name": "browser_click", "tool_arguments": {"ref": "e1"},
        })),
        tool_step(("browser_click", {"ref": "e1"})),  # 상세 화면의 '신청하기' → 승인 범위 안
        tool_step(("browser_click", {"ref": "e2"})),  # 또 다른 변경 버튼 → 다시 승인 필요
        answer_step("완료"),
    ])
    events = start("리더십 캠프 신청해줘", ctx=DEVICE_CTX)
    action = of_type(events, "ACTION_REQUIRED")[0]["action"]
    task_id = action["session_id"]
    listing = {"url": "https://starinu.inu.ac.kr/list.do", "title": "목록", "text": "프로그램 목록",
               "elements": [{"ref": "e1", "kind": "link", "name": "리더십 캠프", "js": True}]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=action["action_id"], success=True, data=listing)
    assert of_type(events, "CONFIRM_REQUIRED")

    events = resume(task_id, "confirmation", ctx=DEVICE_CTX, approved=True)
    open_detail = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert open_detail["request"]["body"]["ref"] == "e1" and "approved" not in open_detail["request"]["body"]

    detail = {"url": "https://starinu.inu.ac.kr/detail.do", "title": "상세", "text": "리더십 캠프 상세",
              "elements": [{"ref": "e1", "kind": "button", "name": "신청하기"},
                           {"ref": "e2", "kind": "button", "name": "삭제"}]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=open_detail["action_id"], success=True, data=detail)
    submit = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert not of_type(events, "CONFIRM_REQUIRED")
    assert submit["request"]["body"]["approved"] is True

    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=submit["action_id"], success=True,
                    data={**detail, "text": "신청되었습니다"})
    assert of_type(events, "CONFIRM_REQUIRED")  # 두 번째 변경 작업은 다시 묻는다
    assert not of_type(events, "ACTION_REQUIRED")


def test_runtime_approved_apply_continues_through_the_consent_form(monkeypatch):
    """STARinU처럼 '신청' → 약관 동의 화면 → '신청'(최종)으로 이어지면 처음 승인 한 번으로 끝까지 간다."""
    use_llm(monkeypatch, [
        tool_step(("browser_open", {"url": "https://starinu.inu.ac.kr/detail.do"})),
        tool_step(("browser_click", {"ref": "e1"})),  # 상세 화면 '신청' → 승인 카드
        tool_step(("browser_click", {"ref": "e1"})),  # 동의 체크박스 → 변경 작업 아님
        tool_step(("browser_click", {"ref": "e2"})),  # 최종 '신청' → 같은 승인으로 진행
        answer_step("신청했습니다."),
    ])
    events = start("직무분석 경진대회 신청해줘", ctx=DEVICE_CTX)
    action = of_type(events, "ACTION_REQUIRED")[0]["action"]
    task_id = action["session_id"]
    detail = {"url": "https://starinu.inu.ac.kr/detail.do", "title": "상세", "text": "정원 60명",
              "elements": [{"ref": "e1", "kind": "link", "name": "신청", "js": True}]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=action["action_id"], success=True, data=detail)
    assert of_type(events, "CONFIRM_REQUIRED")

    events = resume(task_id, "confirmation", ctx=DEVICE_CTX, approved=True)
    first = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert first["request"]["body"]["approved"] is True

    form = {"url": "https://starinu.inu.ac.kr/aplForm.do", "title": "신청서", "text": "개인정보 이용약관",
            "elements": [{"ref": "e1", "kind": "checkbox", "name": "개인정보 이용약관 동의서에 동의합니다.", "checked": False},
                         {"ref": "e2", "kind": "link", "name": "신청", "js": True}]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=first["action_id"], success=True, data=form)
    check = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert check["request"]["body"]["ref"] == "e1" and not of_type(events, "CONFIRM_REQUIRED")

    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=check["action_id"], success=True,
                    data={**form, "elements": [{**form["elements"][0], "checked": True}, form["elements"][1]]})
    final = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert not of_type(events, "CONFIRM_REQUIRED")
    assert final["request"]["body"]["ref"] == "e2" and final["request"]["body"]["approved"] is True


def test_runtime_skips_a_second_model_card_inside_an_approved_application(monkeypatch):
    """승인 후 모델이 최종 버튼에 대해 request_confirmation을 또 불러도 카드를 다시 띄우지 않는다."""
    use_llm(monkeypatch, [
        tool_step(("browser_open", {"url": "https://starinu.inu.ac.kr/detail.do"})),
        tool_step(("browser_click", {"ref": "e1"})),
        tool_step(("request_confirmation", {
            "title": "최종 확인", "summary": "최종 신청합니다.",
            "tool_name": "browser_click", "tool_arguments": {"ref": "e2"},
        })),
        answer_step("신청했습니다."),
    ])
    events = start("직무분석 경진대회 신청해줘", ctx=DEVICE_CTX)
    action = of_type(events, "ACTION_REQUIRED")[0]["action"]
    task_id = action["session_id"]
    detail = {"url": "https://starinu.inu.ac.kr/detail.do", "title": "상세", "text": "정원 60명",
              "elements": [{"ref": "e1", "kind": "link", "name": "신청", "js": True}]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=action["action_id"], success=True, data=detail)
    events = resume(task_id, "confirmation", ctx=DEVICE_CTX, approved=True)
    first = of_type(events, "ACTION_REQUIRED")[0]["action"]

    form = {"url": "https://starinu.inu.ac.kr/aplForm.do", "title": "신청서", "text": "개인정보 이용약관",
            "elements": [{"ref": "e1", "kind": "checkbox", "name": "동의합니다", "checked": True},
                         {"ref": "e2", "kind": "link", "name": "신청", "js": True}]}
    events = resume(task_id, "client_action", ctx=DEVICE_CTX, action_id=first["action_id"], success=True, data=form)
    assert not of_type(events, "CONFIRM_REQUIRED")
    final = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert final["request"]["body"]["ref"] == "e2" and final["request"]["body"]["approved"] is True


def test_runtime_exposes_browser_tools_and_hides_legacy_fetch(monkeypatch):
    llm = use_llm(monkeypatch, [answer_step("안녕하세요")])
    seen: List[List[str]] = []
    original = llm.stream_chat_with_tools

    async def spy(messages, tools=None, **kw):
        seen.append([t["function"]["name"] for t in tools or []])
        async for x in original(messages, tools=tools, **kw):
            yield x

    monkeypatch.setattr(runtime_module.llm_client, "stream_chat_with_tools", spy)
    start("안녕")
    names = seen[0]
    for n in ("browser_open", "browser_click", "browser_type", "browser_select", "browser_back", "browser_read"):
        assert n in names
    assert "campus_web_fetch" not in names and "campus_client_browse" not in names
