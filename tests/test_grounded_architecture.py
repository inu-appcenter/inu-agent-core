"""
무환각 근거 우선 아키텍처(Default-Deny + Step 0 병렬 프리페치 + 통합 근거 대조) 테스트
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agent.campus_search import prefetch_campus_web
from app.agent.knowledge_search import prefetch_knowledge
from app.agent.loop_step import LoopState, evaluate_no_tool_guards, prepare_step_inputs
from app.agent.policy import (
    is_personal_or_realtime_only_query,
    is_pure_chitchat_or_meta,
    is_zero_tool_allowed_turn,
    should_prefetch_knowledge,
)
from app.agent.runtime import AgentRuntime, assign_call_ids, build_run_context
from app.agent.state import AgentTask
from app.agent.turn_context import _turn_evidence
from app.core.config import settings


def test_policy_chitchat_and_personal_classification():
    assert is_pure_chitchat_or_meta("안녕하세요!") is True
    assert is_pure_chitchat_or_meta("고마워요") is True
    assert is_pure_chitchat_or_meta("모바일 앱으로 수강신청할 수 있어?") is False

    assert is_personal_or_realtime_only_query("내 이번 학기 시간표 알려줘") is True
    assert is_personal_or_realtime_only_query("오늘 학식 뭐야") is True
    # 규정/방법/앱/가능 여부가 섞이면 개인 조회 전용으로 보지 않는다
    assert is_personal_or_realtime_only_query("모바일 앱으로 수강신청할 수 있어?") is False
    assert is_personal_or_realtime_only_query("내 학점으로 졸업할 수 있어?") is False

    assert should_prefetch_knowledge("모바일 앱으로 수강신청할 수 있어?") is True
    assert should_prefetch_knowledge("졸업할 수 있어?") is True
    assert should_prefetch_knowledge("안녕하세요") is False
    assert should_prefetch_knowledge("내 시간표 알려줘") is False
    assert should_prefetch_knowledge("오늘 학식 뭐야") is False
    assert should_prefetch_knowledge("표로 정리해줘", has_prior_evidence=True) is False
    assert should_prefetch_knowledge("표로 정리해줘", has_prior_evidence=False) is True


def test_zero_tool_allowed_turn_default_deny():
    assert is_zero_tool_allowed_turn("안녕", "안녕하세요! 무엇을 도와드릴까요?") is True
    assert is_zero_tool_allowed_turn("파이썬 퀵정렬 짜줘", "인천대학교와 무관한 요청은 돕기 어렵습니다.") is True
    assert is_zero_tool_allowed_turn("표로 정리해줘", "| 항목 | 내용 |", has_prior_evidence=True) is True
    # 근거 없는 학교 앱/수강신청 답변은 차단
    assert is_zero_tool_allowed_turn(
        "모바일 앱으로 수강신청할 수 있어?",
        "인천대학교 모바일 앱을 통해 수강신청할 수 있습니다.",
        has_prior_evidence=False,
    ) is False


@pytest.mark.asyncio
async def test_prefetch_knowledge_returns_none_on_timeout():
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.post.side_effect = httpx.TimeoutException("timeout")

    with (
        patch.object(settings, "AI_SERVER_INTERNAL_API_KEY", "test-key"),
        patch("app.agent.knowledge_search.httpx.AsyncClient", return_value=mock_client),
    ):
        result = await prefetch_knowledge("모바일 수강신청 방법", timeout=0.5)
    assert result is None


@pytest.mark.asyncio
async def test_prefetch_knowledge_returns_formatted_json_on_hit():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "results": [
            {
                "id": "K1",
                "source": "static",
                "title": "IT서비스 - 스마트캠퍼스 (모바일 앱)",
                "url": "https://www.inu.ac.kr/inu/641/subview.do",
                "text": "iOS는 INU수강신청, 안드로이드는 인천대학교 모바일 수강신청 앱을 설치하세요.",
            }
        ]
    }
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.post.return_value = mock_resp

    with (
        patch.object(settings, "AI_SERVER_INTERNAL_API_KEY", "test-key"),
        patch("app.agent.knowledge_search.httpx.AsyncClient", return_value=mock_client),
    ):
        raw = await prefetch_knowledge("모바일 수강신청")

    assert raw is not None
    parsed = json.loads(raw)
    assert parsed["count"] == 1
    assert parsed["prefetched"] is True
    assert "INU수강신청" in parsed["results"][0]["text"]


@pytest.mark.asyncio
async def test_default_deny_blocks_ungrounded_answer_and_forces_search_knowledge():
    task = AgentTask(
        client="WEB",
        messages=[{"role": "user", "content": "모바일 앱으로 수강신청할 수 있어?"}],
        turn_count=1,
    )
    ls = LoopState()
    with (
        patch.object(settings, "AI_SERVER_INTERNAL_API_KEY", "test-key"),
        patch.object(settings, "DEFAULT_DENY_UNGROUNDED_ENABLED", True),
    ):
        should_retry, _cleaned, forced_calls, _held, _streamed = evaluate_no_tool_guards(
            task,
            ls,
            "인천대학교 모바일 앱을 사용하시면 됩니다. PC 브라우저를 권장해요.",
            [],
            False,
            followup_hold=False,
            absence_hold=False,
            declined_pending=False,
            zero_tool_hold=True,
            date_hold=False,
            assign_call_ids_fn=assign_call_ids,
            has_prior_evidence=False,
        )

    assert should_retry is False
    assert len(forced_calls) == 1
    assert forced_calls[0]["function"]["name"] == "search_knowledge"
    assert forced_calls[0]["function"]["arguments"]["queries"] == ["모바일 앱으로 수강신청할 수 있어?"]
    assert ls.retried_zero_tool_fact is True


@pytest.mark.asyncio
async def test_run_loop_prefetches_knowledge_and_runs_review():
    runtime = AgentRuntime()
    task = AgentTask(
        task_id="task_prefetch_1",
        client="WEB",
        messages=[{"role": "user", "content": "모바일 앱으로 수강신청할 수 있어?"}],
        turn_count=1,
    )
    rt = build_run_context("WEB", {"hasExtension": True}, "모바일 앱으로 수강신청할 수 있어?")
    prefetched_payload = json.dumps(
        {
            "queries": ["모바일 앱으로 수강신청할 수 있어?"],
            "prefetched": True,
            "count": 1,
            "results": [
                {
                    "id": "K1",
                    "source": "static",
                    "title": "IT서비스 - 스마트캠퍼스 (모바일 앱)",
                    "cite": "IT서비스 - 스마트캠퍼스 (모바일 앱) https://www.inu.ac.kr/inu/641/subview.do",
                    "url": "https://www.inu.ac.kr/inu/641/subview.do",
                    "text": "iOS: INU수강신청 / 안드로이드: 인천대학교 모바일 수강신청. 다중 로그인 금지.",
                }
            ],
        },
        ensure_ascii=False,
    )

    async def fake_stream_with_tools(messages, tools, tool_choice, temperature):
        assert "INU수강신청" in messages[0]["content"]
        yield ("content_chunk", "INU수강신청 앱으로 가능합니다.")
        yield ("done", {"content": "INU수강신청 앱으로 가능합니다.", "tool_calls": []})

    async def fake_review_tokens(question, draft, evidence, today):
        assert "INU수강신청" in evidence
        yield "네, 모바일 앱(INU수강신청 / 인천대학교 모바일 수강신청)으로 수강신청이 가능합니다.\n"
        yield "출처: IT서비스 - 스마트캠퍼스 (모바일 앱) https://www.inu.ac.kr/inu/641/subview.do"

    events = []
    with (
        patch.object(settings, "AI_SERVER_INTERNAL_API_KEY", "test-key"),
        patch.object(settings, "KNOWLEDGE_PREFETCH_ENABLED", True),
        patch.object(settings, "DEFAULT_DENY_UNGROUNDED_ENABLED", True),
        patch("app.agent.runtime.load_memory_hints", new=AsyncMock(return_value="")),
        patch("app.agent.runtime.prefetch_knowledge", new=AsyncMock(return_value=prefetched_payload)),
        patch("app.agent.runtime.llm_client.stream_chat_with_tools", side_effect=fake_stream_with_tools),
        patch("app.agent.runtime.stream_review_tokens", side_effect=fake_review_tokens),
        patch("app.agent.runtime.agent_task_store.save", new=AsyncMock()),
    ):
        async for ev in runtime._run_loop(task, rt):
            events.append(ev)

    assert rt.prefetched_knowledge_hit is True
    assert rt.used_knowledge is True
    assert "INU수강신청" in _turn_evidence(task, rt)
    tokens = "".join(ev.content or "" for ev in events if ev.event_type == "TOKEN")
    assert "INU수강신청" in tokens
    assert "https://www.inu.ac.kr/inu/641/subview.do" in tokens
    assert any(ev.event_type == "STATUS" and ev.status_title == "학교 공식 자료 확인 완료" for ev in events)
    assert any(ev.event_type == "STATUS" and ev.status_title == "답변 검토 완료" for ev in events)


@pytest.mark.asyncio
async def test_prepare_step_inputs_includes_short_draft_note_when_prefetched():
    task = AgentTask(
        client="WEB",
        messages=[{"role": "user", "content": "수강신청 앱 알려줘"}],
        turn_count=1,
    )
    rt = build_run_context("WEB", {"hasExtension": True}, "수강신청 앱 알려줘")
    rt.prefetched_knowledge = '{"count": 1, "results": [{"text": "INU수강신청"}]}'
    rt.prefetched_knowledge_hit = True
    rt.used_knowledge = True
    ls = LoopState()

    with patch.object(settings, "REVIEW_SHORT_DRAFT", True):
        messages, _schemas, _declined = await prepare_step_inputs(
            task,
            rt,
            ls,
            domain_tools=[],
            system_prompt="BASE",
            prompt_messages=task.messages,
            weekday_premise_fn=lambda _t: "",
            with_today_weekday_fn=lambda s: s,
        )

    assert "[사전 조회된 학교 공식 근거 — 최우선 참고]" in messages[0]["content"]
    assert "[초안 작성]" in messages[0]["content"]


@pytest.mark.asyncio
async def test_prefetch_campus_web_returns_none_on_timeout():
    class _FakeSessionCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    async def slow_hybrid(*_args, **_kwargs):
        import asyncio
        await asyncio.sleep(1.0)
        return {"count": 1, "results": [{"title": "x", "score": 0.9}]}

    with (
        patch("app.agent.campus_search.campus_search_enabled", return_value=True),
        patch.object(settings, "CAMPUS_SEARCH_PREFETCH_ENABLED", True),
        patch("app.agent.campus_search.get_sessionmaker", return_value=lambda: _FakeSessionCtx()),
        patch("app.agent.campus_search.hybrid_search", side_effect=slow_hybrid),
    ):
        result = await prefetch_campus_web("입학관리과 101호", timeout=0.05)

    assert result is None


@pytest.mark.asyncio
async def test_prefetch_campus_web_filters_low_reranker_scores_and_returns_hits():
    class _FakeSessionCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    payload = {
        "count": 2,
        "reranker_used": True,
        "results": [
            {
                "title": "[캠퍼스맵] 01.대학본부 (송도캠퍼스)",
                "url": "https://www.inu.ac.kr/inu/739/subview.do?artclSeq=9",
                "score": 0.94,
                "snippet": "1층 101호 입학관리과",
            },
            {
                "title": "무관한 안내",
                "url": "https://www.inu.ac.kr/inu/100/subview.do",
                "score": 0.08,
                "snippet": "관련 없음",
            },
        ],
    }

    with (
        patch("app.agent.campus_search.campus_search_enabled", return_value=True),
        patch.object(settings, "CAMPUS_SEARCH_PREFETCH_ENABLED", True),
        patch("app.agent.campus_search.get_sessionmaker", return_value=lambda: _FakeSessionCtx()),
        patch("app.agent.campus_search.hybrid_search", new=AsyncMock(return_value=payload)),
    ):
        raw = await prefetch_campus_web("입학관리과 101호", min_score=0.15)

    assert raw is not None
    parsed = json.loads(raw)
    assert parsed["prefetched"] is True
    assert parsed["source"] == "campus_web"
    assert parsed["count"] == 1
    assert parsed["results"][0]["title"] == "[캠퍼스맵] 01.대학본부 (송도캠퍼스)"


@pytest.mark.asyncio
async def test_run_loop_prefetches_knowledge_and_campus_web_in_parallel_and_passes_both_to_review():
    runtime = AgentRuntime()
    task = AgentTask(
        task_id="task_prefetch_both",
        client="WEB",
        messages=[{"role": "user", "content": "입학관리과 101호가 어디야"}],
        turn_count=1,
    )
    rt = build_run_context("WEB", {"hasExtension": True}, "입학관리과 101호가 어디야")
    knowledge_payload = json.dumps(
        {
            "queries": ["입학관리과 101호가 어디야"],
            "prefetched": True,
            "count": 1,
            "results": [{"id": "K1", "source": "notice", "title": "계절학기", "text": "학사과 1호관 104호"}],
        },
        ensure_ascii=False,
    )
    campus_payload = json.dumps(
        {
            "queries": ["입학관리과 101호가 어디야"],
            "prefetched": True,
            "source": "campus_web",
            "count": 1,
            "results": [
                {
                    "title": "[캠퍼스맵] 01.대학본부 (송도캠퍼스)",
                    "url": "https://www.inu.ac.kr/inu/739/subview.do?artclSeq=9",
                    "score": 0.94,
                    "snippet": "1층 101호 입학관리과",
                }
            ],
        },
        ensure_ascii=False,
    )

    async def fake_stream_with_tools(messages, tools, tool_choice, temperature):
        assert "학사과 1호관 104호" in messages[0]["content"]
        assert "01.대학본부" in messages[0]["content"]
        yield ("content_chunk", "입학관리과 101호는 01.대학본부 1층에 있어요.")
        yield ("done", {"content": "입학관리과 101호는 01.대학본부 1층에 있어요.", "tool_calls": []})

    async def fake_review_tokens(question, draft, evidence, today):
        assert "학사과 1호관 104호" in evidence
        assert "01.대학본부" in evidence
        yield "입학관리과 101호는 송도캠퍼스 01.대학본부 1층에 있어요.\n"
        yield "출처: [캠퍼스맵] 01.대학본부 (송도캠퍼스) https://www.inu.ac.kr/inu/739/subview.do?artclSeq=9"

    events = []
    with (
        patch.object(settings, "AI_SERVER_INTERNAL_API_KEY", "test-key"),
        patch.object(settings, "KNOWLEDGE_PREFETCH_ENABLED", True),
        patch.object(settings, "CAMPUS_SEARCH_ENABLED", True),
        patch.object(settings, "CAMPUS_SEARCH_PREFETCH_ENABLED", True),
        patch("app.agent.runtime.campus_search_enabled", return_value=True),
        patch.object(runtime, "_select_tools", new=AsyncMock(return_value=[])),
        patch("app.agent.runtime.load_memory_hints", new=AsyncMock(return_value="")),
        patch("app.agent.runtime.prefetch_knowledge", new=AsyncMock(return_value=knowledge_payload)),
        patch("app.agent.runtime.prefetch_campus_web", new=AsyncMock(return_value=campus_payload)),
        patch("app.agent.runtime.llm_client.stream_chat_with_tools", side_effect=fake_stream_with_tools),
        patch("app.agent.runtime.stream_review_tokens", side_effect=fake_review_tokens),
        patch("app.agent.runtime.agent_task_store.save", new=AsyncMock()),
    ):
        async for ev in runtime._run_loop(task, rt):
            events.append(ev)

    assert rt.prefetched_knowledge_hit is True
    assert rt.prefetched_campus_web_hit is True
    assert any(ev.event_type == "STATUS" and ev.status_title == "학교 공식 자료 확인 완료" for ev in events)
    assert any(ev.event_type == "STATUS" and ev.status_title == "교내 사이트 통합검색 완료" for ev in events)
    tokens = "".join(ev.content or "" for ev in events if ev.event_type == "TOKEN")
    assert "01.대학본부" in tokens


@pytest.mark.asyncio
async def test_absence_hold_retries_once_when_prefetch_only_answer_claims_not_found():
    runtime = AgentRuntime()
    task = AgentTask(
        task_id="task_absence_prefetch",
        client="WEB",
        messages=[{"role": "user", "content": "입학관리과 101호가 어디야"}],
        turn_count=1,
    )
    rt = build_run_context("WEB", {"hasExtension": True}, "입학관리과 101호가 어디야")
    knowledge_payload = json.dumps(
        {
            "queries": ["입학관리과 101호가 어디야"],
            "prefetched": True,
            "count": 1,
            "results": [{"id": "K1", "source": "notice", "title": "계절학기", "text": "학사과 1호관 104호"}],
        },
        ensure_ascii=False,
    )

    step_calls = {"n": 0}

    async def fake_stream_with_tools(messages, tools, tool_choice, temperature):
        step_calls["n"] += 1
        msg = "자료에서 입학관리과 101호의 위치를 확인하지 못했습니다."
        yield ("content_chunk", msg)
        yield ("done", {"content": msg, "tool_calls": []})

    async def fake_review_tokens(question, draft, evidence, today):
        yield draft

    with (
        patch.object(settings, "AI_SERVER_INTERNAL_API_KEY", "test-key"),
        patch.object(settings, "KNOWLEDGE_PREFETCH_ENABLED", True),
        patch.object(settings, "CAMPUS_SEARCH_PREFETCH_ENABLED", True),
        patch("app.agent.runtime.campus_search_enabled", return_value=True),
        patch.object(runtime, "_select_tools", new=AsyncMock(return_value=[])),
        patch("app.agent.runtime.load_memory_hints", new=AsyncMock(return_value="")),
        patch("app.agent.runtime.prefetch_knowledge", new=AsyncMock(return_value=knowledge_payload)),
        patch("app.agent.runtime.prefetch_campus_web", new=AsyncMock(return_value=None)),
        patch("app.agent.runtime.llm_client.stream_chat_with_tools", side_effect=fake_stream_with_tools),
        patch("app.agent.runtime.stream_review_tokens", side_effect=fake_review_tokens),
        patch("app.agent.runtime.agent_task_store.save", new=AsyncMock()),
    ):
        async for _ev in runtime._run_loop(task, rt):
            pass

    # absence_hold가 최초 1회 발동해 재시도한 뒤 2회차에서는 무한 루프 없이 종료한다.
    assert step_calls["n"] == 2
