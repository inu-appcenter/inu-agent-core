"""재귀 개선 구조: 에피소드 기록 → 신호 → 경로 기억(후보·확정·감점·만료) → 피드백·운영자 API."""
import json
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.agent import route_memory as rm_module
from app.agent.episodes import build_episode, episode_store, extract_refs, implicit_signal_kind
from app.agent.judge import parse_verdict
from app.agent.playbook import NavigationPlaybook, PlaybookStep, extract_playbook_from_task, playbook_store
from app.agent.route_memory import (
    RouteMemory, expiry_for, format_route_hints, route_memory, semester_end, submit_signal,
)
from app.agent.state import AgentTask
from app.agent.store import agent_task_store
from app.core.config import settings
from app.main import app

client = TestClient(app)

LAW_RESULT = json.dumps({"count": 2, "results": [
    {"id": "K1", "header": "[K1] 학칙·규정", "source": "law", "cite": "학칙 시행세칙 제21조(휴학) https://www.inu.ac.kr/law", "url": "", "text": "휴학은 통산 6학기..."},
    {"id": "K2", "source": "notice", "cite": "2026-2 휴학 안내", "url": "https://www.inu.ac.kr/bbs/inu/246/433063/artclView.do"},
]}, ensure_ascii=False)


def make_task(question="휴학은 몇 학기까지 할 수 있어?", answer="휴학은 통산 6학기까지 할 수 있습니다.", tool="search_knowledge",
              content=LAW_RESULT, args=None, task_id=None):
    t = AgentTask(status="completed")
    if task_id:
        t.task_id = task_id
    t.messages = [
        {"role": "user", "content": question},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": tool, "arguments": json.dumps(args or {"query": question}, ensure_ascii=False)}}]},
        {"role": "tool", "tool_call_id": "c1", "name": tool, "content": content},
        {"role": "assistant", "content": answer},
    ]
    return t


# ---------------------------------------------------------------- 근거 경로·에피소드
def test_refs_keep_law_article_and_drop_notice_post_numbers():
    tools, refs, evidence, personal, blocked = extract_refs(make_task())
    assert tools == ["search_knowledge"]
    assert "law:학칙 시행세칙 제21조" in refs
    assert not any("433063" in r for r in refs)  # 공지 글 번호는 경로가 아니다
    assert "knowledge:notice" in refs
    assert not personal and not blocked


def test_refs_survive_truncated_knowledge_json():
    raw = LAW_RESULT[: LAW_RESULT.index('"K2"') + 30] + "\n…(이하 생략)"
    _, refs, *_ = extract_refs(make_task(content=raw))
    assert refs[0] == "law:학칙 시행세칙 제21조"


def test_notice_search_ref_is_board_and_keywords():
    t = make_task(tool="search_notices", args={"keywords": ["계절학기", "학점교류"], "boards": ["학사"]},
                  content=json.dumps({"items": [{"url": "https://www.inu.ac.kr/bbs/inu/247/324990/artclView.do"}]}))
    _, refs, *_ = extract_refs(t)
    assert refs == ["notice:학사|계절학기,학점교류"]


def test_post_urls_without_extension_are_volatile():
    from app.agent.playbook import is_volatile_path
    assert is_volatile_path("www.inu.ac.kr/bbs/inu/2611/429143/artclView")
    assert not is_volatile_path("www.inu.ac.kr/dorm/6520/subview.do")


def test_personal_turn_keeps_no_text():
    t = make_task(question="202012345 내 성적 알려줘", answer="평점 4.1입니다", tool="api_getAllGrades", content='{"gpa": 4.1}')
    ep = build_episode(t, "prod", 1200, 0, False, [])
    assert ep.personal and ep.answer == "" and ep.evidence == ""
    assert "202012345" not in ep.question
    assert ep.refs == ["tool:api_getAllGrades"]


def test_followup_episode_carries_earlier_evidence():
    t = make_task()
    t.messages += [{"role": "user", "content": "그럼 그거 언제까지 신청해?"}, {"role": "assistant", "content": "학기 개시 전까지입니다."}]
    ep = build_episode(t, "prod", 100, 0, False, [])
    assert ep.refs == [] and "이전 질문에서 찾은 근거" in ep.evidence and "통산 6학기" in ep.evidence


def test_auth_blocked_detected():
    t = make_task(tool="browser_open", args={"url": "https://portal.inu.ac.kr/x"}, content='{"error":"NO_DEVICE"}')
    *_, blocked = extract_refs(t)
    assert blocked


def test_campus_search_and_browser_click_extract_final_page_refs():
    cs_content = json.dumps({
        "count": 2,
        "results": [
            {"url": "https://cse.inu.ac.kr/isis/3523/subview.do"},
            {"url": "https://www.inu.ac.kr/bbs/dorm/1521/433156/artclView.do"},
        ],
    }, ensure_ascii=False)
    t_cs = make_task(tool="search_campus_web", args={"queries": ["컴공 졸업요건"]}, content=cs_content)
    _, refs_cs, *_ = extract_refs(t_cs)
    assert "page:cse.inu.ac.kr/isis/3523/subview.do" in refs_cs
    assert not any("433156" in r for r in refs_cs)

    t_click = make_task(
        tool="browser_click",
        args={"ref": "e3"},
        content="[현재 페이지] 졸업요건\nURL: https://cse.inu.ac.kr/isis/3523/subview.do\n\n[본문]\n130학점",
    )
    _, refs_click, *_ = extract_refs(t_click)
    assert refs_click == ["page:cse.inu.ac.kr/isis/3523/subview.do"]

    # 잘린 JSON에서도 attachments[].url이 혼입되지 않아야 한다
    truncated_cs = (
        '{"count":2,"results":[{"site_id":"dept_cse","url":"https://cse.inu.ac.kr/isis/3523/subview.do",'
        '"attachments":[{"name":"a.pdf","url":"https://cse.inu.ac.kr/files/a.pdf"}]},'
        '{"site_id":"family_dorm","url":"https://www.inu.ac.kr/dorm/6520/subview.do",'
    )
    _, refs_trunc, *_ = extract_refs(make_task(tool="search_campus_web", content=truncated_cs))
    assert refs_trunc == ["page:cse.inu.ac.kr/isis/3523/subview.do", "page:www.inu.ac.kr/dorm/6520/subview.do"]

    # 비-dict JSON은 빈 ref 반환
    for bad in ("[]", "null", '{"results": null}'):
        _, refs_bad, *_ = extract_refs(make_task(tool="search_campus_web", content=bad))
        assert refs_bad == []

    # browser_inspect_image, browser_read는 page: 경로로 기록하지 않는다
    _, refs_img, *_ = extract_refs(make_task(
        tool="browser_inspect_image",
        args={"url": "https://www.inu.ac.kr/upload/poster.png"},
        content="[이미지 분석 결과]\nURL: https://www.inu.ac.kr/upload/poster.png\n\n내용",
    ))
    assert refs_img == []
    _, refs_read, *_ = extract_refs(make_task(
        tool="browser_read",
        args={"offset": 0},
        content="[본문 0~100자]\nURL: https://www.inu.ac.kr/fake/body.do",
    ))
    assert refs_read == []


def test_route_memory_v2_default_enabled():
    assert type(settings).model_fields["ROUTE_MEMORY_V2"].default is True


def test_correction_phrases():
    assert implicit_signal_kind("아니 그게 아니라 복학 말이야") == "correction"
    assert implicit_signal_kind("틀렸어 다시 찾아봐") == "correction"
    assert implicit_signal_kind("복학은 언제 신청해?") is None


# ---------------------------------------------------------------- 플레이북 응급 수정
def test_playbook_skips_notice_post_steps():
    t = AgentTask(status="completed")
    t.messages = [{"role": "user", "content": "을지대 학점교류 신청돼?"}, {"role": "assistant", "content": "확인했습니다."}]
    t.browser_trace = [{"op": "open", "url": "https://www.inu.ac.kr/bbs/inu/247/324990/artclView.do", "ok": True}]
    assert extract_playbook_from_task(t) is None


@pytest.mark.asyncio
async def test_legacy_volatile_playbooks_hidden_and_purged():
    bad = NavigationPlaybook(intent_text="을지대 학점교류", domain="www.inu.ac.kr", entry_url="https://www.inu.ac.kr/",
                             steps=[PlaybookStep(op="open", url_path="www.inu.ac.kr/bbs/inu/247/324990/artclView.do")])
    good = NavigationPlaybook(intent_text="셔틀 시간표", domain="www.inu.ac.kr", entry_url="https://www.inu.ac.kr/",
                              steps=[PlaybookStep(op="open", url_path="www.inu.ac.kr/inu/1518/subview.do")])
    await playbook_store._save_item(bad)
    await playbook_store._save_item(good)
    assert [p.intent_text for p in await playbook_store.list_all()] == ["셔틀 시간표"]
    assert await playbook_store.purge_volatile() == 1


# ---------------------------------------------------------------- 경로 기억
@pytest.mark.asyncio
async def test_candidate_not_injected_until_promoted_by_conversations():
    refs = ["law:학칙 시행세칙 제21조"]
    q = "휴학 최대 몇 학기 가능해"
    r1 = await route_memory.observe(q, refs, ["search_knowledge"], "task_a")
    assert r1.status == "candidate"
    assert await route_memory.search(q, min_score=0.3) == []
    await route_memory.observe(q, refs, ["search_knowledge"], "task_a")   # 같은 대화는 세지 않는다
    await route_memory.observe(q, refs, ["search_knowledge"], "task_b")
    assert (await route_memory.get(r1.route_id)).status == "candidate"
    r3 = await route_memory.observe(q, refs, ["search_knowledge"], "task_c")
    assert r3.route_id == r1.route_id and r3.status == "confirmed"
    hits = await route_memory.search(q, min_score=0.3)
    assert [h.route_id for h in hits] == [r1.route_id]
    assert "학칙 시행세칙 제21조" in format_route_hints(hits)


@pytest.mark.asyncio
async def test_different_refs_do_not_merge():
    a = await route_memory.observe("휴학 신청 기간", ["law:학칙 제30조"], [], "t1")
    b = await route_memory.observe("휴학 신청 기간", ["page:www.inu.ac.kr/inu/642"], [], "t2")
    assert a.route_id != b.route_id


@pytest.mark.asyncio
async def test_positive_signal_confirms_and_negatives_demote_then_drop():
    rec = await route_memory.observe("기숙사 외박 신청", ["tool:action_dorm_apply_sleepover"], [], "t1")
    rec = await route_memory.apply_signal(rec.route_id, "feedback_up")
    assert rec.status == "confirmed"
    rec = await route_memory.apply_signal(rec.route_id, "correction")
    assert rec.status == "candidate"  # 실패가 성공을 따라잡으면 후보로
    assert await route_memory.apply_signal(rec.route_id, "judge_fail") is None  # 실패 2, 성공 1 → 지움
    assert await route_memory.get(rec.route_id) is None


@pytest.mark.asyncio
async def test_notice_routes_expire_at_semester_end():
    assert semester_end(date(2026, 12, 13)) == date(2027, 2, 28)
    assert semester_end(date(2026, 4, 1)) == date(2026, 8, 31)
    now = time.mktime(date(2026, 12, 13).timetuple())
    notice_exp = expiry_for(["notice:학사|계절학기"], now)
    law_exp = expiry_for(["law:학칙 제30조"], now)
    assert date.fromtimestamp(notice_exp) == date(2027, 2, 28)
    assert law_exp - now > 300 * 86400
    rec = await route_memory.observe("계절학기 신청", ["notice:학사|계절학기"], [], "t1")
    rec.expires_at = time.time() - 1
    await route_memory._save(rec)
    assert await route_memory.list_all() == []


@pytest.mark.asyncio
async def test_submit_signal_links_episode_to_route():
    task = make_task(task_id="task_sig")
    rec = await route_memory.observe(task.latest_user_message(), ["law:학칙 시행세칙 제21조"], [], task.task_id)
    ep = build_episode(task, "prod", 100, 0, False, [])
    ep.route_id = rec.route_id
    await episode_store.add_episode(ep)
    sg = await submit_signal("feedback_up", "task_sig", 1, "prod")
    assert sg.episode_id == ep.episode_id
    assert (await route_memory.get(rec.route_id)).status == "confirmed"
    # 평가 요청 신호는 기억을 바꾸지 않는다
    await submit_signal("feedback_down", "task_sig", 1, "eval")
    assert (await route_memory.get(rec.route_id)).fail_count == 0


# ---------------------------------------------------------------- 판정
def test_parse_verdict():
    v = parse_verdict('설명\n{"verdict": "fail", "cause": "answer", "unsupported": ["8년 안에 4회"], "reason": "근거에 없음"}')
    assert v["verdict"] == "FAIL" and v["cause"] == "answer" and v["unsupported"] == ["8년 안에 4회"]
    assert parse_verdict('{"verdict": "PASS", "cause": "answer"}')["cause"] == "none"
    assert parse_verdict("모르겠습니다") is None


# ---------------------------------------------------------------- API
@pytest.mark.asyncio
async def test_feedback_api(monkeypatch):
    agent_task_store._redis_unavailable = True
    task = make_task(task_id="task_fb")
    await agent_task_store.save(task)
    r = client.post("/api/v1/agent/feedback", json={"taskId": "task_fb", "rating": "down", "reason": "날짜가 틀림"})
    assert r.status_code == 200 and r.json()["ok"]
    assert client.post("/api/v1/agent/feedback", json={"taskId": "task_fb", "rating": "up", "turn": 5}).status_code == 400
    assert client.post("/api/v1/agent/feedback", json={"taskId": "nope", "rating": "up"}).status_code == 404
    kinds = [s.kind for s in await episode_store.signals()]
    assert "feedback_down" in kinds


@pytest.mark.asyncio
async def test_memory_admin_api(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ADMIN_API_KEY", "")
    assert client.get("/api/v1/agent/memory").status_code == 404  # 키가 없으면 꺼져 있다
    monkeypatch.setattr(settings, "AGENT_ADMIN_API_KEY", "k" * 32)
    assert client.get("/api/v1/agent/memory", headers={"X-Admin-Key": "wrong"}).status_code == 401
    rec = await route_memory.observe("셔틀 시간표", ["page:www.inu.ac.kr/inu/1518"], [], "t1")
    h = {"X-Admin-Key": "k" * 32}
    body = client.get("/api/v1/agent/memory", headers=h).json()
    assert [x["route_id"] for x in body["routes"]] == [rec.route_id]
    assert "embedding" not in body["routes"][0]
    assert client.delete(f"/api/v1/agent/memory/{rec.route_id}", headers=h).json() == {"deleted": 1}
    assert client.delete(f"/api/v1/agent/memory/{rec.route_id}", headers=h).status_code == 404
