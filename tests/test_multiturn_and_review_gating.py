"""
멀티턴 맥락 보존 및 RAG 프리페치·리뷰어 게이팅 단위 테스트
"""
from app.agent.policy import is_context_dependent_followup, should_prefetch_knowledge
from app.agent.state import AgentTask
from app.agent.turn_context import RunContext, _turn_evidence, should_review_answer


def _make_rt(*, used_knowledge: bool = False, prefetched_hit: bool = False) -> RunContext:
    return RunContext(
        client="WEB",
        exec_context={},
        browser_caps=None,
        has_action_runner=False,
        is_app=False,
        client_context={},
        used_knowledge=used_knowledge,
        prefetched_knowledge_hit=prefetched_hit,
    )


def test_prefetch_skips_context_dependent_followups_and_personal_actions():
    assert is_context_dependent_followup("그 중에서 제일 싼 거 알려줘") is True
    assert is_context_dependent_followup("두 번째 거 자세히 알려줘") is True
    assert is_context_dependent_followup("아까 본 거 링크 줘") is True
    assert is_context_dependent_followup("휴학 최대 기간 규정 알려줘") is False

    assert should_prefetch_knowledge("그 중에서 제일 싼 거", has_prior_evidence=True) is False
    assert should_prefetch_knowledge("두 번째 거 자세히 알려줘", has_prior_evidence=True) is False
    assert should_prefetch_knowledge("아까 본 거 링크 줘", has_prior_evidence=True) is False
    # 새 규정 질의는 이전 근거가 있어도 프리페치 허용
    assert should_prefetch_knowledge("휴학 최대 기간은?", has_prior_evidence=True) is True
    # 개인화·감시·액션 요청은 프리페치 생략
    assert should_prefetch_knowledge("빈자리 감시 걸어줘", has_prior_evidence=False) is False
    assert should_prefetch_knowledge("내 장학금 내역", has_prior_evidence=False) is False
    assert should_prefetch_knowledge("기숙사 외박 신청", has_prior_evidence=False) is False
    assert should_prefetch_knowledge("메모해줘", has_prior_evidence=False) is False
    assert is_context_dependent_followup("아까 도서관 좌석 그거 예약해줘") is True


def test_turn_evidence_includes_prior_turns_when_requested_and_respects_budget():
    task = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "오늘 학식 뭐야"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "api_cafeteria", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "api_cafeteria", "content": "학생식당: 돈까스 5500원, 라면 3500원"},
            {"role": "assistant", "content": "돈까스 5500원, 라면 3500원이에요."},
            {"role": "user", "content": "그 중에서 제일 싼 거 뭐야"},
        ],
        turn_count=2,
    )
    assert _turn_evidence(task) == ""
    prior_ev = _turn_evidence(task, include_prior_turns=2)
    assert "[이전 턴 도구 근거]" in prior_ev
    assert "api_cafeteria" in prior_ev
    assert "라면 3500원" in prior_ev

    # max_prior_chars 예산 준수 확인
    limited = _turn_evidence(task, include_prior_turns=2, max_prior_chars=20)
    assert len(limited) < len(prior_ev)

    # 3턴 전 도구 결과는 include_prior_turns=2에서 제외
    long_task = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "오래된 질문"},
            {"role": "tool", "tool_call_id": "c0", "name": "api_bus", "content": "OLD_BUS_MARKER"},
            {"role": "assistant", "content": "옛날 답"},
            {"role": "user", "content": "1턴 전"},
            {"role": "tool", "tool_call_id": "c1", "name": "api_cafeteria", "content": "RECENT_CAFE_1"},
            {"role": "assistant", "content": "답1"},
            {"role": "user", "content": "직전"},
            {"role": "tool", "tool_call_id": "c2", "name": "api_weather", "content": "RECENT_WEATHER_2"},
            {"role": "assistant", "content": "답2"},
            {"role": "user", "content": "그 중에서 제일 싼 거"},
        ],
    )
    windowed = _turn_evidence(long_task, include_prior_turns=2)
    assert "RECENT_CAFE_1" in windowed
    assert "RECENT_WEATHER_2" in windowed
    assert "OLD_BUS_MARKER" not in windowed
    assert windowed.index("RECENT_CAFE_1") < windowed.index("RECENT_WEATHER_2")


def test_followup_zero_tool_allowed_and_error_null_not_treated_as_error():
    from app.agent.loop_step import LoopState, evaluate_no_tool_guards
    from app.agent.policy import is_zero_tool_allowed_turn

    # topic switch은 context followup으로 오인하지 않음
    assert is_context_dependent_followup("그럼 휴학은 언제까지야?") is False
    assert is_context_dependent_followup("이러닝 링크 알려줘") is False
    assert is_zero_tool_allowed_turn("아까 본 거 링크 줘", "https://www.inu.ac.kr/1", has_prior_evidence=True) is True

    task = AgentTask(client="WEB", messages=[{"role": "user", "content": "아까 본 거 링크 줘"}])
    ls = LoopState()
    should_retry, cleaned, forced, _h, _s = evaluate_no_tool_guards(
        task,
        ls,
        "아까 안내드린 주소는 https://www.inu.ac.kr/1 이에요.",
        [],
        False,
        followup_hold=False,
        absence_hold=False,
        declined_pending=False,
        zero_tool_hold=True,
        date_hold=False,
        assign_call_ids_fn=lambda x: x["tool_calls"],
        has_prior_evidence=True,
    )
    assert should_retry is False
    assert forced == []
    assert "https://www.inu.ac.kr/1" in cleaned

    # "error": null / "" 는 오류로 오분류하지 않음 -> review 허용
    ok_null_task = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "휴학 규정"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "api_bus", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "api_bus", "content": '{"data": "ok", "error": null}'},
        ],
    )
    assert should_review_answer(ok_null_task, _make_rt(used_knowledge=True, prefetched_hit=True)) is False
    ok_null_ks = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "휴학 규정"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search_knowledge", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "search_knowledge", "content": '{"count": 1, "error": null, "results": []}'},
        ],
    )
    assert should_review_answer(ok_null_ks, _make_rt(used_knowledge=True, prefetched_hit=False)) is True


def test_should_review_answer_gates_error_auth_decline_and_domain_tools():
    # 1. 인증 차단(401) 턴 -> False
    auth_task = AgentTask(
        client="APP",
        messages=[
            {"role": "user", "content": "기억해줘"},
            {"role": "tool", "tool_call_id": "c1", "name": "manage_agent_memory", "content": '{"status_code": 401, "auth_required": true}'},
        ],
    )
    assert should_review_answer(auth_task, _make_rt(used_knowledge=True, prefetched_hit=True)) is False

    # 2. 오류만 있는 턴 -> False
    err_task = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "조회해줘"},
            {"role": "tool", "tool_call_id": "c1", "name": "api_bus", "content": '{"error": "timeout"}'},
        ],
    )
    assert should_review_answer(err_task, _make_rt(used_knowledge=True, prefetched_hit=True)) is False

    # 3. 승인 거절 턴 -> False
    assert should_review_answer(AgentTask(client="WEB", messages=[{"role": "user", "content": "취소"}]), _make_rt(used_knowledge=True, prefetched_hit=True), declined_pending=True) is False

    # 4. 프리페치 적중 후 도메인 도구 실행 -> False
    domain_task = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "학식 알려줘"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "api_cafeteria", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "api_cafeteria", "content": "라면 3500원"},
        ],
    )
    assert should_review_answer(domain_task, _make_rt(used_knowledge=True, prefetched_hit=True)) is False

    # 5. search_knowledge 명시 호출 -> True
    ks_task = AgentTask(
        client="WEB",
        messages=[
            {"role": "user", "content": "휴학 규정"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search_knowledge", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "search_knowledge", "content": '{"count": 1, "results": [{"title": "학칙"}]}'},
        ],
    )
    assert should_review_answer(ks_task, _make_rt(used_knowledge=True, prefetched_hit=False)) is True

    # 6. 순수 프리페치 지식 답변 -> True
    pure_task = AgentTask(client="WEB", messages=[{"role": "user", "content": "휴학 최대 기간"}])
    assert should_review_answer(pure_task, _make_rt(used_knowledge=True, prefetched_hit=True)) is True
