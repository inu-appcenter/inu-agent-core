import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.orchestrator.session_store import ActionSessionStore, action_session_store
from app.tools.campus_client_browse import CampusClientBrowseTool
from app.tools.campus_site_directory import CampusSiteDirectoryTool
from app.tools.campus_web_fetch import CampusWebFetchTool, validate_inu_url

client = TestClient(app)


@pytest.mark.asyncio
async def test_campus_site_directory_finds_starinu():
    tool = CampusSiteDirectoryTool()

    res_kw = await tool.execute({"query": "비교과 마일리지 유니포인트"}, {})
    matches_kw = res_kw.get("matches", [])
    assert len(matches_kw) >= 1
    assert matches_kw[0]["site_id"] == "starinu"
    assert matches_kw[0]["auth_type"] == "PORTAL_SSO"
    assert matches_kw[0]["recommended_browse_tool"] == "campus_client_browse"
    assert "starinu.inu.ac.kr" in matches_kw[0]["base_url"]

    res_id = await tool.execute({"query": "starinu", "site_id": "starinu"}, {})
    assert res_id["matches"][0]["site_id"] == "starinu"


@pytest.mark.asyncio
async def test_campus_web_fetch_url_validation_and_parsing():
    assert validate_inu_url("https://www.inu.ac.kr/inu/index.do")[0] is True
    assert validate_inu_url("https://starinu.inu.ac.kr/index.do?paramStart=paramStart")[0] is True
    assert validate_inu_url("https://evil.com/phish")[0] is False
    assert validate_inu_url("http://127.0.0.1:8000/secret")[0] is False
    assert validate_inu_url("file:///etc/passwd")[0] is False
    assert validate_inu_url("https://user@www.inu.ac.kr")[0] is False

    html_sample = """
    <html>
      <head><title>인천대학교 장학 안내</title><style>.x{color:red}</style></head>
      <body>
        <script>console.log('ignore me');</script>
        <h1>2026학년도 장학금 안내</h1>
        <p>교내 장학금 신청 기간을 확인하세요.</p>
        <a href="/inu/notice/123.do">장학 공지 바로가기</a>
        <a href="https://external.example.com/ad">외부 광고</a>
      </body>
    </html>
    """
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.url = "https://www.inu.ac.kr/inu/scholarship.do"
    mock_resp.content = html_sample.encode("utf-8")
    mock_resp.encoding = "utf-8"

    mock_http_client = AsyncMock()
    mock_http_client.get.return_value = mock_resp
    mock_http_client.__aenter__.return_value = mock_http_client
    mock_http_client.__aexit__.return_value = None

    tool = CampusWebFetchTool()
    with patch("app.tools.campus_web_fetch.httpx.AsyncClient", return_value=mock_http_client):
        res = await tool.execute({"url": "https://www.inu.ac.kr/inu/scholarship.do", "goal": "장학 공지 확인"}, {})

    assert res["auth_required"] is False
    assert res["title"] == "인천대학교 장학 안내"
    assert "교내 장학금 신청 기간을 확인하세요." in res["content"]
    assert "ignore me" not in res["content"]
    assert len(res["links"]) == 1
    assert res["links"][0]["url"] == "https://www.inu.ac.kr/inu/notice/123.do"


@pytest.mark.asyncio
async def test_campus_web_fetch_detects_login_redirect():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.url = "https://portal.inu.ac.kr:444/enview/user/login.face"
    mock_resp.content = "<html><title>통합로그인</title><body><input type='password' /></body></html>".encode("utf-8")
    mock_resp.encoding = "utf-8"

    mock_http_client = AsyncMock()
    mock_http_client.get.return_value = mock_resp
    mock_http_client.__aenter__.return_value = mock_http_client
    mock_http_client.__aexit__.return_value = None

    tool = CampusWebFetchTool()
    with patch("app.tools.campus_web_fetch.httpx.AsyncClient", return_value=mock_http_client):
        res = await tool.execute({"url": "https://starinu.inu.ac.kr/index.do"}, {})

    assert res["auth_required"] is True
    assert res["recommended_tool"] == "campus_client_browse"


@pytest.mark.asyncio
async def test_campus_client_browse_tool_instruction():
    tool = CampusClientBrowseTool()

    bad = await tool.execute({"url": "https://not-inu.example.com", "goal": "test"}, {})
    assert "error" in bad

    instr = await tool.execute(
        {
            "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
            "goal": "모집 중인 비교과 프로그램 확인",
        },
        {},
    )
    assert instr.action_id.startswith("act_browse_starinu_")
    assert instr.auth_domain == "STARINU"
    assert instr.protocol == "BROWSER_SNAPSHOT"
    assert instr.action_type == "BROWSE"
    assert instr.browse_goal == "모집 중인 비교과 프로그램 확인"
    assert instr.request.url == "https://starinu.inu.ac.kr/index.do?paramStart=paramStart"


@pytest.mark.asyncio
async def test_action_session_store_memory_fallback():
    store = ActionSessionStore()
    store._redis_unavailable = True

    await store.save("sess_1", "act_browse_starinu_1", {"hop": 1, "original_message": "비교과 알려줘"}, ttl_seconds=60)
    loaded = await store.load("sess_1", "act_browse_starinu_1")
    assert loaded is not None
    assert loaded["hop"] == 1
    assert loaded["original_message"] == "비교과 알려줘"

    await store.delete("sess_1", "act_browse_starinu_1")
    assert await store.load("sess_1", "act_browse_starinu_1") is None


@pytest.mark.asyncio
async def test_stateful_browse_loop_dispatch_and_resume():
    action_session_store._redis_unavailable = True

    chat_payload = {
        "message": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘",
        "session_id": "sess_browse_e2e",
        "client": "WEB",
        "clientContext": {"hasExtension": True},
    }

    mock_tool_call = {
        "id": "call_browse_1",
        "type": "function",
        "function": {
            "name": "campus_client_browse",
            "arguments": {
                "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
                "goal": "모집 중인 비교과 프로그램 목록 확인",
            },
        },
    }

    with patch("app.orchestrator.engine.llm_client.chat_with_tools", new_callable=AsyncMock) as mock_chat_tools, \
         patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream_chat:
        mock_chat_tools.return_value = {
            "thought": "STARinU 비교과 목록을 확인하기 위해 백그라운드 탐색을 실행합니다.",
            "content": "",
            "tool_calls": [mock_tool_call],
        }

        async def _empty_stream(messages):
            yield "백그라운드에서 STARinU 페이지를 확인하고 있습니다."

        mock_stream_chat.side_effect = _empty_stream

        resp1 = client.post("/api/v1/chat/stream", json=chat_payload)
        assert resp1.status_code == 200

    dispatched_action_id = None
    for line in resp1.text.splitlines():
        if line.startswith("data: "):
            ev = json.loads(line[6:])
            if ev.get("event_type") == "ACTION_REQUIRED":
                dispatched_action_id = ev["action"]["action_id"]
                assert ev["action"]["protocol"] == "BROWSER_SNAPSHOT"
                assert ev["action"]["auth_domain"] == "STARINU"
                break

    assert dispatched_action_id is not None
    saved = await action_session_store.load("sess_browse_e2e", dispatched_action_id)
    assert saved is not None
    assert saved["hop"] == 1

    callback_payload = {
        "action_id": dispatched_action_id,
        "session_id": "sess_browse_e2e",
        "success": True,
        "original_message": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘",
        "client": "WEB",
        "data": {
            "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
            "title": "STARinU 학생역량관리시스템",
            "text": "모집 중 비교과: [2026-2] AI 데이터 분석 부트캠프 (마일리지 30점, 마감 12/15)",
            "links": [],
        },
    }

    with patch("app.orchestrator.engine.llm_client.chat_with_tools", new_callable=AsyncMock) as mock_resume_tools, \
         patch("app.orchestrator.engine.llm_client.stream_chat") as mock_resume_stream:
        mock_resume_tools.return_value = {
            "thought": "수집된 STARinU 스냅샷에서 비교과 프로그램 정보를 확인했습니다.",
            "content": "",
            "tool_calls": [],
        }

        async def _grounded_tokens(messages):
            sys_content = messages[0]["content"]
            assert "AI 데이터 분석 부트캠프" in sys_content
            yield "STARinU에서 모집 중인 비교과로 'AI 데이터 분석 부트캠프'(마일리지 30점)가 확인되었습니다."

        mock_resume_stream.side_effect = _grounded_tokens

        resp2 = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert resp2.status_code == 200
        assert "AI 데이터 분석 부트캠프" in resp2.text
        assert "DONE" in resp2.text


@pytest.mark.asyncio
async def test_starinu_query_chains_client_browse_even_if_llm_picks_unified_search():
    action_session_store._redis_unavailable = True

    chat_payload = {
        "message": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘",
        "session_id": "sess_starinu_fallback",
        "client": "WEB",
        "clientContext": {"hasExtension": True, "hasActionRunner": True},
    }

    with patch("app.orchestrator.engine.llm_client.chat_with_tools", new_callable=AsyncMock) as mock_chat_tools, \
         patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream_chat:
        # Simulate LLM returning no tool calls (or finishing after general search) without calling campus_client_browse
        mock_chat_tools.return_value = {
            "thought": "일반 공지 검색으로 충분한지 확인합니다.",
            "content": "",
            "tool_calls": [],
        }

        async def _stream_msg(messages):
            yield "STARinU 페이지를 백그라운드에서 확인 중입니다."

        mock_stream_chat.side_effect = _stream_msg

        resp = client.post("/api/v1/chat/stream", json=chat_payload)
        assert resp.status_code == 200

    dispatched_action = None
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            ev = json.loads(line[6:])
            if ev.get("event_type") == "ACTION_REQUIRED":
                dispatched_action = ev["action"]
                break

    assert dispatched_action is not None
    assert dispatched_action["auth_domain"] == "STARINU"
    assert dispatched_action["protocol"] == "BROWSER_SNAPSHOT"
    assert "starinu.inu.ac.kr" in dispatched_action["request"]["url"]


@pytest.mark.asyncio
async def test_browse_auth_required_emits_portal_auth_card():
    callback_payload = {
        "action_id": "act_browse_starinu_authwall",
        "session_id": "sess_auth_card",
        "success": False,
        "error_code": "AUTH_REQUIRED",
        "error_message": "인천대학교 포털 계정 연동이 필요합니다.",
        "original_message": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘",
        "client": "WEB",
    }

    resp = client.post("/api/v1/chat/action-callback", json=callback_payload)
    assert resp.status_code == 200
    assert "CARD" in resp.text
    assert "포털 계정 연동하기" in resp.text
    assert "DONE" in resp.text


@pytest.mark.asyncio
async def test_starinu_landing_page_chains_hop2_automatically():
    action_session_store._redis_unavailable = True
    await action_session_store.save(
        session_id="sess_starinu_hop2",
        action_id="act_browse_starinu_hop1",
        state={
            "original_message": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘",
            "messages": [
                {"role": "user", "content": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_hop1",
                            "type": "function",
                            "function": {
                                "name": "campus_client_browse",
                                "arguments": {
                                    "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
                                    "goal": "모집 중인 비교과 확인",
                                },
                            },
                        }
                    ],
                },
            ],
            "hop": 1,
            "visited_urls": ["https://starinu.inu.ac.kr/index.do?paramStart=paramStart"],
            "tool_summary_text": "",
            "client": "WEB",
            "client_context": {"hasExtension": True},
        },
    )

    callback_payload = {
        "action_id": "act_browse_starinu_hop1",
        "session_id": "sess_starinu_hop2",
        "success": True,
        "original_message": "STARinU에서 지금 모집 중인 비교과 프로그램 확인해줘",
        "client": "WEB",
        "data": {
            "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
            "title": "STARinU",
            "text": "STARinU 메인 메뉴",
            "links": [
                {
                    "text": "교내비교과",
                    "url": "https://starinu.inu.ac.kr/menu/redirect.do?url=/ptfol/html/imng_html.do",
                },
                {
                    "text": "비교과신청",
                    "url": "https://starinu.inu.ac.kr/ptfol/imng/icmpNsbjtPgm/findIcmpNsbjtPgmList.do",
                },
                {
                    "text": "자율비교과",
                    "url": "https://starinu.inu.ac.kr/menu/redirect.do?url=/ptfol/imng/outsiNsbjt/findOutsiNsbjtTotalBoardList.do",
                },
            ],
        },
    }

    with patch("app.orchestrator.engine.llm_client.chat_with_tools", new_callable=AsyncMock) as mock_tools:
        mock_tools.return_value = {
            "thought": "메뉴를 확인했습니다.",
            "content": "",
            "tool_calls": [],
        }

        resp = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert resp.status_code == 200

    hop2_action = None
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            ev = json.loads(line[6:])
            if ev.get("event_type") == "ACTION_REQUIRED":
                hop2_action = ev["action"]
                break

    assert hop2_action is not None
    assert hop2_action["auth_domain"] == "STARINU"
    assert "icmpNsbjtPgm" in hop2_action["request"]["url"]


@pytest.mark.asyncio
async def test_format_browse_snapshot_preserves_text_with_many_links():
    from app.orchestrator.engine import AgentOrchestrator

    many_links = [
        {"text": f"메뉴{i}", "url": f"https://starinu.inu.ac.kr/menu/redirect.do?url=/ptfol/menu/{i}/index.do"}
        for i in range(70)
    ]
    raw_snapshot = {
        "authRequired": False,
        "title": "STARinU 학생역량관리시스템",
        "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
        "links": many_links,
        "text": "일반 비교과\nD-15 2027학년도 1학기 국제학생회(33기)\nD-25 2026년 안전지킴이 교육\n진로/취창업 비교과\nD-26 2026 실리콘밸리 테커 SW부트캠프",
    }
    formatted = AgentOrchestrator._format_browse_snapshot(raw_snapshot)
    assert "2027학년도 1학기 국제학생회(33기)" in formatted
    assert "2026년 안전지킴이 교육" in formatted
    assert "2026 실리콘밸리 테커 SW부트캠프" in formatted
    assert formatted.index("[페이지 본문]") < formatted.index("[주요 링크]")
