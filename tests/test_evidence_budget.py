"""
티어별 근거 예산 배분, 스키마 비의존 JSON 컴팩션, 컨텍스트 압축 보호 회귀 테스트
"""
import json

from app.agent.answer_review import EVIDENCE_CHARS, build_review_messages
from app.agent.context_budget import compact_messages_to_budget, estimate_messages_tokens
from app.agent.evidence_budget import build_review_evidence_pack, compact_tool_output
from app.agent.state import AgentTask
from app.agent.turn_context import RunContext


def _make_grade_report_payload(course_count: int = 53) -> str:
    courses = [
        {
            "year": "2025",
            "semester": "2",
            "subjectName": f"전공과목테스트이름_{i}",
            "credit": 3,
            "grade": "A+",
            "classification": "전공선택",
            "professor": "홍길동",
            "room": f"공7-20{i % 9}",
        }
        for i in range(course_count)
    ]
    return json.dumps(
        {
            "success": True,
            "data": {
                "reportType": "GRADE_REPORT",
                "targetYear": "2026",
                "targetSemester": "20",
                "computedTotals": {
                    "semesterCount": 8,
                    "totalAcquiredCreditsFromSemesters": 140,
                    "totalAppliedCreditsFromSemesters": 140,
                    "courseCount": course_count,
                },
                "creditSummary": {
                    "totalCredits": "140",
                    "majorCredits": "98",
                    "generalCredits": "42",
                },
                "courses": courses,
            },
        },
        ensure_ascii=False,
    )


def _make_knowledge_payload(count: int = 8) -> str:
    results = [
        {
            "id": f"K{i + 1}",
            "source": "law",
            "title": f"인천대학교 학칙 제61조(졸업학점) 항목 {i + 1}",
            "text": ("2020~2022학년도 입학생: 130~135학점 이상 (공학계열: 135~140학점 이상). " * 32),
        }
        for i in range(count)
    ]
    return json.dumps({"count": count, "results": results}, ensure_ascii=False)


def test_compact_tool_output_preserves_summary_and_slices_large_list():
    raw = _make_grade_report_payload(course_count=60)
    assert len(raw) > 5000

    compacted = compact_tool_output(raw, 2200)
    assert len(compacted) <= 2200

    parsed = json.loads(compacted)
    assert parsed["data"]["computedTotals"]["totalAcquiredCreditsFromSemesters"] == 140
    assert parsed["data"]["creditSummary"]["totalCredits"] == "140"
    assert parsed["data"]["creditSummary"]["majorCredits"] == "98"
    assert parsed["data"]["creditSummary"]["generalCredits"] == "42"
    assert parsed["data"]["courses"][-1]["_omitted"] > 0


def test_build_review_evidence_pack_reproduces_graduation_incident_and_preserves_both():
    grade_raw = _make_grade_report_payload(course_count=53)
    knowledge_raw = _make_knowledge_payload(count=8)
    prefetch_raw = "PREFETCH_DUP_MARKER " + _make_knowledge_payload(count=8)

    task = AgentTask(
        client="APP",
        messages=[
            {"role": "user", "content": "내 이수학점과 졸업 학점 알려줘"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "update_plan", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c0", "name": "update_plan", "content": '{"ok": true, "items": 3}'},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "action_portal_get_grade_report", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "action_portal_get_grade_report", "content": grade_raw},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "search_knowledge", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c2", "name": "search_knowledge", "content": knowledge_raw},
        ],
    )
    rt = RunContext(
        client="APP",
        client_context={},
        exec_context={},
        has_action_runner=True,
        is_app=True,
        used_knowledge=True,
        prefetched_knowledge=prefetch_raw,
        prefetched_knowledge_hit=True,
    )

    pack = build_review_evidence_pack(task, rt, total_chars=EVIDENCE_CHARS)
    assert len(pack) <= EVIDENCE_CHARS
    assert "[근거: action_portal_get_grade_report (학생 본인·조회 결과)]" in pack
    assert '"totalCredits":"140"' in pack or '"totalCredits": "140"' in pack
    assert '"majorCredits":"98"' in pack or '"majorCredits": "98"' in pack
    assert '"generalCredits":"42"' in pack or '"generalCredits": "42"' in pack
    assert "제61조(졸업학점)" in pack
    # search_knowledge를 명시 호출했으므로 중복 프리페치는 제외돼야 함
    assert "PREFETCH_DUP_MARKER" not in pack


def test_build_review_evidence_pack_keeps_prefetch_when_search_knowledge_not_called():
    task = AgentTask(
        client="WEB",
        messages=[{"role": "user", "content": "졸업 학점 몇 학점이야?"}],
    )
    rt = RunContext(
        client="WEB",
        client_context={},
        exec_context={},
        has_action_runner=False,
        is_app=False,
        used_knowledge=True,
        prefetched_knowledge="PREFETCH_ONLY_MARKER 학칙 제61조",
        prefetched_knowledge_hit=True,
    )
    pack = build_review_evidence_pack(task, rt, total_chars=EVIDENCE_CHARS)
    assert "PREFETCH_ONLY_MARKER" in pack


def test_compact_messages_protects_current_turn_tools_from_stage1_600char_cut():
    prior_big = json.dumps({"note": "old", "items": [{"v": "x" * 200} for _ in range(40)]})
    current_acad = json.dumps({"studentId": "2020학번", "departmentName": "컴퓨터공학부", "acquiredCredits": 140, "note": "CURRENT_ACAD_KEEP"})
    current_grade = _make_grade_report_payload(course_count=40)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "이전 질문"},
        {"role": "tool", "name": "api_old_search", "content": prior_big},
        {"role": "assistant", "content": "이전 답"},
        {"role": "user", "content": "내 이수학점과 졸업 학점 알려줘"},
        {"role": "tool", "name": "action_portal_get_academic_record", "content": current_acad},
        {"role": "tool", "name": "action_portal_get_grade_report", "content": current_grade},
        {"role": "tool", "name": "update_plan", "content": '{"ok": true, "items": 3}'},
    ]
    compacted = compact_messages_to_budget(messages, max_context_tokens=6000, reserve_output_tokens=1000)
    # 1단계 압축 대상인 이전 턴 결과는 줄고, 현재 턴 학적 결과는 그대로 유지됨
    joined = json.dumps(compacted, ensure_ascii=False)
    assert "CURRENT_ACAD_KEEP" in joined
    assert "140" in joined
    old_msg = next(m for m in compacted if m.get("name") == "api_old_search")
    assert len(old_msg["content"]) <= 600


def test_build_review_messages_stays_within_token_budget():
    huge_evidence = "학칙 규정 텍스트입니다. " * 4000
    messages = build_review_messages("졸업 학점?", "초안 답변", huge_evidence, "2026-12-27")
    assert estimate_messages_tokens(messages) <= 32768 - 4096
    assert "학생 본인·조회 결과" in messages[0]["content"]
