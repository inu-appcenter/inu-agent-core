"""
ActionRule 카탈로그 및 ClientActionTool 스키마·인자 검증 테스트
"""
import pytest

from app.rules.catalog import DEFAULT_ACTION_RULES
from app.tools.action_tool import ClientActionTool
from app.llm.schemas import ClientActionInstruction


def test_incomplete_form_wrappers_removed_and_live_study_rooms_added():
    assert "LIB_RESERVE_STUDY_ROOM" not in DEFAULT_ACTION_RULES
    assert "LIB_CHECK_COMPANIONS" not in DEFAULT_ACTION_RULES
    assert "DORM_APPLY_SLEEPOVER" not in DEFAULT_ACTION_RULES
    assert "LIB_GET_STUDY_ROOMS" in DEFAULT_ACTION_RULES


def test_required_fields_exposed_in_json_schema():
    renew_schema = ClientActionTool(DEFAULT_ACTION_RULES["LIB_RENEW_SEAT"]).get_schema()
    assert "seatCharge" in renew_schema["function"]["parameters"]["required"]

    reserve_schema = ClientActionTool(DEFAULT_ACTION_RULES["LIB_RESERVE_SEAT"]).get_schema()
    assert "seatId" in reserve_schema["function"]["parameters"]["required"]

    timeline_schema = ClientActionTool(DEFAULT_ACTION_RULES["LIB_GET_STUDY_ROOM_TIMELINE"]).get_schema()
    required = timeline_schema["function"]["parameters"]["required"]
    assert "roomId" in required
    assert "hopeDate" in required

    cancel_schema = ClientActionTool(DEFAULT_ACTION_RULES["LIB_CANCEL_STUDY_ROOM"]).get_schema()
    assert "chargeId" in cancel_schema["function"]["parameters"]["required"]

    syll_schema = ClientActionTool(DEFAULT_ACTION_RULES["PORTAL_DOWNLOAD_SYLLABUS"]).get_schema()
    assert "subjectCode" in syll_schema["function"]["parameters"]["required"]


@pytest.mark.asyncio
async def test_client_action_blocks_missing_required_and_bad_int_types():
    reserve = ClientActionTool(DEFAULT_ACTION_RULES["LIB_RESERVE_SEAT"])
    res_missing = await reserve.execute({}, {})
    assert isinstance(res_missing, dict)
    assert res_missing["ok"] is False
    assert res_missing["executed"] is False
    assert res_missing["error"] == "INVALID_ARGUMENTS"
    assert "seatId" in res_missing["missing"]

    res_bad_int = await reserve.execute({"seatId": "not-a-number"}, {})
    assert isinstance(res_bad_int, dict)
    assert res_bad_int["ok"] is False
    assert "seatId" in res_bad_int["invalid"]


@pytest.mark.asyncio
async def test_client_action_coerces_string_int_and_drops_unknown_args():
    reserve = ClientActionTool(DEFAULT_ACTION_RULES["LIB_RESERVE_SEAT"])
    inst = await reserve.execute({"seatId": "42", "evilExtra": "drop-me"}, {})
    assert isinstance(inst, ClientActionInstruction)
    assert inst.request.body["seatId"] == 42
    assert "evilExtra" not in inst.request.body
    assert inst.request.body["smufMethodCode"] == "MOBILE"
