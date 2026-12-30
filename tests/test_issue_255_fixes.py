"""
Issue #255 단위 테스트:
- LIB_CANCEL_SEAT / LIB_CANCEL_STUDY_ROOM _method=delete 터널링 및 INTERNAL_ARG_KEYS 보호
- 깨진 Gemma/vLLM tool_calls 이름 및 인자 복구
- parse_academic_basic_info koreanName 제거 및 비-SSV JSON patron/companions PII 제거
- campus_sites.json portal/library fast_tools 정형 도구 목록 확인
"""
import json
from pathlib import Path

import pytest

from app.agent.output_guard import normalize_malformed_tool_call
from app.agent.turn_context import assign_call_ids
from app.core.ssv_parser import (
    normalize_action_callback_data,
    parse_academic_basic_info,
    strip_internal_do_url,
)
from app.rules.catalog import DEFAULT_ACTION_RULES
from app.tools.action_tool import ClientActionTool, INTERNAL_ARG_KEYS


@pytest.mark.asyncio
async def test_lib_cancel_rules_use_post_method_tunnel_and_hide_internal_keys():
    assert "_method" in INTERNAL_ARG_KEYS
    assert "smufMethodCode" in INTERNAL_ARG_KEYS

    seat_tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_CANCEL_SEAT"])
    seat_schema_props = seat_tool.get_schema()["function"]["parameters"]["properties"]
    assert "_method" not in seat_schema_props
    assert "smufMethodCode" not in seat_schema_props

    seat_inst = await seat_tool.execute(
        {"seatCharge": "1044404", "_method": "get", "smufMethodCode": "PC"},
        {},
    )
    assert seat_inst.request.method == "POST"
    assert seat_inst.request.params == {"_method": "delete", "smufMethodCode": "MOBILE"}

    room_tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_CANCEL_STUDY_ROOM"])
    room_schema_props = room_tool.get_schema()["function"]["parameters"]["properties"]
    assert "_method" not in room_schema_props
    room_inst = await room_tool.execute({"chargeId": 77, "_method": "put"}, {})
    assert room_inst.request.method == "POST"
    assert room_inst.request.params == {"_method": "delete"}


def test_normalize_malformed_tool_call_and_assign_call_ids():
    valid = {"read_site_guide", "discover_tools", "search_notices", "action_lib_get_my_seat"}

    name, args = normalize_malformed_tool_call(
        'library:read_site_guide(site_id:<|"|>library<|"|>)<tool_call|>',
        {},
        valid_names=valid,
    )
    assert name == "read_site_guide"
    assert args == {"site_id": "library"}

    name2, args2 = normalize_malformed_tool_call(
        'portal:discover_tools(query:"강의평가")<tool_call|>',
        "{}",
        valid_names=valid,
    )
    assert name2 == "discover_tools"
    assert args2 == {"query": "강의평가"}

    name3, args3 = normalize_malformed_tool_call(
        'call:search_notices{query:"장학금"}',
        None,
        valid_names=valid,
    )
    assert name3 == "search_notices"
    assert args3 == {"query": "장학금"}

    # 공백 포함 빈 args("{ }"), JSON-in-parens, 비어있지 않은 기존 args 보존, mismatched brackets, valid_names=None
    assert normalize_malformed_tool_call('read_site_guide({"site_id": "library"})', "{ }", valid_names=valid) == (
        "read_site_guide",
        {"site_id": "library"},
    )
    assert normalize_malformed_tool_call(
        'library:read_site_guide(site_id:"wrong")<tool_call|>',
        '{"site_id": "dorm"}',
        valid_names=valid,
    ) == ("read_site_guide", '{"site_id": "dorm"}')
    assert normalize_malformed_tool_call("read_site_guide(site_id:1}", {}, valid_names=valid) == (
        "read_site_guide(site_id:1}",
        {},
    )
    assert normalize_malformed_tool_call("foo:bar(a:1)", {}, valid_names=None) == ("foo:bar(a:1)", {})

    # 정상 도구명·알 수 없는 도구명은 변경하지 않는다
    assert normalize_malformed_tool_call("action_lib_get_my_seat", {"x": 1}, valid_names=valid) == (
        "action_lib_get_my_seat",
        {"x": 1},
    )
    assert normalize_malformed_tool_call("library:unknown_tool(a:1)<tool_call|>", {}, valid_names=valid) == (
        "library:unknown_tool(a:1)<tool_call|>",
        {},
    )

    calls = assign_call_ids(
        {
            "tool_calls": [
                {
                    "function": {
                        "name": 'library:read_site_guide(site_id:<|"|>library<|"|>)<tool_call|>',
                        "arguments": "{}",
                    }
                }
            ]
        },
        valid_names=valid,
    )
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "read_site_guide"
    assert calls[0]["function"]["arguments"] == {"site_id": "library"}


def test_parse_academic_basic_info_omits_korean_name():
    ssv = (
        "SSV:utf-8\x1eErrorCode:int=0\x1e"
        "Dataset:DS_SREG101\x1e"
        "_RowType_\x1fstuno\x1fkorNm\x1fhgCd\x1fschregStGbn\x1facqHp\x1fmrksAvg\x1e"
        "N\x1f202001518\x1f홍길동\x1f0000077\x1f10\x1f120\x1f4.1\x1e"
    )
    parsed = parse_academic_basic_info({"ssv": ssv})
    assert parsed is not None
    assert "koreanName" not in parsed
    assert parsed["departmentName"] == "컴퓨터공학부"
    assert "홍길동" not in json.dumps(parsed, ensure_ascii=False)


def test_non_ssv_json_strips_patron_and_companion_pii_while_keeping_room_names():
    payload = {
        "totalCount": 1,
        "url": "/uni/scor/CrevCtr/findUseAllChk.do",
        "failedEndpoints": [{"url": "https://erp.inu.ac.kr:8443/a/b.do", "reason": "timeout"}],
        "list": [
            {
                "id": 1044404,
                "patron": {
                    "id": 18696,
                    "name": "홍길동",
                    "loginId": "202001518",
                    "printMemberNo": "202001518",
                    "handphone": "010-1234-5678",
                    "email": "hong@inu.ac.kr",
                },
                "companions": [{"id": 99, "name": "김철수", "memberNo": "202100001"}],
                "room": {"id": 1, "name": "제1열람실"},
                "state": {"id": 2, "code": "TEMP_CHARGE", "name": "임시배정"},
            }
        ],
    }
    cleaned, err = normalize_action_callback_data("LIBRARY", payload)
    assert err is None
    assert cleaned == strip_internal_do_url(payload)
    serialized = json.dumps(cleaned, ensure_ascii=False)
    for leaked in ("홍길동", "김철수", "202001518", "010-1234-5678", "hong@inu.ac.kr", "findUseAllChk.do", "/a/b.do"):
        assert leaked not in serialized
    assert cleaned["list"][0]["patron"] == {"id": 18696}
    assert cleaned["list"][0]["companions"] == [{"id": 99}]
    assert cleaned["list"][0]["room"]["name"] == "제1열람실"
    assert cleaned["list"][0]["state"]["name"] == "임시배정"

    # 순환/공유 DAG 참조, companionPatrons, patron.branch.name 보존, 최상위 배열/원시값
    shared_person = {"id": 7, "name": "이영희", "email": "lee@inu.ac.kr"}
    shared_person["self"] = shared_person
    dag_payload = {
        "ref": shared_person,
        "patron": {"id": 8, "name": "박민수", "branch": {"id": 1, "name": "학산도서관"}, "self": shared_person},
        "companionPatrons": [shared_person, None],
    }
    cleaned_dag = strip_internal_do_url(dag_payload)
    assert "name" not in cleaned_dag["patron"]
    assert cleaned_dag["patron"]["branch"]["name"] == "학산도서관"
    assert "name" not in cleaned_dag["patron"]["self"]
    assert "name" not in cleaned_dag["patron"]["self"]["self"]
    assert "name" not in cleaned_dag["companionPatrons"][0]
    assert cleaned_dag["companionPatrons"][1] is None
    assert strip_internal_do_url([{"patron": {"id": 9, "name": "최지우"}}]) == [{"patron": {"id": 9}}]
    assert strip_internal_do_url("plain") == "plain"


def test_campus_sites_fast_tools_include_portal_and_library_actions():
    sites_path = Path(__file__).resolve().parent.parent / "app" / "tools" / "campus_sites.json"
    sites = {s["site_id"]: s for s in json.loads(sites_path.read_text(encoding="utf-8"))}
    for tool_name in (
        "action_portal_get_provisional_grades",
        "action_portal_get_course_eval_status",
        "action_portal_get_graduation_progress",
        "action_portal_get_attendance_appeals",
        "action_portal_get_dorm_application",
    ):
        assert tool_name in sites["portal"]["fast_tools"]
    for tool_name in (
        "action_lib_get_room_seats",
        "action_lib_reserve_seat",
        "action_lib_cancel_seat",
        "action_lib_get_study_rooms",
        "action_lib_cancel_study_room",
    ):
        assert tool_name in sites["library"]["fast_tools"]
