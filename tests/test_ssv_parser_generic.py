"""
범용 PORTAL/DORM Nexacro SSV 데이터셋 파서 단위 테스트
"""
from app.core.ssv_parser import normalize_action_callback_data, parse_ssv_envelope_generic


def test_parse_ssv_envelope_generic_extracts_datasets_and_headers():
    ssv = (
        "SSV:utf-8\x1e"
        "ErrorCode:int=0\x1e"
        "ErrorMsg:string=\x1e"
        "Dataset:DS_DMSD\x1e"
        "_RowType_\x1froomNo\x1fbedNo\x1e"
        "N\x1fA101\x1f1\x1e"
    )
    parsed = parse_ssv_envelope_generic({"actionId": "PORTAL_GET_DORMITORY_STUDENT_INFO", "ssv": ssv})
    assert parsed is not None
    assert parsed["errorCode"] == "0"
    assert parsed["datasets"]["DS_DMSD"][0]["roomNo"] == "A101"

    normalized, err = normalize_action_callback_data(
        "PORTAL",
        {"actionId": "PORTAL_GET_DORMITORY_STUDENT_INFO", "ssv": ssv},
        action_id="PORTAL_GET_DORMITORY_STUDENT_INFO",
    )
    assert err is None
    assert normalized["datasets"]["DS_DMSD"][0]["bedNo"] == "1"


def test_normalize_generic_ssv_surfaces_nonzero_error_code():
    ssv = (
        "SSV:utf-8\x1e"
        "ErrorCode:int=-1\x1e"
        "ErrorMsg:string=권한이 없습니다.\x1e"
    )
    normalized, err = normalize_action_callback_data(
        "DORM",
        {"actionId": "DORM_APPLY_SLEEPOVER", "ssv": ssv},
        action_id="DORM_APPLY_SLEEPOVER",
    )
    assert normalized is None
    assert err == "권한이 없습니다."
