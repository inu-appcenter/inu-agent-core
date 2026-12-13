"""앱 시간표·성적 API는 목록을 자르지 않고, 학기 시간표는 한 번에 가져온다."""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx

from app.agent import source_tiers
from app.orchestrator.serializer import GenericMcpDataSerializer
from app.tools.app_timetable import AppSemesterTimetableTool, pick_timetable
from app.tools.openapi import FULL_LIST_TOOLS, OpenApiTool
from app.tools.registry import ToolRegistry


def _grade(i):
    return {"id": i, "year": 2025, "term": "FIRST", "courseCode": f"C{i}", "title": f"과목{i}",
            "credit": 3, "grade": "A_PLUS", "grade_value": "A+", "isMajor": True, "isCourseRepetition": False,
            "memo": None}


def _api_tool(name, path):
    return OpenApiTool(name=name, description="", method="GET", path=path,
                       parameters_schema={"type": "object", "properties": {}}, category="TIMETABLE", requires_auth=True)


def _resp(path, body):
    return httpx.Response(200, json=body, request=httpx.Request("GET", f"http://localhost:8080{path}"))


def test_grade_list_is_not_truncated():
    tool = _api_tool("api_getAllGradeRecord", "/api/grades/all")
    grades = [_grade(i) for i in range(40)]
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as get:
        get.return_value = _resp("/api/grades/all", {"data": grades, "msg": "ok"})
        result = asyncio.run(tool.execute({}, {"auth": "t"}))
    assert isinstance(result, list) and len(result) == 40
    assert "memo" not in result[0]  # 빈 값은 지운다


def test_timetable_detail_items_are_not_truncated():
    tool = _api_tool("api_getTimeTableDetail", "/api/timetables/{timeTableId}")
    items = [{"id": i, "type": "COURSE", "course": {"title": f"과목{i}"}, "customSchedule": None} for i in range(9)]
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as get:
        get.return_value = _resp("/api/timetables/1", {"data": {"id": 1, "items": items}, "msg": "ok"})
        result = asyncio.run(tool.execute({"timeTableId": 1}, {"auth": "t"}))
    assert len(result["items"]) == 9
    assert "customSchedule" not in result["items"][0]


def test_other_api_lists_still_truncated():
    tool = _api_tool("api_getSomething", "/api/something")
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as get:
        get.return_value = _resp("/api/something", {"data": [{"id": i} for i in range(20)]})
        result = asyncio.run(tool.execute({}, {}))
    assert len(result["items"]) == 6


def test_serializer_keeps_full_lists_for_app_records():
    grades = [_grade(i) for i in range(40)]
    summary, state, *_ = GenericMcpDataSerializer.serialize_for_llm(
        "api_getAllGradeRecord", "GENERAL", "성적", grades)
    assert state == "completed" and "과목39" in summary
    summary, *_ = GenericMcpDataSerializer.serialize_for_llm("api_other", "GENERAL", "기타", grades)
    assert "과목39" not in summary


def test_source_tier_fast_tools_are_full_list():
    for tier in source_tiers.SOURCE_TIERS:
        for name in tier.fast:
            if name != "api_timetable":  # 하루치 수업은 짧다
                assert name in FULL_LIST_TOOLS, name
    assert source_tiers.tier_by_kind("timetable").fast[0] == "app_semester_timetable"


def test_pick_timetable_prefers_latest_semester_primary():
    tts = [
        {"id": 1, "year": 2025, "term": "SECOND", "isPrimary": True},
        {"id": 2, "year": 2026, "term": "FIRST", "isPrimary": False},
        {"id": 3, "year": 2026, "term": "FIRST", "isPrimary": True},
        {"id": 4, "year": 2026, "term": "SUMMER", "isPrimary": False},
    ]
    assert pick_timetable(tts)["id"] == 4  # 가장 최근 학기(대표가 없으면 그 학기 첫 시간표)
    assert pick_timetable(tts[:3])["id"] == 3
    assert pick_timetable(tts, 1)["id"] == 1
    assert pick_timetable(tts, 99) is None
    assert pick_timetable([]) is None


class _Fake:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.category = "TIMETABLE"

    async def execute(self, arguments, context):
        self.calls.append(arguments)
        return self.result


def test_semester_timetable_one_call():
    listed = _Fake([
        {"id": 1, "year": 2026, "term": "FIRST", "timeTableName": "기본", "isPrimary": True},
        {"id": 2, "year": 2026, "term": "FIRST", "timeTableName": "공강", "isPrimary": False},
    ])
    items = [
        {"id": 10 + i, "type": "COURSE", "memo": "중요" if i == 0 else None,
         "course": {"title": f"과목{i}", "professor": "박", "credit": "3",
                    "meetings": [{"day": "TUESDAY", "startTime": "09:00", "endTime": "10:15", "location": "07-415"}]}}
        for i in range(8)
    ] + [{"id": 99, "type": "CUSTOM", "customSchedule": {"title": "알바", "meetings": [{"day": "FRIDAY", "startTime": "18:00", "endTime": "21:00"}]}}]
    detail = _Fake({"id": 1, "timeTableName": "기본", "items": items})
    tool = AppSemesterTimetableTool(listed, detail)

    out = asyncio.run(tool.execute({"year": 2026, "term": "first"}, {"auth": "t"}))
    assert listed.calls == [{"year": 2026, "term": "FIRST"}]
    assert detail.calls == [{"timeTableId": 1}]
    assert out["courseCount"] == 8 and out["timetable"]["semester"] == "2026년 1학기"
    assert out["courses"][0]["meetings"] == ["화 09:00-10:15 07-415"] and out["courses"][0]["memo"] == "중요"
    assert out["customSchedules"][0]["title"] == "알바"
    assert out["otherTimetables"][0]["timeTableId"] == 2
    # 엔진 요약에서도 8과목이 다 남는다
    summary, state, *_ = GenericMcpDataSerializer.serialize_for_llm(tool.name, tool.category, "시간표", out)
    assert state == "completed" and "과목7" in summary


def test_semester_timetable_empty_and_error_fall_back():
    tool = AppSemesterTimetableTool(_Fake([]), _Fake({}))
    out = asyncio.run(tool.execute({}, {}))
    assert out["totalCount"] == 0 and source_tiers.fast_result_failed(str(out))

    err = {"error": "API request failed with status 401", "status_code": 401}
    detail = _Fake({})
    tool = AppSemesterTimetableTool(_Fake(err), detail)
    assert asyncio.run(tool.execute({}, {})) == err and detail.calls == []

    # year만 있고 term이 없으면 둘 다 빼고 조회(앱 API는 둘 다 주거나 둘 다 빼야 한다)
    listed = _Fake([])
    asyncio.run(AppSemesterTimetableTool(listed, _Fake({})).execute({"year": 2026}, {}))
    assert listed.calls == [{}]


def test_registry_registers_composite_only_with_both_endpoints():
    reg = ToolRegistry()
    assert reg.register_app_composite_tools() == 0
    reg.register(_api_tool("api_getTimeTables", "/api/timetables"))
    assert reg.register_app_composite_tools() == 0
    reg.register(_api_tool("api_getTimeTableDetail", "/api/timetables/{timeTableId}"))
    assert reg.register_app_composite_tools() == 1
    assert reg._tools["app_semester_timetable"].category == "TIMETABLE"
